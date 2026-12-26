"""
OpenAI Responses API ingress (/v1/responses) — native protocol of Codex CLI.

Codex (>= 0.149) removed support for wire_api = "chat", so key-router speaks
the Responses API directly:

  Responses request
    → AnthropicRequest (internal format)
    → ProviderRouter → provider adapter
    → AnthropicResponse / Anthropic SSE events
    → Responses API response object / typed SSE event stream
"""

import json
import re
from config.logging import logger, log_warn
import time
import uuid
from typing import Any, AsyncIterator, Callable, Dict, List, Optional, Set, Tuple

from models.anthropic import AnthropicRequest, AnthropicResponse, Message
from models.events import SSEEvent
from models.openai_compat import ResponsesRequest
from proxy.image_utils import image_url_to_anthropic_block
from proxy.errors import (
    ErrorInfo,
    extract_upstream_error,
    is_context_length_error,
    responses_failed_payload,
)

_TEXT_PART_TYPES = {"input_text", "output_text", "summary_text", "text"}

# Matches weak models that imitate tool syntax as plain text, e.g.:
#   commentary: I'll explore...
#   functions.exec:
#   {"cmd": "ls -la", "cwd": "/tmp"}
_TEXT_TOOL_CALL_RE = re.compile(
    r"(?:^|\n)\s*(?:commentary:\s*)?(?:functions\.)?([A-Za-z_][\w.]*)\s*:\s*",
)

# Llama / Nemotron style, often mangled by weak models. Observed variants:
#   <tool_call> FUNCTION exec_command <parameter name="cmd">v</parameter> </tool_call>
#   <tool_call> <function=functions.exec> <parameter=cmd>v </parameter> </function> </tool_call>
#   <tool_call> FUNCTION exec_command <parameter name="cmd> v </parameter> ...  (broken attr!)
_TOOL_CALL_BLOCK_RE = re.compile(
    r"<tool_call>(.*?)</tool_call>", re.DOTALL | re.IGNORECASE
)
_FUNCTION_NAME_PATTERNS = [
    re.compile(r"FUNCTION\s+([A-Za-z_][\w.]*)", re.IGNORECASE),
    re.compile(r"<function\s*=\s*\"?([A-Za-z_][\w.]*)", re.IGNORECASE),
]
_PARAM_PATTERNS = [
    re.compile(
        r'<parameter[^>]*?name\s*=\s*"?([\w.-]+)"?[^>]*>(.*?)</parameter>',
        re.DOTALL | re.IGNORECASE,
    ),
    re.compile(
        r'<parameter\s*=\s*"?([\w.-]+)"?[^>]*>(.*?)</parameter>',
        re.DOTALL | re.IGNORECASE,
    ),
]

# Llama 3 / Qwen style: <tool_call>{"name": "...", "arguments": {...}}</tool_call>
_JSON_TOOL_CALL_RE = re.compile(
    r"<(?:tool_call|function_call)>\s*(\{.*?\})\s*</(?:tool_call|function_call)>",
    re.DOTALL,
)


def _coerce_value(value: str, prop_schema: Dict[str, Any]) -> Any:
    """Coerce an XML parameter string to the type declared by the tool schema."""
    if not isinstance(value, str):
        return value
    ptype = (prop_schema or {}).get("type")
    stripped = value.strip()
    if ptype == "integer" and re.fullmatch(r"-?\d+", stripped):
        return int(stripped)
    if ptype == "number" and re.fullmatch(r"-?\d+(\.\d+)?", stripped):
        return float(stripped)
    if ptype == "boolean" and stripped.lower() in ("true", "false"):
        return stripped.lower() == "true"
    if ptype in ("object", "array"):
        try:
            return json.loads(stripped)
        except json.JSONDecodeError:
            return value
    # XML-imitated params carry padding whitespace — strip it
    return value.strip()


def _resolve_tool_alias(name: str, tool_names: Set[str]) -> Optional[str]:
    """Map an imitated tool name to the real tool (e.g. 'exec' → 'exec_command')."""
    if name in tool_names:
        return name
    candidates = [t for t in tool_names if t.startswith(name)]
    return candidates[0] if len(candidates) == 1 else None


def _extract_text_tool_calls(
    text: str, tool_schemas: Dict[str, Dict[str, Any]]
) -> List[Tuple[str, Dict[str, Any]]]:
    """Find tool calls that a weak model wrote as plain text instead of natively.

    Handles the common imitation formats:
      - `tool_name: {json}` (with optional functions. prefix / commentary line)
      - `<tool_call> FUNCTION name <parameter name="k">v</parameter> ... </tool_call>`
      - `<tool_call>{"name": ..., "arguments": {...}}</tool_call>`

    Only names resolvable against the request's tool list are accepted and the
    payload must parse — otherwise normal prose mentioning tools is untouched.
    """
    calls: List[Tuple[str, Dict[str, Any]]] = []
    decoder = json.JSONDecoder()

    # 1. name: {json}
    for match in _TEXT_TOOL_CALL_RE.finditer(text):
        raw_name = match.group(1).split(".")[-1]
        resolved = _resolve_tool_alias(raw_name, set(tool_schemas))
        if not resolved:
            continue
        brace = text.find("{", match.end())
        if brace == -1 or text[match.end():brace].strip():
            continue
        try:
            payload, _ = decoder.raw_decode(text, brace)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            calls.append((resolved, payload))

    # 2. <tool_call> ... </tool_call> blocks — loose match tolerating every
    #    observed mangling: multi-line tags, broken attributes (name="cmd>),
    #    attribute-style tags (<function=x>, <parameter=k>).
    for block in _TOOL_CALL_BLOCK_RE.finditer(text):
        inner = block.group(1)

        resolved = None
        for name_pattern in _FUNCTION_NAME_PATTERNS:
            name_match = name_pattern.search(inner)
            if name_match:
                resolved = _resolve_tool_alias(
                    name_match.group(1).split(".")[-1], set(tool_schemas)
                )
                if resolved:
                    break
        if not resolved:
            continue

        props = (tool_schemas.get(resolved) or {}).get("properties") or {}
        params: Dict[str, Any] = {}
        for param_pattern in _PARAM_PATTERNS:
            found = param_pattern.findall(inner)
            if found:
                for pname, pvalue in found:
                    params[pname] = _coerce_value(pvalue, props.get(pname, {}))
                break
        if params:
            calls.append((resolved, params))

    # 3. <tool_call>{"name": ..., "arguments": {...}}</tool_call>
    for match in _JSON_TOOL_CALL_RE.finditer(text):
        try:
            payload = json.loads(match.group(1))
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        raw_name = payload.get("name", "")
        resolved = _resolve_tool_alias(str(raw_name).split(".")[-1], set(tool_schemas))
        if not resolved:
            continue
        args = payload.get("arguments", payload.get("parameters", {}))
        if isinstance(args, dict):
            calls.append((resolved, args))

    return calls


