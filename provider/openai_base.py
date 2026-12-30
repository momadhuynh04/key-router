import copy
import json
import re
import uuid
from typing import Any, AsyncIterator, Dict, List, Optional

import httpx

from config.logging import log_warn
from models.anthropic import AnthropicRequest, AnthropicResponse, AnthropicUsage
from models.events import SSEEvent
from provider.base import is_anthropic_server_tool, BaseProvider
from proxy.errors import is_context_length_error as _is_context_length_error
from proxy.image_utils import anthropic_block_to_image_url
from proxy.token_estimate import estimate_openai_tokens

_EFFORT_MAP = {
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "xhigh",
    "max": "xhigh",
}


def _extract_reasoning_text(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    if isinstance(raw, list):
        parts: List[str] = []
        for item in raw:
            if isinstance(item, dict):
                txt = item.get("text") or item.get("summary") or item.get("content") or ""
                if isinstance(txt, str) and txt:
                    parts.append(txt)
            elif item:
                parts.append(str(item))
        return "".join(parts)
    if isinstance(raw, dict):
        txt = raw.get("text") or raw.get("content") or raw.get("summary") or ""
        return txt if isinstance(txt, str) else ""
    return ""


def _anthropic_content_to_openai(role: str, content: Any) -> List[Dict[str, Any]]:
    """
    Convert an Anthropic message (role + content) to a list of OpenAI-format messages.
    Handles text, thinking, document text, tool_use (assistant calling tools),
    and tool_result (user returning results).
    """
    if isinstance(content, str):
        return [{"role": role, "content": content}]
    if not isinstance(content, list):
        return [{"role": role, "content": str(content or "")}]

    messages: List[Dict[str, Any]] = []
    text_parts: List[str] = []
    thinking_parts: List[str] = []
    image_parts: List[Dict[str, Any]] = []
    tool_images: List[Dict[str, Any]] = []
    tool_calls: List[Dict[str, Any]] = []

    for block in content:
        if not isinstance(block, dict):
            continue
        block_type = block.get("type")

        if block_type == "text":
            txt = block.get("text")
            if isinstance(txt, str):
                text_parts.append(txt)
        elif block_type == "image":
            url = anthropic_block_to_image_url(block)
            if url:
                image_parts.append({"type": "image_url", "image_url": {"url": url}})
        elif block_type == "document":
            source = block.get("source")
            if isinstance(source, dict) and source.get("type") == "text" and isinstance(source.get("data"), str):
                text_parts.append(source["data"])
        elif block_type == "thinking":
            tval = block.get("thinking")
            if not isinstance(tval, str):
                tval = block.get("text") or ""
            if isinstance(tval, str) and tval:
                thinking_parts.append(tval)

        elif block_type == "tool_use":
            raw_id = block.get("id") or f"call_{uuid.uuid4().hex}"
            raw_id = str(raw_id)
            tc_id = raw_id[6:] if raw_id.startswith("toolu_") else raw_id
            tool_input = block.get("input")
            if tool_input is None:
                tool_input = {}
            tool_calls.append({
                "id": tc_id,
                "type": "function",
                "function": {
                    "name": str(block.get("name") or ""),
                    "arguments": json.dumps(tool_input, ensure_ascii=False)
                    if not isinstance(tool_input, str)
                    else tool_input,
                },
            })

        elif block_type == "tool_result":
            result_content = block.get("content")
            if result_content is None:
                result_content = ""
            elif isinstance(result_content, list):
                result_texts: List[str] = []
                for part in result_content:
                    if not isinstance(part, dict):
                        continue
                    ptype = part.get("type")
                    if ptype == "text":
                        ptxt = part.get("text")
                        if isinstance(ptxt, str):
                            result_texts.append(ptxt)
                    elif ptype == "image":
                        # OpenAI tool messages are text-only; the image is attached as a
                        # follow-up user message so the model can actually see it.
                        url = anthropic_block_to_image_url(part)
                        if url:
                            tool_images.append({"type": "image_url", "image_url": {"url": url}})
                    elif ptype == "document":
                        source = part.get("source")
                        if isinstance(source, dict) and source.get("type") == "text" and isinstance(source.get("data"), str):
                            result_texts.append(source["data"])
                result_content = "\n".join(result_texts)
            elif not isinstance(result_content, str):
                result_content = json.dumps(result_content, ensure_ascii=False)
            if block.get("is_error") and not str(result_content).startswith("[error]"):
                result_content = f"[error] {result_content}" if result_content else "[error]"
            raw_id = str(block.get("tool_use_id") or "")
            tc_id = raw_id[6:] if raw_id.startswith("toolu_") else raw_id
            messages.append({
                "role": "tool",
                "tool_call_id": tc_id,
                "content": result_content,
            })

    if role == "assistant" and (text_parts or tool_calls):
        msg: Dict[str, Any] = {"role": "assistant"}
        msg["content"] = "\n".join(text_parts) if text_parts else ""
        if tool_calls:
            msg["tool_calls"] = tool_calls
        messages.insert(0, msg)
    elif role == "user":
        content_text = "\n".join(text_parts or thinking_parts)
        parts: List[Dict[str, Any]] = []
        if content_text:
            parts.append({"type": "text", "text": content_text})
        parts.extend(image_parts)
        parts.extend(tool_images)
        if parts:
            # Tool messages must stay directly after the assistant `tool_calls`
            # message, so any user text/images follow them.
            if len(parts) == 1 and parts[0]["type"] == "text":
                messages.append({"role": "user", "content": content_text})
            else:
                if tool_images and not content_text:
                    parts.insert(0, {"type": "text", "text": "[images returned by tool call]"})
                messages.append({"role": "user", "content": parts})

    return messages


NO_TOOL_RESULT = "[no result: the tool call did not complete]"


def _repair_tool_call_pairing(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Make the history satisfiable by OpenAI's strict tool-call rules.

    Every assistant `tool_calls` entry must be followed by one `tool` message per
    id, with nothing in between. Anthropic history can violate that in several ways:

    - an interrupted tool call never gets a `tool_result` (fill a placeholder),
    - a user turn can carry text alongside `tool_result` blocks (move the text after
      the tool messages),
    - parallel tool calls arrive as *consecutive assistant messages* (Claude Code
      emits one assistant turn per parallel `Read`). OpenAI rejects two adjacent
      assistant `tool_calls` turns, so they are merged into one.
    - a `tool_result` that returns images produces a `tool` message followed by a
      user image message, which otherwise lands between two tool messages. Any user
      messages found while collecting a tool turn are deferred until after it.
    """
    repaired: List[Dict[str, Any]] = []
    index = 0
    total = len(messages)
    while index < total:
        message = messages[index]
        index += 1
        if message.get("role") == "tool":
            continue
        if message.get("role") != "assistant":
            repaired.append(message)
            continue

        merged_calls = list(message.get("tool_calls") or [])
        content_parts: List[str] = []
        if isinstance(message.get("content"), str) and message["content"]:
            content_parts.append(message["content"])
        # Fold a run of consecutive assistant turns when any of them calls tools.
        while index < total and messages[index].get("role") == "assistant":
            following = messages[index]
            following_calls = following.get("tool_calls") or []
            if not (merged_calls or following_calls):
                break
            index += 1
            merged_calls.extend(following_calls)
            if isinstance(following.get("content"), str) and following["content"]:
                content_parts.append(following["content"])

        if not merged_calls:
            repaired.append(message)
            continue

        repaired.append({**message, "content": "\n".join(content_parts), "tool_calls": merged_calls})
        expected: List[str] = []
        for call in merged_calls:
            call_id = call.get("id")
            if call_id and call_id not in expected:
                expected.append(call_id)

        found: Dict[str, Dict[str, Any]] = {}
        deferred: List[Dict[str, Any]] = []
        while index < total and messages[index].get("role") in ("tool", "user"):
            candidate = messages[index]
            index += 1
            if candidate.get("role") == "tool":
                call_id = candidate.get("tool_call_id")
                if call_id in expected and call_id not in found:
                    found[call_id] = candidate
            else:
                deferred.append(candidate)
        for call_id in expected:
            repaired.append(found.get(call_id) or {"role": "tool", "tool_call_id": call_id, "content": NO_TOOL_RESULT})
        repaired.extend(deferred)
    return repaired


def _sanitize_json_schema(node: Any, is_cohere: bool = False) -> None:
    if isinstance(node, dict):
        if "pattern" in node:
            pat = node.get("pattern")
            if not isinstance(pat, str):
                node.pop("pattern", None)
            else:
                try:
                    re.compile(pat)
                except re.error:
                    node.pop("pattern", None)
                if is_cohere:
                    node.pop("pattern", None)
        for v in list(node.values()):
            _sanitize_json_schema(v, is_cohere)
    elif isinstance(node, list):
        for item in node:
            _sanitize_json_schema(item, is_cohere)


def _anthropic_tools_to_openai(tools: List[Dict[str, Any]], is_cohere: bool = False) -> List[Dict[str, Any]]:
    """Convert Anthropic tool definitions to OpenAI function-calling format.

    Skips Anthropic-hosted server tools (e.g. `web_search_20250305`,
    `tool_search_tool_*`) that have no `input_schema`.
    """
    result: List[Dict[str, Any]] = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        if is_anthropic_server_tool(tool):
            continue
        name = tool.get("name")
        if not name:
            continue
        raw_schema = tool.get("input_schema")
        if isinstance(raw_schema, dict) and raw_schema:
            schema = copy.deepcopy(raw_schema)
            _sanitize_json_schema(schema, is_cohere=is_cohere)
            schema.setdefault("type", "object")
            if schema.get("type") == "object":
                schema.setdefault("properties", {})
        else:
            schema = {"type": "object", "properties": {}}
        result.append({
            "type": "function",
            "function": {
                "name": str(name),
                "description": str(tool.get("description") or ""),
                "parameters": schema,
            },
        })
    return result


def _openai_tool_calls_to_anthropic(tool_calls: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Convert OpenAI tool_calls in a response to Anthropic tool_use content blocks."""
    blocks: List[Dict[str, Any]] = []
    for tc in tool_calls or []:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") or {}
        if not isinstance(fn, dict):
            fn = {}
        raw_args = fn.get("arguments")
        if isinstance(raw_args, dict):
            input_data = raw_args
        elif isinstance(raw_args, str) and raw_args.strip():
            try:
                parsed = json.loads(raw_args)
                input_data = parsed if isinstance(parsed, dict) else {}
            except (json.JSONDecodeError, TypeError):
                input_data = {}
        else:
            input_data = {}

        raw_id = tc.get("id") or f"call_{uuid.uuid4().hex}"
        raw_id = str(raw_id)
        tc_id = raw_id if raw_id.startswith("toolu_") else f"toolu_{raw_id}"

        blocks.append({
            "type": "tool_use",
            "id": tc_id,
            "name": str(fn.get("name") or ""),
            "input": input_data,
        })
    return blocks


def _extract_effort_from_request(anthropic_request: AnthropicRequest) -> Optional[str]:
    """Derive OpenAI `reasoning_effort` from Codex `reasoning_effort`, Claude `output_config.effort`,
    or Claude `thinking` (`enabled` with `budget_tokens` or `adaptive`).
    """
    effort = getattr(anthropic_request, "reasoning_effort", None)
    if isinstance(effort, str) and effort.strip():
        return effort.strip()
    thinking = anthropic_request.thinking
    if thinking is None:
        return None
    if thinking.type == "disabled":
        return None
    out_cfg = getattr(anthropic_request, "output_config", None)
    if isinstance(out_cfg, dict):
        cfg_effort = str(out_cfg.get("effort") or "").lower().strip()
        if cfg_effort in _EFFORT_MAP:
            return _EFFORT_MAP[cfg_effort]
    if thinking.type == "adaptive":
        return "high"
    if thinking.type == "enabled":
        budget = thinking.budget_tokens or 4000
        if budget > 16000:
            return "xhigh"
        if budget > 8000:
            return "high"
        if budget > 2000:
            return "medium"
        return "low"
    return None


class _ThinkTagSplitter:
    """Stateful streaming splitter for `<think>...</think>` tags inside `delta.content`.

    Splits genuine `<think>...</think>` wrappers into `(thinking_chunk, text_chunk)`
    without corrupting code/prose that merely mentions `</think>` when no `<think>`
    was opened.
    """

    def __init__(self) -> None:
        self.in_think = False
        self._buf = ""

    def feed(self, chunk: str) -> tuple[str, str]:
        if not chunk:
            return "", ""
        self._buf += chunk
        think_out: List[str] = []
        text_out: List[str] = []
        while self._buf:
            if not self.in_think:
                idx = self._buf.lower().find("<think>")
                if idx != -1:
                    if idx > 0:
                        text_out.append(self._buf[:idx])
                    self._buf = self._buf[idx + len("<think>"):]
                    self.in_think = True
                    continue
                # Hold back potential partial `<think>` prefix at chunk end
                hold = self._partial_suffix_len(self._buf, "<think>")
                if hold:
                    text_out.append(self._buf[:-hold])
                    self._buf = self._buf[-hold:]
                else:
                    text_out.append(self._buf)
                    self._buf = ""
                break
            else:
                idx = self._buf.lower().find("</think>")
                if idx != -1:
                    if idx > 0:
                        think_out.append(self._buf[:idx])
                    self._buf = self._buf[idx + len("</think>"):]
                    self.in_think = False
                    continue
                hold = self._partial_suffix_len(self._buf, "</think>")
                if hold:
                    think_out.append(self._buf[:-hold])
                    self._buf = self._buf[-hold:]
                else:
                    think_out.append(self._buf)
                    self._buf = ""
                break
        return "".join(think_out), "".join(text_out)

    def flush(self) -> tuple[str, str]:
        rem = self._buf
        self._buf = ""
        if not rem:
            return "", ""
        return (rem, "") if self.in_think else ("", rem)

    @staticmethod
    def _partial_suffix_len(text: str, tag: str) -> int:
        lower = text.lower()
        max_len = min(len(lower), len(tag) - 1)
        for length in range(max_len, 0, -1):
            if lower.endswith(tag[:length]):
                return length
        return 0


class OpenAIBaseProvider(BaseProvider):
    supports_openai: bool = True
    """
    Shared base provider for any OpenAI Chat Completions compatible API.
    Handles full Anthropic ↔ OpenAI translation including tool use.
    """
    def __init__(self, target_model: str, base_url: str, api_key: str):
        super().__init__(target_model)
        self.base_url = base_url
        self.api_key = api_key

    def _get_headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

    async def translate_request(self, anthropic_request: AnthropicRequest) -> Dict[str, Any]:
        """Convert Anthropic Messages request to OpenAI Chat Completions request."""
        messages: List[Dict[str, Any]] = []

        if anthropic_request.system:
            system_content = anthropic_request.system
            if isinstance(system_content, list):
                system_content = "\n".join(
                    m.get("text", "")
                    for m in system_content
                    if isinstance(m, dict) and m.get("type") == "text" and isinstance(m.get("text"), str)
                )
            if system_content:
                messages.append({"role": "system", "content": system_content})

        for msg in anthropic_request.messages:
            converted = _anthropic_content_to_openai(msg.role, msg.content)
            messages.extend(converted)

        messages = _repair_tool_call_pairing(messages)

        body: Dict[str, Any] = {
            "model": self.target_model,
            "messages": messages,
            "stream": anthropic_request.stream,
        }
        if body.get("stream"):
            # Ask for the final usage chunk; without it streaming turns report 0 tokens
            # and clients never learn how full the context is (they skip auto-compact).
            body["stream_options"] = {"include_usage": True}

        target_lower = self.target_model.lower()
        is_nemotron = "nemotron" in target_lower
        is_deepseek_reasoner = "deepseek" in target_lower and ("reasoner" in target_lower or "r1" in target_lower)
        if is_nemotron:
            # `extra_body` is a LiteLLM SDK concept — sending it as a JSON field makes strict
            # OpenAI-compatible servers (NVIDIA NIM) reject the whole request.
            body.setdefault("chat_template_kwargs", {})["enable_thinking"] = False
            body["enable_thinking"] = False
            if "max_tokens" not in body and not getattr(anthropic_request, "_retry_max_tokens", None):
                body["max_tokens"] = 8192

        # Respect explicit max_tokens; on agentic retry we bump it if truncated
        if anthropic_request.model_fields_set and "max_tokens" in anthropic_request.model_fields_set:
            if anthropic_request.max_tokens is not None:
                body["max_tokens"] = anthropic_request.max_tokens
        if hasattr(anthropic_request, "_retry_max_tokens") and getattr(anthropic_request, "_retry_max_tokens"):
            body["max_tokens"] = getattr(anthropic_request, "_retry_max_tokens")
        if anthropic_request.temperature is not None:
            body["temperature"] = anthropic_request.temperature
        if anthropic_request.top_p is not None:
            body["top_p"] = anthropic_request.top_p
        if anthropic_request.stop_sequences:
            body["stop"] = anthropic_request.stop_sequences
        response_format = getattr(anthropic_request, "response_format", None)
        if response_format:
            body["response_format"] = response_format

        if not is_nemotron and "deepseek" in target_lower and not is_deepseek_reasoner:
            body["thinking"] = {"type": "disabled"}
            body.pop("reasoning_effort", None)
        elif not is_nemotron:
            effort = _extract_effort_from_request(anthropic_request)
            if effort:
                body["reasoning_effort"] = effort

        if anthropic_request.tools:
            _is_cohere = "cohere" in target_lower or "north" in target_lower
            oai_tools = _anthropic_tools_to_openai(anthropic_request.tools, is_cohere=_is_cohere)
            if oai_tools:
                body["tools"] = oai_tools
                tc = anthropic_request.tool_choice
                disable_parallel = False
                if isinstance(tc, dict):
                    t = tc.get("type")
                    disable_parallel = bool(tc.get("disable_parallel_tool_use"))
                    if t == "none":
                        body["tool_choice"] = "none"
                    elif t == "any":
                        body["tool_choice"] = "required"
                    elif t == "auto":
                        body["tool_choice"] = "auto"
                    elif t == "tool" and tc.get("name"):
                        body["tool_choice"] = {"type": "function", "function": {"name": tc["name"]}}
                parallel = getattr(anthropic_request, "parallel_tool_calls", None)
                if disable_parallel:
                    body["parallel_tool_calls"] = False
                elif parallel is not None and body.get("tool_choice") != "none":
                    body["parallel_tool_calls"] = bool(parallel)
                elif body.get("tool_choice") != "none":
                    body["parallel_tool_calls"] = True

        return body

    @staticmethod
    def _strip_rejected_optional_fields(request_body: Dict[str, Any], err_text: str) -> bool:
        """Remove optional/vendor fields that a strict OpenAI-compatible gateway rejected."""
        lower = (err_text or "").lower()
        removed = False
        for field in (
            "stream_options",
            "thinking",
            "chat_template_kwargs",
            "enable_thinking",
            "reasoning_effort",
            "parallel_tool_calls",
        ):
            if field in request_body and (
                field in lower
                or ("extra inputs are not permitted" in lower and field in ("thinking", "chat_template_kwargs", "enable_thinking"))
                or ("unrecognized request argument" in lower and field in ("thinking", "chat_template_kwargs", "enable_thinking"))
            ):
                request_body.pop(field, None)
                removed = True
        return removed

    @staticmethod
    def _map_finish_reason(openai_reason: str | None, has_tool_calls: bool) -> str | None:
        # Always surface truncation — even when tool_calls present (truncated mid-JSON).
        if openai_reason == "length":
            return "max_tokens"
        if has_tool_calls:
            return "tool_use"
        m = {"tool_calls": "tool_use", "content_filter": "stop_sequence", "stop": "end_turn", "end_turn": "end_turn"}
        return m.get(openai_reason, openai_reason) if openai_reason else None

    async def translate_response(self, provider_response: Dict[str, Any]) -> AnthropicResponse:
        choices = provider_response.get("choices") or []
        choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
        message = choice.get("message") or {}
        if not isinstance(message, dict):
            message = {}
        raw_finish = choice.get("finish_reason")

        content_blocks: List[Dict[str, Any]] = []

        reasoning_raw = message.get("reasoning_content")
        if reasoning_raw is None:
            reasoning_raw = message.get("reasoning")
        if reasoning_raw is None:
            reasoning_raw = message.get("reasoning_details")
        reasoning_text = _extract_reasoning_text(reasoning_raw)
        if reasoning_text and reasoning_text.strip():
            content_blocks.append({"type": "thinking", "thinking": reasoning_text})

        text = message.get("content")
        if isinstance(text, list):
            text = "\n".join(p.get("text", "") if isinstance(p, dict) else str(p) for p in text)
        if isinstance(text, str):
            m = re.search(r"<think>(.*?)</think>", text, re.DOTALL | re.IGNORECASE)
            if m and m.group(1).strip() and not text.replace(m.group(0), "").strip():
                text = ""
                if not reasoning_text.strip():
                    reasoning_text = m.group(1).strip()
                    if not any(b.get("type") == "thinking" for b in content_blocks):
                        content_blocks.insert(0, {"type": "thinking", "thinking": reasoning_text})
            elif m and m.group(1).strip():
                inner = m.group(1).strip()
                if not any(b.get("type") == "thinking" for b in content_blocks):
                    content_blocks.insert(0, {"type": "thinking", "thinking": inner})
                text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE).strip()

        tool_calls = message.get("tool_calls") or []
        if not isinstance(tool_calls, list):
            tool_calls = []

        # Only fall back to showing reasoning text when there is no text AND no tool calls;
        # on tool-calling turns, empty `content` is completely normal and copying reasoning
        # into visible `text` leaks internal chain-of-thought.
        if (not text or not text.strip()) and not tool_calls:
            for b in content_blocks:
                if b.get("type") == "thinking" and b.get("thinking", "").strip():
                    text = b["thinking"]
                    break
        if isinstance(text, str) and text.strip():
            content_blocks.append({"type": "text", "text": text})

        if tool_calls:
            content_blocks.extend(_openai_tool_calls_to_anthropic(tool_calls))

        if not content_blocks:
            content_blocks.append({"type": "text", "text": ""})

        finish_reason = self._map_finish_reason(raw_finish, bool(tool_calls))
        if not finish_reason:
            finish_reason = "end_turn" if not tool_calls else "tool_use"
        if finish_reason == "max_tokens":
            log_warn(f"[⚠️] Upstream truncated (finish_reason=length → max_tokens) model={self.target_model}")

        provider_usage = provider_response.get("usage", {}) or {}
        prompt_details = provider_usage.get("prompt_tokens_details") or {}
        completion_details = provider_usage.get("completion_tokens_details") or {}
        usage = AnthropicUsage(
            input_tokens=provider_usage.get("prompt_tokens", 0) or 0,
            output_tokens=provider_usage.get("completion_tokens", 0) or 0,
            cache_read_input_tokens=(
                prompt_details.get("cached_tokens", 0) if isinstance(prompt_details, dict) else 0
            ) or 0,
            reasoning_tokens=(
                completion_details.get("reasoning_tokens", 0)
                if isinstance(completion_details, dict)
                else 0
            ) or 0,
        )

        return AnthropicResponse(
            id=f"msg_{provider_response.get('id', uuid.uuid4().hex)}",
            model=self.target_model,
            content=content_blocks,
            stop_reason=finish_reason,
            usage=usage,
        )

    async def generate(self, request_body: Dict[str, Any]) -> AnthropicResponse:
        async with httpx.AsyncClient(timeout=httpx.Timeout(300.0)) as client:
            resp = await client.post(
                f"{self.base_url}/chat/completions",
                headers=self._get_headers(),
                json=request_body,
            )
            if resp.status_code in (400, 422):
                err_text = resp.text[:5000] if hasattr(resp, "text") else ""
                if self._strip_rejected_optional_fields(request_body, err_text):
                    resp = await client.post(
                        f"{self.base_url}/chat/completions",
                        headers=self._get_headers(),
                        json=request_body,
                    )
            resp.raise_for_status()
            payload = resp.json()
            if isinstance(payload, dict) and payload.get("error"):
                error = payload["error"]
                message = error.get("message") if isinstance(error, dict) else str(error)
                raise RuntimeError(f"Upstream error: {message}")
            return await self.translate_response(payload)

    def _message_start_event(self, msg_id: str, estimated_input_tokens: int) -> SSEEvent:
        return SSEEvent(event="message_start", data={
            "type": "message_start",
            "message": {
                "id": msg_id, "type": "message", "role": "assistant",
                "content": [], "model": self.target_model,
                "stop_reason": None, "stop_sequence": None,
                "usage": {"input_tokens": estimated_input_tokens, "output_tokens": 0},
            },
        })

    async def stream(self, request_body: Dict[str, Any]) -> AsyncIterator[SSEEvent]:
        request_body["stream"] = True
        request_body.setdefault("stream_options", {"include_usage": True})
        msg_id = f"msg_{uuid.uuid4().hex}"
        estimated_input_tokens = estimate_openai_tokens(request_body)

        next_block_index = 0
        text_block_index: Optional[int] = None
        thinking_block_index: Optional[int] = None
        # Maps upstream tool_call slot -> {"block_index": int, "id": str, "name": str, "args_buf": str, "started": bool}
        tool_blocks: Dict[int, Dict[str, Any]] = {}
        active_tool_key_by_raw_idx: Dict[int, int] = {}
        next_tool_slot = 0
        think_splitter = _ThinkTagSplitter()
        upstream_finish: Optional[str] = None
        upstream_usage: Dict[str, Any] = {}
        upstream_error: Optional[str] = None
        seen_data = False
        started = False
        output_chars = 0

        def _ensure_started() -> Optional[SSEEvent]:
            nonlocal started
            if not started:
                started = True
                return self._message_start_event(msg_id, estimated_input_tokens)
            return None

        def _close_thinking() -> Optional[SSEEvent]:
            nonlocal thinking_block_index
            if thinking_block_index is not None:
                idx = thinking_block_index
                thinking_block_index = None
                return SSEEvent(event="content_block_stop", data={
                    "type": "content_block_stop", "index": idx,
                })
            return None

        def _close_text() -> Optional[SSEEvent]:
            nonlocal text_block_index
            if text_block_index is not None:
                idx = text_block_index
                text_block_index = None
                return SSEEvent(event="content_block_stop", data={
                    "type": "content_block_stop", "index": idx,
                })
            return None

        def _emit_thinking(delta_str: str) -> List[SSEEvent]:
            nonlocal thinking_block_index, next_block_index, output_chars
            if not delta_str:
                return []
            # Skip pure-whitespace chunks only before a thinking block has started
            if thinking_block_index is None and not delta_str.strip():
                return []
            out: List[SSEEvent] = []
            ev = _ensure_started()
            if ev:
                out.append(ev)
            if thinking_block_index is None:
                ev = _close_text()
                if ev:
                    out.append(ev)
                thinking_block_index = next_block_index
                next_block_index += 1
                out.append(SSEEvent(event="content_block_start", data={
                    "type": "content_block_start", "index": thinking_block_index,
                    "content_block": {"type": "thinking", "thinking": ""},
                }))
            out.append(SSEEvent(event="content_block_delta", data={
                "type": "content_block_delta", "index": thinking_block_index,
                "delta": {"type": "thinking_delta", "thinking": delta_str},
            }))
            output_chars += len(delta_str)
            return out

        def _emit_text(delta_str: str) -> List[SSEEvent]:
            nonlocal text_block_index, next_block_index, output_chars
            if not delta_str:
                return []
            out: List[SSEEvent] = []
            ev = _ensure_started()
            if ev:
                out.append(ev)
            if text_block_index is None:
                ev = _close_thinking()
                if ev:
                    out.append(ev)
                text_block_index = next_block_index
                next_block_index += 1
                out.append(SSEEvent(event="content_block_start", data={
                    "type": "content_block_start", "index": text_block_index,
                    "content_block": {"type": "text", "text": ""},
                }))
            out.append(SSEEvent(event="content_block_delta", data={
                "type": "content_block_delta", "index": text_block_index,
                "delta": {"type": "text_delta", "text": delta_str},
            }))
            output_chars += len(delta_str)
            return out

        async with httpx.AsyncClient(timeout=httpx.Timeout(300.0)) as client:
            stream_cm = client.stream(
                "POST",
                f"{self.base_url}/chat/completions",
                headers=self._get_headers(),
                json=request_body,
            )
            response = await stream_cm.__aenter__()
            try:
                if response.status_code != 200:
                    raw_err = await response.aread() if hasattr(response, "aread") else b""
                    err = raw_err.decode("utf-8", errors="replace")[:5000] if isinstance(raw_err, (bytes, bytearray)) else str(raw_err)[:5000]
                    if response.status_code in (400, 422) and self._strip_rejected_optional_fields(request_body, err):
                        await stream_cm.__aexit__(None, None, None)
                        stream_cm = client.stream(
                            "POST",
                            f"{self.base_url}/chat/completions",
                            headers=self._get_headers(),
                            json=request_body,
                        )
                        response = await stream_cm.__aenter__()
                        if response.status_code != 200 and hasattr(response, "aread"):
                            await response.aread()
                    if response.status_code != 200:
                        response.raise_for_status()

                # `message_start` is yielded only once real content (or a clean end) is
                # seen, so an immediate error chunk can be recovered before any event.
                async for line in response.aiter_lines():
                    if not line or not line.startswith("data:"):
                        continue
                    data_str = line[5:].lstrip()
                    if not data_str:
                        continue
                    if data_str == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(chunk, dict):
                        continue

                    if chunk.get("error"):
                        error = chunk["error"]
                        if isinstance(error, dict):
                            upstream_error = str(error.get("message") or error)
                        else:
                            upstream_error = str(error)
                        log_warn(f"[⚠️] Upstream sent an error inside the SSE stream: {upstream_error[:300]}")
                        break

                    choices = chunk.get("choices") or []
                    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                        seen_data = True
                        fr = choices[0].get("finish_reason")
                        if fr:
                            upstream_finish = fr
                    else:
                        if chunk.get("usage"):
                            seen_data = True
                            upstream_usage = chunk.get("usage") or {}
                        continue

                    delta = choices[0].get("delta") or {}
                    if not isinstance(delta, dict) or not delta:
                        if chunk.get("usage"):
                            upstream_usage = chunk.get("usage") or {}
                        continue

                    reasoning_raw = delta.get("reasoning_content")
                    if reasoning_raw is None:
                        reasoning_raw = delta.get("reasoning")
                    if reasoning_raw is None:
                        reasoning_raw = delta.get("reasoning_details")
                    reasoning_delta = _extract_reasoning_text(reasoning_raw)
                    if reasoning_delta:
                        for ev in _emit_thinking(reasoning_delta):
                            yield ev

                    text_delta = delta.get("content")
                    if isinstance(text_delta, list):
                        text_delta = "".join(
                            p.get("text", "") if isinstance(p, dict) else str(p) for p in text_delta
                        )
                    if isinstance(text_delta, str) and text_delta:
                        think_part, visible_part = think_splitter.feed(text_delta)
                        if think_part:
                            for ev in _emit_thinking(think_part):
                                yield ev
                        if visible_part:
                            for ev in _emit_text(visible_part):
                                yield ev

                    raw_tool_calls = delta.get("tool_calls") or []
                    if not isinstance(raw_tool_calls, list):
                        raw_tool_calls = []
                    for tc_chunk in raw_tool_calls:
                        if not isinstance(tc_chunk, dict):
                            continue
                        raw_idx = tc_chunk.get("index")
                        raw_idx_int = int(raw_idx) if isinstance(raw_idx, int) else 0
                        fn_info = tc_chunk.get("function") or {}
                        if not isinstance(fn_info, dict):
                            fn_info = {}
                        incoming_id = tc_chunk.get("id")
                        incoming_name = fn_info.get("name") or ""

                        # Some gateways reuse index=0 for every parallel call while changing `id`.
                        slot_key = active_tool_key_by_raw_idx.get(raw_idx_int)
                        if slot_key is not None and incoming_id:
                            existing = tool_blocks[slot_key]
                            existing_bare = existing["id"][6:] if existing["id"].startswith("toolu_") else existing["id"]
                            incoming_bare = str(incoming_id)[6:] if str(incoming_id).startswith("toolu_") else str(incoming_id)
                            if incoming_bare and existing_bare and incoming_bare != existing_bare:
                                slot_key = None

                        if slot_key is None:
                            ev = _ensure_started()
                            if ev:
                                yield ev
                            ev = _close_text()
                            if ev:
                                yield ev
                            ev = _close_thinking()
                            if ev:
                                yield ev

                            raw_id = str(incoming_id) if incoming_id else f"call_{uuid.uuid4().hex}"
                            tool_id = raw_id if raw_id.startswith("toolu_") else f"toolu_{raw_id}"
                            slot_key = next_tool_slot
                            next_tool_slot += 1
                            active_tool_key_by_raw_idx[raw_idx_int] = slot_key
                            tb_index = next_block_index
                            next_block_index += 1
                            tool_blocks[slot_key] = {
                                "block_index": tb_index,
                                "id": tool_id,
                                "name": str(incoming_name),
                                "args_buf": "",
                                "started": False,
                            }
                            if incoming_name:
                                tool_blocks[slot_key]["started"] = True
                                yield SSEEvent(event="content_block_start", data={
                                    "type": "content_block_start",
                                    "index": tb_index,
                                    "content_block": {
                                        "type": "tool_use",
                                        "id": tool_id,
                                        "name": str(incoming_name),
                                        "input": {},
                                    },
                                })
                        else:
                            tb = tool_blocks[slot_key]
                            if incoming_name and not tb["started"]:
                                tb["name"] += str(incoming_name)

                        tb = tool_blocks[slot_key]
                        args_delta = fn_info.get("arguments")
                        if not isinstance(args_delta, str):
                            args_delta = ""
                        if not tb["started"] and (tb["name"] or args_delta):
                            tb["started"] = True
                            yield SSEEvent(event="content_block_start", data={
                                "type": "content_block_start",
                                "index": tb["block_index"],
                                "content_block": {
                                    "type": "tool_use",
                                    "id": tb["id"],
                                    "name": tb["name"],
                                    "input": {},
                                },
                            })
                        if args_delta:
                            tb["args_buf"] += args_delta
                            yield SSEEvent(event="content_block_delta", data={
                                "type": "content_block_delta",
                                "index": tb["block_index"],
                                "delta": {"type": "input_json_delta", "partial_json": args_delta},
                            })
                            output_chars += len(args_delta)

                    if chunk.get("usage"):
                        upstream_usage = chunk.get("usage") or {}
            finally:
                await stream_cm.__aexit__(None, None, None)

        # Flush any buffered partial tag from the think splitter
        flushed_think, flushed_text = think_splitter.flush()
        if flushed_think:
            for ev in _emit_thinking(flushed_think):
                yield ev
        if flushed_text:
            for ev in _emit_text(flushed_text):
                yield ev

        if upstream_error:
            raise RuntimeError(f"Upstream error: {upstream_error}")
        if not seen_data and upstream_finish is None:
            raise RuntimeError("Upstream closed the stream without sending any data (no choices, no finish_reason)")

        if not seen_data or upstream_finish is None:
            log_warn(f"[⚠️] Upstream stream ended without finish_reason (seen_data={seen_data}) model={self.target_model} — will surface as incomplete")

        ev = _ensure_started()
        if ev:
            yield ev

        ev = _close_text()
        if ev:
            yield ev
        ev = _close_thinking()
        if ev:
            yield ev
        for tb in tool_blocks.values():
            if not tb["started"]:
                tb["started"] = True
                yield SSEEvent(event="content_block_start", data={
                    "type": "content_block_start",
                    "index": tb["block_index"],
                    "content_block": {
                        "type": "tool_use",
                        "id": tb["id"],
                        "name": tb["name"],
                        "input": {},
                    },
                })
            yield SSEEvent(event="content_block_stop", data={
                "type": "content_block_stop", "index": tb["block_index"],
            })

        if not seen_data or upstream_finish is None:
            upstream_finish = "length"
            log_warn("[⚠️] No finish_reason from upstream — treating as truncated (incomplete) for retry")
        mapped = self._map_finish_reason(upstream_finish, bool(tool_blocks))
        if not mapped:
            mapped = "tool_use" if tool_blocks else "end_turn"
        if mapped == "max_tokens":
            log_warn(f"[⚠️] Upstream truncated mid-stream (finish_reason={upstream_finish} → max_tokens) model={self.target_model}")
        out_tokens = int(upstream_usage.get("completion_tokens", 0) or 0) if isinstance(upstream_usage, dict) else 0
        if not out_tokens and output_chars:
            out_tokens = max(1, output_chars // 4)
        in_tokens = int(upstream_usage.get("prompt_tokens", 0) or 0) if isinstance(upstream_usage, dict) else 0
        if not in_tokens:
            in_tokens = estimated_input_tokens
        usage_delta: Dict[str, Any] = {
            "output_tokens": out_tokens,
            "input_tokens": in_tokens,
        }
        prompt_details = upstream_usage.get("prompt_tokens_details") if isinstance(upstream_usage, dict) else None
        if isinstance(prompt_details, dict) and prompt_details.get("cached_tokens"):
            usage_delta["cache_read_input_tokens"] = int(prompt_details["cached_tokens"])
        completion_details = upstream_usage.get("completion_tokens_details") if isinstance(upstream_usage, dict) else None
        if isinstance(completion_details, dict) and completion_details.get("reasoning_tokens"):
            usage_delta["reasoning_tokens"] = int(completion_details["reasoning_tokens"])
        yield SSEEvent(event="message_delta", data={
            "type": "message_delta",
            "delta": {"stop_reason": mapped, "stop_sequence": None},
            "usage": usage_delta,
        })
        yield SSEEvent(event="message_stop", data={"type": "message_stop"})