def _parts_to_blocks(content: Any) -> List[Dict[str, Any]]:
    """Convert Responses content (string or typed parts) to Anthropic blocks.

    Text parts become text blocks and `input_image` parts become image blocks,
    so pasted images survive the hop into the provider adapters.
    """
    if content is None:
        return []
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    if not isinstance(content, list):
        return [{"type": "text", "text": str(content)}]

    blocks: List[Dict[str, Any]] = []
    for part in content:
        if not isinstance(part, dict):
            continue
        part_type = part.get("type")
        if part_type in _TEXT_PART_TYPES:
            text = part.get("text", "")
            if text:
                blocks.append({"type": "text", "text": text})
        elif part_type in ("input_image", "image_url"):
            image_block = image_url_to_anthropic_block(
                part.get("image_url") or part.get("url") or part.get("file_id")
            )
            if image_block:
                blocks.append(image_block)
        elif part_type == "image":
            if isinstance(part.get("source"), dict):
                blocks.append(part)
            else:
                image_block = image_url_to_anthropic_block(
                    part.get("image_url") or part.get("url")
                )
                if image_block:
                    blocks.append(image_block)
        elif part_type == "refusal":
            refusal = part.get("refusal")
            if isinstance(refusal, str) and refusal:
                blocks.append({"type": "text", "text": refusal})
        else:
            logger.debug(f"[responses] ignoring unsupported content part type={part_type!r}")
    return blocks


def _parts_to_text(content: Any) -> str:
    """Flatten Responses content (string or list of typed parts) to plain text."""
    return "\n".join(
        block.get("text", "")
        for block in _parts_to_blocks(content)
        if block.get("type") == "text"
    )


def _strip_toolu(tool_id: str) -> str:
    return tool_id[6:] if tool_id.startswith("toolu_") else tool_id


def _new_item_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:24]}"


# ---------------------------------------------------------------------------
# Request translation: Responses → Anthropic Messages
# ---------------------------------------------------------------------------

# Codex's "code mode" sends a freeform `custom` tool named `exec` (raw JavaScript) in an
# `additional_tools` item, without a JSON parameter schema. The proxy maps it to the
# `exec_command` function Codex dispatches directly; give it the real schema so weak
# models know `cmd` is required instead of emitting `arguments: {}`.
EXEC_COMMAND_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "cmd": {"type": "string", "description": "Shell command to execute."},
        "justification": {"type": "string"},
        "login": {"type": "boolean"},
        "max_output_tokens": {"type": "number"},
        "prefix_rule": {"type": "array", "items": {"type": "string"}},
        "sandbox_permissions": {"type": "string", "enum": ["use_default", "require_escalated"]},
        "shell": {"type": "string"},
        "tty": {"type": "boolean"},
        "workdir": {"type": "string"},
        "yield_time_ms": {"type": "number"},
    },
    "required": ["cmd"],
    "additionalProperties": False,
}

# Direct Codex tools that live behind the code-mode `exec` tool. Exposing them as
# regular functions lets a model inspect images (and poll sessions) without writing
# JavaScript; without `view_image` a model that cannot see the file falls back to
# `echo`-style no-ops and loops.
VIEW_IMAGE_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "path": {"type": "string", "description": "Local filesystem path to an image file."},
    },
    "required": ["path"],
    "additionalProperties": False,
}

WRITE_STDIN_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "chars": {"type": "string"},
        "max_output_tokens": {"type": "number"},
        "session_id": {"type": "number"},
        "yield_time_ms": {"type": "number"},
    },
    "required": ["session_id"],
    "additionalProperties": False,
}


CUSTOM_TOOL_INPUT_KEY = "input"

CUSTOM_TOOL_INPUT_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "input": {
            "type": "string",
            "description": "Raw freeform input for this tool (passed through verbatim).",
        },
    },
    "required": ["input"],
    "additionalProperties": False,
}

_INVALID_TOOL_NAME_RE = re.compile(r"[^A-Za-z0-9_-]")


def _sanitize_tool_name(name: str) -> str:
    return _INVALID_TOOL_NAME_RE.sub("_", str(name or "")) or "tool"


def _flatten_tools(
    items: Optional[List[Dict[str, Any]]],
    namespace: Optional[str] = None,
) -> List[Dict[str, Any]]:
    flat: List[Dict[str, Any]] = []
    for t in items or []:
        if not isinstance(t, dict):
            continue
        ttype = t.get("type")
        tool_ns = t.get("namespace") or namespace
        if ttype == "function" and t.get("name"):
            flat.append({
                **t,
                "_namespace": tool_ns,
                "_original_name": t.get("name"),
            })
        elif ttype == "namespace":
            flat.extend(_flatten_tools(t.get("tools", []), t.get("name") or namespace))
        elif ttype == "custom":
            original_name = t.get("name", "")
            if not original_name:
                continue
            if original_name == "exec":
                # Codex code mode's freeform `custom exec` is routed through the
                # proxy's direct `exec_command` function (Codex dispatches that bare
                # name itself). Mapping it back to `exec` makes Codex treat the JSON
                # function_call as a custom-tool payload and fail the call with
                # "tool exec invoked with incompatible payload".
                name = "exec_command"
                output_name = "exec_command"
                output_namespace = None
                custom = False
            else:
                name = original_name
                output_name = original_name
                output_namespace = tool_ns
                custom = True
            flat.append({
                "type": "function",
                "name": name,
                "description": t.get("description", ""),
                "parameters": t.get("parameters") or t.get("input_schema") or (
                    EXEC_COMMAND_SCHEMA if name == "exec_command" else CUSTOM_TOOL_INPUT_SCHEMA
                ),
                "_namespace": output_namespace,
                "_original_name": output_name,
                "_custom_tool": custom,
            })
            if name == "exec_command":
                # Code mode hides the direct tools inside `tools.*`; expose the ones
                # models need most so they do not fall back to shell no-ops.
                flat.extend(_flatten_tools([
                    {
                        "type": "function",
                        "name": "view_image",
                        "description": "View a local image file from the filesystem when visual inspection is needed.",
                        "parameters": VIEW_IMAGE_SCHEMA,
                    },
                    {
                        "type": "function",
                        "name": "write_stdin",
                        "description": "Write to or poll a running unified exec session.",
                        "parameters": WRITE_STDIN_SCHEMA,
                    },
                ]))
        elif ttype == "additional_tools":
            flat.extend(_flatten_tools(t.get("tools", []), namespace))
        elif ttype == "local_shell":
            flat.extend(_flatten_tools([{
                "type": "function",
                "name": "local_shell",
                "description": t.get("description", "Run a local shell command."),
                "parameters": {
                    "type": "object",
                    "properties": {"command": {"type": "array", "items": {"type": "string"}}},
                    "required": ["command"],
                },
            }], namespace))
    return flat


def _unwrap_additional_tools(items: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """Flatten Codex additional_tools / namespace / custom grouping into flat function-like dicts.

    Internal keys `_namespace`, `_original_name` and `_custom_tool` keep the mapping back
    to the Responses item shape; `_responses_tools_to_anthropic` strips them. Namespaced
    tools can share a bare name (`_get_profile` exists in both Gmail and Calendar), so a
    later duplicate gets a deterministic `namespace__name` alias instead of being dropped.
    """
    flat = _flatten_tools(items)
    unique: List[Dict[str, Any]] = []
    used: set[str] = set()
    seen_keys: set[tuple] = set()
    for tool in flat:
        base_name = tool.get("name")
        if not base_name:
            continue
        namespace = tool.get("_namespace")
        original_name = tool.get("_original_name") or base_name
        key = (namespace, base_name, original_name)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        exposed = base_name
        if exposed in used:
            prefix = _sanitize_tool_name(namespace) if namespace else "tool"
            exposed = f"{prefix}__{_sanitize_tool_name(base_name)}"
            suffix = 2
            while exposed in used:
                exposed = f"{prefix}__{_sanitize_tool_name(base_name)}_{suffix}"
                suffix += 1
        if exposed != base_name:
            tool = {**tool, "name": exposed}
        used.add(exposed)
        unique.append(tool)
    return unique


def _flat_tools_to_anthropic(flat: List[Dict[str, Any]]) -> Optional[List[Dict[str, Any]]]:
    result = []
    for tool in flat:
        if not tool.get("name"):
            continue
        result.append({
            "name": tool.get("name", ""),
            "description": tool.get("description", ""),
            "input_schema": tool.get("parameters") or {"type": "object", "properties": {}}
        })
    return result if result else None


def _responses_tools_to_anthropic(tools: Optional[List[Dict[str, Any]]]) -> Optional[List[Dict[str, Any]]]:
    return _flat_tools_to_anthropic(_unwrap_additional_tools(tools))


def _responses_tool_choice_to_anthropic(
    tool_choice: Any,
    exposed_by_key: Optional[Dict[tuple, str]] = None,
) -> Optional[Dict[str, Any]]:
    if tool_choice == "auto":
        return {"type": "auto"}
    if tool_choice == "required":
        return {"type": "any"}
    if tool_choice == "none":
        return None
    if isinstance(tool_choice, dict) and tool_choice.get("type") in ("function", "custom"):
        name = tool_choice.get("name", "")
        namespace = tool_choice.get("namespace")
        if exposed_by_key:
            if namespace is not None and (namespace, name) in exposed_by_key:
                name = exposed_by_key[(namespace, name)]
            elif (None, name) in exposed_by_key:
                name = exposed_by_key[(None, name)]
        return {"type": "tool", "name": name}
    return None


def _tool_meta_for(tool_meta: Optional[Dict[str, Dict[str, Any]]], name: str) -> Dict[str, Any]:
    if tool_meta and isinstance(tool_meta, dict):
        meta = tool_meta.get(name)
        if isinstance(meta, dict):
            return meta
    return {}


def _raw_custom_input(tool_input: Any) -> str:
    if isinstance(tool_input, str):
        return tool_input
    if isinstance(tool_input, dict):
        raw = tool_input.get(CUSTOM_TOOL_INPUT_KEY)
        if isinstance(raw, str):
            return raw
        if len(tool_input) == 1:
            only = next(iter(tool_input.values()))
            if isinstance(only, str):
                return only
    try:
        return json.dumps(tool_input or {}, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(tool_input)


def _is_tool_output_item(item: Dict[str, Any]) -> bool:
    return item.get("type") in ("function_call", "custom_tool_call")


def _build_tool_output_item(
    tool_meta: Optional[Dict[str, Dict[str, Any]]],
    name: str,
    tool_input: Any,
    call_id: str,
    item_id: Optional[str] = None,
) -> Dict[str, Any]:
    meta = _tool_meta_for(tool_meta, name)
    original_name = meta.get("name") or name
    namespace = meta.get("namespace")
    clean_call_id = _strip_toolu(call_id or "")
    if meta.get("custom"):
        item = {
            "type": "custom_tool_call",
            "id": item_id or _new_item_id("ctc"),
            "call_id": clean_call_id,
            "name": original_name,
            "input": _raw_custom_input(tool_input),
            "status": "completed",
        }
    else:
        payload = tool_input if isinstance(tool_input, dict) else {"input": tool_input}
        item = {
            "type": "function_call",
            "id": item_id or _new_item_id("fc"),
            "call_id": clean_call_id,
            "name": original_name,
            "arguments": json.dumps(payload),
            "status": "completed",
        }
    if namespace:
        item["namespace"] = namespace
    return item


def _content_to_blocks(content: Any) -> List[Dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    if isinstance(content, list):
        return [block for block in content if isinstance(block, dict)]
    return []


def _thinking_first(blocks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Anthropic requires thinking blocks to lead the assistant message."""
    thinking = [block for block in blocks if block.get("type") == "thinking"]
    if not thinking:
        return blocks
    return thinking + [block for block in blocks if block.get("type") != "thinking"]


def _merge_adjacent_messages(messages: List[Message]) -> List[Message]:
    """Collapse consecutive same-role messages.

    Codex emits one `function_call` item per parallel tool call, which used to become
    consecutive assistant messages. Strict Anthropic gateways reject the first
    assistant tool_use because its tool_result is not in the immediately next message.
    """
    merged: List[Message] = []
    for message in messages:
        if merged and merged[-1].role == message.role:
            previous = merged[-1]
            previous.content = _content_to_blocks(previous.content) + _content_to_blocks(message.content)
        else:
            merged.append(Message(role=message.role, content=message.content))
    for message in merged:
        if message.role == "assistant" and isinstance(message.content, list):
            message.content = _thinking_first(message.content)
    return merged


def _ensure_tool_pairing(messages: List[Message]) -> List[Message]:
    """Guarantee every assistant tool_use is answered in the next user message."""
    paired: List[Message] = []
    for index, message in enumerate(messages):
        paired.append(message)
        if message.role != "assistant":
            continue
        tool_ids = [
            block.get("id")
            for block in _content_to_blocks(message.content)
            if block.get("type") == "tool_use" and block.get("id")
        ]
        if not tool_ids:
            continue
        following = messages[index + 1] if index + 1 < len(messages) else None
        if following is not None and following.role == "user":
            blocks = _content_to_blocks(following.content)
            present = {
                block.get("tool_use_id")
                for block in blocks
                if block.get("type") == "tool_result"
            }
            missing = [tool_id for tool_id in tool_ids if tool_id not in present]
            if missing:
                blocks.extend(
                    {"type": "tool_result", "tool_use_id": tool_id, "content": "Tool output unavailable."}
                    for tool_id in missing
                )
                following.content = blocks
        else:
            paired.append(Message(role="user", content=[
                {"type": "tool_result", "tool_use_id": tool_id, "content": "Tool output unavailable."}
                for tool_id in tool_ids
            ]))
    return paired


def _reasoning_text(item: Dict[str, Any]) -> str:
    parts: List[str] = []
    summary = item.get("summary")
    if isinstance(summary, list):
        for part in summary:
            if isinstance(part, dict):
                text = part.get("text") or part.get("summary") or ""
                if text:
                    parts.append(str(text))
            elif isinstance(part, str) and part:
                parts.append(part)
    if not parts:
        content = item.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") in ("reasoning_text", "summary_text", "text"):
                    text = part.get("text") or ""
                    if text:
                        parts.append(str(text))
                elif isinstance(part, str) and part:
                    parts.append(part)
        elif isinstance(content, str):
            parts.append(content)
    if not parts:
        text = item.get("text")
        if isinstance(text, str):
            parts.append(text)
    return "\n".join(part for part in parts if part.strip())


def _responses_text_format_to_openai(text_cfg: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(text_cfg, dict):
        return None
    fmt = text_cfg.get("format")
    if not isinstance(fmt, dict):
        return None
    fmt_type = fmt.get("type")
    if fmt_type == "json_object":
        return {"type": "json_object"}
    if fmt_type == "json_schema":
        schema = fmt.get("schema") or fmt.get("parameters")
        if not isinstance(schema, dict):
            return None
        return {
            "type": "json_schema",
            "json_schema": {
                "name": fmt.get("name") or "response",
                "schema": schema,
                "strict": bool(fmt.get("strict", False)),
            },
        }
    return None


def _resolve_exposed_name(
    exposed_by_key: Dict[tuple, str],
    name: str,
    namespace: Optional[str],
) -> str:
    if namespace is not None:
        found = exposed_by_key.get((namespace, name))
        if found:
            return found
    return exposed_by_key.get((None, name), name)


def _history_custom_input(raw_input: Any, exposed_name: str) -> Dict[str, Any]:
    if isinstance(raw_input, dict):
        return raw_input
    raw = raw_input if isinstance(raw_input, str) else json.dumps(raw_input or {})
    if exposed_name == "exec_command":
        parsed = _safe_arguments(raw)
        if parsed.get("cmd"):
            return parsed
        return {"cmd": raw}
    return {CUSTOM_TOOL_INPUT_KEY: raw}


def _tool_result_content(output: Any) -> Any:
    if isinstance(output, list):
        # view_image returns typed parts; stringifying them would turn the base64
        # data URL into plain text and blow the model's context.
        return _parts_to_blocks(output) or output
    return output if isinstance(output, str) else json.dumps(output)


def responses_to_anthropic(req: ResponsesRequest) -> AnthropicRequest:
    system_parts: List[str] = []
    if req.instructions:
        system_parts.append(req.instructions)

    messages: List[Message] = []
    pending_thinking: List[str] = []

    extra_tools = getattr(req, "__pydantic_extra__", None) or {}
    all_raw_tools: List[Dict[str, Any]] = []
    all_raw_tools.extend(req.tools or [])
    if getattr(req, "additional_tools", None):
        all_raw_tools.extend(req.additional_tools or [])
    if extra_tools.get("additional_tools"):
        all_raw_tools.extend(extra_tools["additional_tools"] or [])
    if isinstance(req.input, list):
        for _item in req.input:
            if isinstance(_item, dict) and _item.get("type") == "additional_tools":
                all_raw_tools.extend(_item.get("tools", []) or [])
    flat_tools = _unwrap_additional_tools(all_raw_tools)
    exposed_by_key: Dict[tuple, str] = {}
    tool_meta: Dict[str, Dict[str, Any]] = {}
    for tool in flat_tools:
        exposed = tool.get("name")
        if not exposed:
            continue
        original = tool.get("_original_name") or exposed
        namespace = tool.get("_namespace")
        tool_meta[exposed] = {
            "name": original,
            "namespace": namespace,
            "custom": bool(tool.get("_custom_tool")),
        }
        if (namespace, original) not in exposed_by_key:
            exposed_by_key[(namespace, original)] = exposed
        exposed_by_key.setdefault((None, original), exposed)

    def flush_pending_thinking():
        """Attach orphan reasoning to the previous assistant message, or before the next user."""
        if not pending_thinking:
            return
        thinking_blocks = [{"type": "thinking", "thinking": t} for t in pending_thinking]
        pending_thinking.clear()
        if messages and messages[-1].role == "assistant":
            last = messages[-1]
            if isinstance(last.content, str):
                last.content = thinking_blocks + (
                    [{"type": "text", "text": last.content}] if last.content else []
                )
            elif isinstance(last.content, list):
                last.content = thinking_blocks + last.content
            return
        messages.append(Message(role="assistant", content=thinking_blocks))

    def take_thinking() -> List[Dict[str, Any]]:
        blocks = [{"type": "thinking", "thinking": t} for t in pending_thinking]
        pending_thinking.clear()
        return blocks

    def add_system(text: str):
        if text:
            system_parts.append(text)

    def add_user(content: Any):
        flush_pending_thinking()
        if isinstance(content, str):
            if content:
                messages.append(Message(role="user", content=content))
            return
        blocks = _parts_to_blocks(content)
        if not blocks:
            return
        if all(block.get("type") == "text" for block in blocks):
            text = "\n".join(block.get("text", "") for block in blocks)
            if text:
                messages.append(Message(role="user", content=text))
            return
        messages.append(Message(role="user", content=blocks))

    def add_assistant(text: str):
        blocks = [{"type": "text", "text": text}] if text else [{"type": "text", "text": ""}]
        messages.append(Message(role="assistant", content=blocks))

    def append_tool_call(name: str, tool_input: Dict[str, Any], call_id: str):
        blocks = take_thinking()
        blocks.append({
            "type": "tool_use",
            "id": call_id,
            "name": name,
            "input": tool_input,
        })
        messages.append(Message(role="assistant", content=blocks))

    items = req.input
    if isinstance(items, str):
        add_user(items)
    else:
        for item in items or []:
            if not isinstance(item, dict):
                continue
            item_type = item.get("type", "message")

            if item_type == "message":
                role = item.get("role", "user")
                if role in ("system", "developer"):
                    add_system(_parts_to_text(item.get("content")))
                elif role == "assistant":
                    add_assistant(_parts_to_text(item.get("content")))
                else:
                    add_user(item.get("content"))

            elif item_type in ("function_call", "custom_tool_call"):
                raw_name = item.get("name", "")
                exposed = _resolve_exposed_name(exposed_by_key, raw_name, item.get("namespace"))
                if item_type == "custom_tool_call":
                    tool_input = _history_custom_input(item.get("input", ""), exposed)
                else:
                    tool_input = _safe_arguments(item.get("arguments"))
                append_tool_call(
                    exposed,
                    tool_input,
                    item.get("call_id") or item.get("id") or _new_item_id("fc"),
                )

            elif item_type == "local_shell_call":
                action = item.get("action") or {}
                command = action.get("command") if isinstance(action, dict) else None
                if isinstance(command, list):
                    command = " ".join(str(part) for part in command)
                tool_input = {"command": command} if command else {"action": action}
                append_tool_call(
                    _resolve_exposed_name(exposed_by_key, "local_shell", item.get("namespace")),
                    tool_input,
                    item.get("call_id") or item.get("id") or _new_item_id("lsh"),
                )

            elif item_type in ("function_call_output", "custom_tool_call_output", "local_shell_call_output"):
                messages.append(Message(role="user", content=[{
                    "type": "tool_result",
                    "tool_use_id": item.get("call_id", ""),
                    "content": _tool_result_content(item.get("output", ""))
                }]))

            elif item_type == "reasoning":
                text = _reasoning_text(item)
                if text and text.strip():
                    pending_thinking.append(text)

            elif item_type == "additional_tools":
                continue

            else:
                logger.debug(f"[responses] ignoring unsupported input item type={item_type!r}")
                flush_pending_thinking()

    flush_pending_thinking()
    messages = _ensure_tool_pairing(_merge_adjacent_messages(messages))

    tool_choice_raw = req.tool_choice
    tools_out = _flat_tools_to_anthropic(flat_tools) if flat_tools else None
    if tool_choice_raw == "none":
        tools_out = None
    tool_choice_out = _responses_tool_choice_to_anthropic(tool_choice_raw, exposed_by_key)

    max_tokens = req.max_output_tokens
    effort = (req.reasoning or {}).get("effort")
    response_format = _responses_text_format_to_openai(getattr(req, "text", None))

    anthropic_req = AnthropicRequest(
        model=req.model,
        messages=messages,
        system="\n\n".join(system_parts) if system_parts else None,
        max_tokens=max_tokens,
        temperature=getattr(req, "temperature", None),
        top_p=getattr(req, "top_p", None),
        stream=bool(req.stream),
        tools=tools_out,
        tool_choice=tool_choice_out,
    )
    parallel = getattr(req, "parallel_tool_calls", None)
    if parallel is not None:
        anthropic_req.parallel_tool_calls = bool(parallel)
    if effort:
        anthropic_req.reasoning_effort = effort
    if response_format:
        anthropic_req.response_format = response_format
    anthropic_req.tool_meta = tool_meta
    return anthropic_req


def _safe_arguments(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


def _ensure_valid_arguments_json(raw: Any) -> str:
    """Codex dispatches function_call arguments by parsing them as a JSON object.

    A stream cut mid-arguments (or a weak model writing broken JSON) used to produce
    an item Codex replays forever; emit `{}` instead of invalid JSON.
    """
    if not isinstance(raw, str) or not raw.strip():
        return "{}"
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return "{}"
    return raw if isinstance(parsed, dict) else "{}"


# ---------------------------------------------------------------------------
# Response object translation: Anthropic → Responses
# ---------------------------------------------------------------------------

def _clean_thinking_text(raw: Any) -> str:
    """Strip `<think>` tags and surrounding whitespace from a thinking block."""
    if not isinstance(raw, str) or not raw.strip():
        return ""
    cleaned = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL | re.IGNORECASE)
    if "</think>" in cleaned:
        cleaned = cleaned.split("</think>", 1)[-1]
    return cleaned.strip()


def _clean_thinking_delta(raw: Any) -> str:
    """Like `_clean_thinking_text`, but keep spaces between streamed deltas."""
    if not isinstance(raw, str) or not raw:
        return ""
    if "</think>" in raw:
        raw = raw.split("</think>", 1)[-1]
    return re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL | re.IGNORECASE)


def _content_blocks_to_output_items(
    content: List[Dict[str, Any]],
    tool_meta: Optional[Dict[str, Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    text_buffer: List[str] = []

    def flush_text():
        if text_buffer:
            items.append({
                "type": "message",
                "id": _new_item_id("msg"),
                "status": "completed",
                "role": "assistant",
                "content": [{
                    "type": "output_text",
                    "text": "\n".join(text_buffer),
                    "annotations": []
                }],
            })
            text_buffer.clear()

    for block in content:
        block_type = block.get("type")
        if block_type == "thinking":
            cleaned = _clean_thinking_text(block.get("thinking", "") or block.get("text", ""))
            if cleaned:
                flush_text()
                items.append({
                    "type": "reasoning",
                    "id": _new_item_id("rs"),
                    "summary": [{"type": "summary_text", "text": cleaned}],
                    "status": "completed",
                })
            continue
        if block_type == "text" and block.get("text"):
            raw_text = block.get("text", "")
            import re as _re_gc2
            if "</think>" in raw_text:
                head, _, tail = raw_text.partition("</think>")
                tail = tail.strip()
                raw_text = tail if tail else head.strip()
            raw_text = _re_gc2.sub(r"<think>.*?</think>", "", raw_text, flags=_re_gc2.DOTALL | _re_gc2.IGNORECASE).strip()
            if raw_text:
                text_buffer.append(raw_text)
        elif block_type == "tool_use":
            flush_text()
            items.append(_build_tool_output_item(
                tool_meta,
                block.get("name", ""),
                block.get("input", {}),
                block.get("id", ""),
            ))
    flush_text()
    return items


def anthropic_response_to_responses_object(
    resp: AnthropicResponse,
    requested_model: str,
    tool_schemas: Optional[Dict[str, Dict[str, Any]]] = None,
    response_id: Optional[str] = None,
    tool_meta: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    input_tokens = resp.usage.input_tokens
    output_tokens = resp.usage.output_tokens
    cached_tokens = getattr(resp.usage, "cache_read_input_tokens", 0) or 0
    reasoning_tokens = getattr(resp.usage, "reasoning_tokens", 0) or 0

    output = _content_blocks_to_output_items(resp.content, tool_meta=tool_meta)

    if tool_schemas and not any(_is_tool_output_item(i) for i in output):
        full_text = "\n".join(
            part["text"]
            for item in output if item["type"] == "message"
            for part in item["content"]
        )
        for name, payload in _extract_text_tool_calls(full_text, tool_schemas):
            output.append(_build_tool_output_item(
                tool_meta,
                name,
                payload,
                f"call_{uuid.uuid4().hex[:24]}",
            ))

    truncated = resp.stop_reason in ("max_tokens", "length")
    has_tool_call = any(_is_tool_output_item(item) for item in output)
    message_text = "\n".join(
        part.get("text", "")
        for item in output if item.get("type") == "message"
        for part in item.get("content", [])
    ).strip()
    empty_no_tool = bool(tool_schemas) and not has_tool_call and not message_text
    if truncated or empty_no_tool:
        if empty_no_tool:
            log_warn(f"[⚠️] Empty output with tools offered — marking incomplete (likely truncated)")

    response = {
        "id": response_id or _new_item_id("resp"),
        "object": "response",
        "created_at": int(time.time()),
        "status": "incomplete" if (truncated or empty_no_tool) else "completed",
        "model": requested_model,
        "output": output,
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "tools": [],
        "usage": {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
            "input_tokens_details": {"cached_tokens": cached_tokens},
            "output_tokens_details": {"reasoning_tokens": reasoning_tokens},
        },
    }
    if truncated or empty_no_tool:
        response["incomplete_details"] = {"reason": "max_output_tokens"}
    return response


# ---------------------------------------------------------------------------
# Streaming translation: Anthropic SSE events → Responses typed SSE events
# ---------------------------------------------------------------------------

def _sse(event_name: str, payload: Dict[str, Any]) -> str:
    return f"event: {event_name}\ndata: {json.dumps(payload)}\n\n"


class _ResponsesStreamState:
    def __init__(self, requested_model: str, tool_schemas: Optional[Dict[str, Dict[str, Any]]] = None):
        self.model = requested_model
        self.tool_schemas = tool_schemas or {}
        self.response_id = _new_item_id("resp")
        self.created_at = int(time.time())
        self.output_index = -1
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.cached_tokens = 0
        self.reasoning_tokens = 0
        self.collected_items: List[Dict[str, Any]] = []
        self.saw_native_tool_call = False
        self.all_text_parts: List[str] = []
        # active item tracking
        self.item_type: Optional[str] = None
        self.item_id: Optional[str] = None
        self.item_header: Dict[str, Any] = {}
        self.text_buffer = ""
        self.args_buffer = ""

    def next_output_index(self) -> int:
        self.output_index += 1
        return self.output_index

    def base_response(self, status: str = "in_progress") -> Dict[str, Any]:
        return {
            "id": self.response_id,
            "object": "response",
            "created_at": self.created_at,
            "status": status,
            "model": self.model,
            "output": [],
            "usage": None,
        }

    def final_response(self, status: str = "completed") -> Dict[str, Any]:
        total = self.prompt_tokens + self.completion_tokens
        return {
            "id": self.response_id,
            "object": "response",
            "created_at": self.created_at,
            "status": status,
            "model": self.model,
            "output": self.collected_items,
            "usage": {
                "input_tokens": self.prompt_tokens,
                "output_tokens": self.completion_tokens,
                "total_tokens": total,
                "input_tokens_details": {"cached_tokens": self.cached_tokens},
                "output_tokens_details": {"reasoning_tokens": self.reasoning_tokens},
            },
        }


async def _events_as_error_event(events: AsyncIterator[SSEEvent]) -> AsyncIterator[SSEEvent]:
    """Turn a provider exception into an `error` event so the translator can shape
    `response.failed` with the response id and Codex-compatible error code."""
    try:
        async for event in events:
            yield event
    except Exception as exc:
        info = extract_upstream_error(exc)
        if exc.__class__.__name__ == "RateLimitError":
            info.code = "rate_limit_error"
            info.error_type = "rate_limit_error"
        error: Dict[str, Any] = {
            "message": info.message or str(exc),
            "code": info.code,
            "type": info.error_type,
        }
        if info.param:
            error["param"] = info.param
        yield SSEEvent(event="error", data={"type": "error", "error": error})


async def anthropic_events_to_responses_stream(
    events: AsyncIterator[SSEEvent],
    requested_model: str,
    tool_schemas: Optional[Dict[str, Dict[str, Any]]] = None,
    tool_meta: Optional[Dict[str, Dict[str, Any]]] = None,
    on_complete: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> AsyncIterator[str]:
    state = _ResponsesStreamState(requested_model, tool_schemas)

    yield _sse("response.created", {
        "type": "response.created",
        "sequence_number": 0,
        "response": state.base_response(),
    })

    seq = 1

    async for event in _events_as_error_event(events):
        data = event.data
        event_type = data.get("type")

        if event_type == "message_start":
            usage = data.get("message", {}).get("usage", {}) or {}
            if isinstance(usage, dict):
                if usage.get("input_tokens"):
                    state.prompt_tokens = usage.get("input_tokens", 0)
                if usage.get("cache_read_input_tokens"):
                    state.cached_tokens = usage.get("cache_read_input_tokens", 0)
                if usage.get("reasoning_tokens"):
                    state.reasoning_tokens = usage.get("reasoning_tokens", 0)

        elif event_type == "content_block_start":
            block = data.get("content_block", {})
            block_type = block.get("type")
            if block_type == "thinking":
                cleaned = _clean_thinking_text(block.get("thinking", "") or block.get("text", ""))
                index = state.next_output_index()
                state.item_type = "reasoning"
                state.item_id = _new_item_id("rs")
                state.text_buffer = ""
                header = {
                    "type": "reasoning", "id": state.item_id,
                    "summary": [], "status": "in_progress",
                }
                state.item_header = header
                yield _sse("response.output_item.added", {
                    "type": "response.output_item.added",
                    "sequence_number": seq, "output_index": index, "item": header,
                }); seq += 1
                yield _sse("response.reasoning_summary_part.added", {
                    "type": "response.reasoning_summary_part.added",
                    "sequence_number": seq, "item_id": state.item_id,
                    "output_index": index, "summary_index": 0,
                    "part": {"type": "summary_text", "text": ""},
                }); seq += 1
                if cleaned:
                    state.text_buffer = cleaned
                    yield _sse("response.reasoning_summary_text.delta", {
                        "type": "response.reasoning_summary_text.delta",
                        "sequence_number": seq, "item_id": state.item_id,
                        "output_index": index, "summary_index": 0, "delta": cleaned,
                    }); seq += 1
                continue
            if block_type not in ("text", "tool_use"):
                logger.debug(f"[responses] ignoring unsupported content block type={block_type!r}")
                continue
            index = state.next_output_index()

            if block_type == "text":
                state.item_type = "message"
                state.item_id = _new_item_id("msg")
                state.text_buffer = ""
                header = {
                    "type": "message", "id": state.item_id,
                    "role": "assistant", "status": "in_progress", "content": []
                }
            else:
                tool_name = block.get("name", "")
                meta = _tool_meta_for(tool_meta, tool_name)
                original_name = meta.get("name") or tool_name
                namespace = meta.get("namespace")
                call_id = _strip_toolu(block.get("id", ""))
                state.args_buffer = ""
                state.saw_native_tool_call = True
                if meta.get("custom"):
                    state.item_type = "custom_tool_call"
                    state.item_id = _new_item_id("ctc")
                    header = {
                        "type": "custom_tool_call", "id": state.item_id,
                        "call_id": call_id, "name": original_name,
                        "input": "", "status": "in_progress",
                    }
                else:
                    state.item_type = "function_call"
                    state.item_id = _new_item_id("fc")
                    header = {
                        "type": "function_call", "id": state.item_id,
                        "call_id": call_id, "name": original_name,
                        "arguments": "", "status": "in_progress",
                    }
                if namespace:
                    header["namespace"] = namespace

            state.item_header = header
            yield _sse("response.output_item.added", {
                "type": "response.output_item.added",
                "sequence_number": seq, "output_index": index, "item": header,
            }); seq += 1

            if state.item_type == "message":
                yield _sse("response.content_part.added", {
                    "type": "response.content_part.added",
                    "sequence_number": seq, "item_id": state.item_id,
                    "output_index": index, "content_index": 0,
                    "part": {"type": "output_text", "text": "", "annotations": []},
                }); seq += 1

        elif event_type == "content_block_delta":
            delta = data.get("delta", {})
            delta_type = delta.get("type")
            if delta_type == "thinking_delta":
                cleaned_td = _clean_thinking_delta(
                    delta.get("thinking", "") or delta.get("text", "") or ""
                )
                if cleaned_td:
                    if state.item_type != "reasoning":
                        idx_td = state.next_output_index()
                        state.item_type = "reasoning"
                        state.item_id = _new_item_id("rs")
                        state.text_buffer = ""
                        hdr_td = {"type": "reasoning", "id": state.item_id, "summary": [], "status": "in_progress"}
                        state.item_header = hdr_td
                        yield _sse("response.output_item.added", {"type": "response.output_item.added", "sequence_number": seq, "output_index": idx_td, "item": hdr_td}); seq += 1
                        yield _sse("response.reasoning_summary_part.added", {"type": "response.reasoning_summary_part.added", "sequence_number": seq, "item_id": state.item_id, "output_index": idx_td, "summary_index": 0, "part": {"type": "summary_text", "text": ""}}); seq += 1
                    state.text_buffer += cleaned_td
                    yield _sse("response.reasoning_summary_text.delta", {"type": "response.reasoning_summary_text.delta", "sequence_number": seq, "item_id": state.item_id, "output_index": state.output_index, "summary_index": 0, "delta": cleaned_td}); seq += 1
                continue
            index = state.output_index

            if delta_type == "text_delta":
                if state.item_type != "message":
                    continue
                text = _clean_thinking_delta(delta.get("text", ""))
                if not text:
                    continue
                state.text_buffer += text
                yield _sse("response.output_text.delta", {
                    "type": "response.output_text.delta",
                    "sequence_number": seq, "item_id": state.item_id,
                    "output_index": index, "content_index": 0, "delta": text,
                }); seq += 1

            elif delta_type == "input_json_delta":
                if state.item_type not in ("function_call", "custom_tool_call"):
                    continue
                args = delta.get("partial_json", "")
                state.args_buffer += args
                if state.item_type == "function_call":
                    yield _sse("response.function_call_arguments.delta", {
                        "type": "response.function_call_arguments.delta",
                        "sequence_number": seq, "item_id": state.item_id,
                        "output_index": index, "delta": args,
                    }); seq += 1

        elif event_type == "content_block_stop":
            if state.item_type is None and state.output_index == -1:
                continue
            index = state.output_index

            if state.item_type == "message":
                final_text = state.text_buffer
                state.all_text_parts.append(final_text)
                final_part = {"type": "output_text", "text": final_text, "annotations": []}

                yield _sse("response.output_text.done", {
                    "type": "response.output_text.done",
                    "sequence_number": seq, "item_id": state.item_id,
                    "output_index": index, "content_index": 0, "text": final_text,
                }); seq += 1
                yield _sse("response.content_part.done", {
                    "type": "response.content_part.done",
                    "sequence_number": seq, "item_id": state.item_id,
                    "output_index": index, "content_index": 0, "part": final_part,
                }); seq += 1
                done_item = {
                    "type": "message", "id": state.item_id, "status": "completed",
                    "role": "assistant", "content": [final_part]
                }
            elif state.item_type == "reasoning":
                final_text = state.text_buffer.strip()
                final_part = {"type": "summary_text", "text": final_text}
                yield _sse("response.reasoning_summary_text.done", {
                    "type": "response.reasoning_summary_text.done",
                    "sequence_number": seq, "item_id": state.item_id,
                    "output_index": index, "summary_index": 0, "text": final_text,
                }); seq += 1
                yield _sse("response.reasoning_summary_part.done", {
                    "type": "response.reasoning_summary_part.done",
                    "sequence_number": seq, "item_id": state.item_id,
                    "output_index": index, "summary_index": 0, "part": final_part,
                }); seq += 1
                done_item = {
                    "type": "reasoning", "id": state.item_id,
                    "summary": [final_part], "status": "completed",
                }
            elif state.item_type in ("function_call", "custom_tool_call"):
                if state.item_type == "custom_tool_call":
                    custom_input = _raw_custom_input(_safe_arguments(state.args_buffer))
                    yield _sse("response.custom_tool_call_input.delta", {
                        "type": "response.custom_tool_call_input.delta",
                        "sequence_number": seq, "item_id": state.item_id,
                        "output_index": index, "delta": custom_input,
                    }); seq += 1
                    done_item = dict(state.item_header)
                    done_item["input"] = custom_input
                    done_item["status"] = "completed"
                else:
                    final_args = _ensure_valid_arguments_json(state.args_buffer)
                    yield _sse("response.function_call_arguments.done", {
                        "type": "response.function_call_arguments.done",
                        "sequence_number": seq, "item_id": state.item_id,
                        "output_index": index, "arguments": final_args,
                    }); seq += 1
                    done_item = dict(state.item_header)
                    done_item["arguments"] = final_args
                    done_item["status"] = "completed"
            else:
                continue

            yield _sse("response.output_item.done", {
                "type": "response.output_item.done",
                "sequence_number": seq, "output_index": index, "item": done_item,
            }); seq += 1
            state.collected_items.append(done_item)
            state.item_type = None

        elif event_type == "message_delta":
            usage = data.get("usage", {}) or {}
            if not isinstance(usage, dict):
                usage = {}
            if "output_tokens" in usage:
                state.completion_tokens = usage.get("output_tokens", state.completion_tokens) or 0
            if usage.get("input_tokens"):
                state.prompt_tokens = usage.get("input_tokens", state.prompt_tokens) or state.prompt_tokens
            if usage.get("cache_read_input_tokens"):
                state.cached_tokens = usage.get("cache_read_input_tokens", state.cached_tokens) or 0
            if usage.get("reasoning_tokens"):
                state.reasoning_tokens = usage.get("reasoning_tokens", state.reasoning_tokens) or 0
            # remember upstream truncation so we can surface incomplete
            sr = data.get("delta", {}).get("stop_reason")
            if sr in ("max_tokens", "length"):
                state._truncated = True  # type: ignore

        elif event_type == "error":
            error_obj = data.get("error") if isinstance(data.get("error"), dict) else {}
            message = error_obj.get("message") or data.get("message") or "Unknown provider error"
            code = error_obj.get("code") if isinstance(error_obj.get("code"), str) else None
            error_type = error_obj.get("type") if isinstance(error_obj.get("type"), str) else None
            param = error_obj.get("param") if isinstance(error_obj.get("param"), str) else None
            if is_context_length_error(" ".join(part for part in (message, code or "", error_type or "") if part)):
                code = "context_length_exceeded"
                error_type = "invalid_request_error"
            info = ErrorInfo(
                status=400 if code == "context_length_exceeded" else 500,
                message=message,
                code=code,
                error_type=error_type,
                param=param,
            )
            yield _sse("response.failed", responses_failed_payload(state.final_response(), info, seq))
            return

        elif event_type == "message_stop":
            break

    # Rescue pass: if the model never emitted a native tool call, check whether
    # it wrote one as plain text (weak models imitate "functions.exec: {...}" or
    # "<tool_call> FUNCTION ...") and re-emit it as a real function_call item so
    # Codex can execute it.
    if state.tool_schemas and not state.saw_native_tool_call:
        full_text = "\n".join(state.all_text_parts)
        for name, payload in _extract_text_tool_calls(full_text, state.tool_schemas):
            index = state.next_output_index()
            done_item = _build_tool_output_item(
                tool_meta,
                name,
                payload,
                f"call_{uuid.uuid4().hex[:24]}",
            )
            if done_item["type"] == "custom_tool_call":
                header = {**done_item, "input": "", "status": "in_progress"}
                yield _sse("response.output_item.added", {
                    "type": "response.output_item.added",
                    "sequence_number": seq, "output_index": index, "item": header,
                }); seq += 1
                yield _sse("response.custom_tool_call_input.delta", {
                    "type": "response.custom_tool_call_input.delta",
                    "sequence_number": seq, "item_id": done_item["id"],
                    "output_index": index, "delta": done_item["input"],
                }); seq += 1
            else:
                header = {**done_item, "arguments": "", "status": "in_progress"}
                args_json = done_item["arguments"]
                yield _sse("response.output_item.added", {
                    "type": "response.output_item.added",
                    "sequence_number": seq, "output_index": index, "item": header,
                }); seq += 1
                yield _sse("response.function_call_arguments.delta", {
                    "type": "response.function_call_arguments.delta",
                    "sequence_number": seq, "item_id": done_item["id"],
                    "output_index": index, "delta": args_json,
                }); seq += 1
                yield _sse("response.function_call_arguments.done", {
                    "type": "response.function_call_arguments.done",
                    "sequence_number": seq, "item_id": done_item["id"],
                    "output_index": index, "arguments": args_json,
                }); seq += 1
            yield _sse("response.output_item.done", {
                "type": "response.output_item.done",
                "sequence_number": seq, "output_index": index, "item": done_item,
            }); seq += 1
            state.collected_items.append(done_item)

    truncated = bool(getattr(state, "_truncated", False))
    # empty output with tools = likely truncation even if no explicit flag
    has_payload = any(
        item.get("type") in ("message", "function_call", "custom_tool_call")
        for item in state.collected_items
    )
    if not truncated and state.tool_schemas and not has_payload:
        truncated = True
    status = "incomplete" if truncated else "completed"
    final = state.final_response(status=status)
    if truncated:
        final["incomplete_details"] = {"reason": "max_output_tokens"}
        log_warn(f"[⚠️] Responses stream truncated — surfacing incomplete")
    if on_complete is not None:
        try:
            on_complete(final)
        except Exception:
            pass
    terminal_event = "response.incomplete" if truncated else "response.completed"
    yield _sse(terminal_event, {
        "type": terminal_event,
        "sequence_number": seq,
        "response": final,
    })


# ---------------------------------------------------------------------------
# Agentic retry — free models sometimes narrate ("let me check the files…")
# instead of emitting a tool call. When tools were offered and the model
# replies with action-intent narration only, the proxy retries (with a nudge)
# instead of letting the turn die.
# ---------------------------------------------------------------------------

AGENTIC_NUDGE = (
    "CRITICAL: You are an autonomous coding agent. If you intend to inspect, "
    "run, create or change anything, you MUST emit the corresponding tool call "
    "in this reply. Do NOT describe what you are about to do and stop — call the "
    "tool now and keep working until the task is fully done. Never output tool "
    "calls as plain text (no <tool_call>, no functions.exec:)."
)

_INTENT_RE = re.compile(
    r"(?i)\b("
    r"i'll|i will|i'm going to|let me|shall i|may i|"
    r"để mình|mình sẽ|mình đang|mình thử|tôi sẽ|tôi đang|cho mình|"
    r"bắt đầu|khám phá|xem thử|chạy thử|demo|"
    r"tiếp tục|tiếp theo|làm tiếp|chạy tiếp|mình tiếp|tôi tiếp|giờ mình|giờ tôi|continuing"
    r")\b"
)


def looks_like_action_narration(text: str) -> bool:
    """True when the reply announces an action instead of taking it."""
    if not text:
        return False
    return bool(_INTENT_RE.search(text))


def stream_events(events: List[SSEEvent]) -> AsyncIterator[SSEEvent]:
    async def _gen():
        for ev in events:
            yield ev
    return _gen()


def has_native_tool_call(events: List[SSEEvent]) -> bool:
    if any(
        ev.data.get("type") == "content_block_start"
        and ev.data.get("content_block", {}).get("type") == "tool_use"
        for ev in events
    ):
        return True
    for ev in events:
        if ev.data.get("type") == "content_block_delta" and ev.data.get("delta", {}).get("type") == "input_json_delta":
            if ev.data.get("delta", {}).get("partial_json"):
                return True
    return False


def _is_garbled(text: str) -> bool:
    if not text or len(text.strip()) < 80:
        return False
    alnum = sum(c.isalnum() for c in text)
    ratio = alnum / max(len(text), 1)
    if ratio < 0.35:
        return True
    repeating = any(text.count(substr) > 5 for substr in set(text.split()[:20]) if len(substr) > 8)
    if repeating:
        return True
    words = text.split()
    if len(words) > 12 and len(set(words)) < len(words) * 0.35:
        return True
    return False


def stream_text(events: List[SSEEvent]) -> str:
    return "".join(
        ev.data.get("delta", {}).get("text", "")
        for ev in events
        if ev.data.get("type") == "content_block_delta"
        and ev.data.get("delta", {}).get("type") == "text_delta"
    )


def response_text(resp: AnthropicResponse) -> str:
    return "\n".join(
        b.get("text", "") for b in resp.content if b.get("type") == "text"
    )
