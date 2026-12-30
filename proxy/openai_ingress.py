"""
OpenAI Chat Completions ingress — lets OpenAI-native CLI agents (Codex, etc.)
talk to the same provider pipeline that Claude Code uses.

Flow:
  OpenAI /v1/chat/completions request
    → AnthropicRequest (internal format)
    → ProviderRouter → provider adapter
    → AnthropicResponse / Anthropic SSE events
    → OpenAI Chat Completions response / SSE chunks
"""

import json
import time
import uuid
from typing import Any, AsyncIterator, Callable, Dict, List, Optional

from models.anthropic import AnthropicRequest, AnthropicResponse, Message
from models.events import SSEEvent
from models.openai_compat import OpenAIRequest
from proxy.image_utils import image_url_to_anthropic_block


# ---------------------------------------------------------------------------
# Request translation: OpenAI Chat Completions → Anthropic Messages
# ---------------------------------------------------------------------------

def _content_to_blocks(content: Any) -> List[Dict[str, Any]]:
    """Convert OpenAI content (string or parts) to Anthropic blocks.

    `image_url` parts become image blocks so images pasted into OpenAI-native
    clients survive translation into the provider pipeline.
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
        if part_type in ("text", "input_text"):
            text = part.get("text", "")
            if text:
                blocks.append({"type": "text", "text": text})
        elif part_type in ("image_url", "input_image"):
            image_block = image_url_to_anthropic_block(
                part.get("image_url") or part.get("url")
            )
            if image_block:
                blocks.append(image_block)
    return blocks


def _content_to_text(content: Any) -> str:
    """Flatten OpenAI message content (string or content-part array) to text."""
    return "\n".join(
        block.get("text", "")
        for block in _content_to_blocks(content)
        if block.get("type") == "text"
    )


def _safe_json_loads(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


def _strip_toolu(tool_id: str) -> str:
    """Remove the toolu_ prefix added on egress so OpenAI clients see their own ids."""
    return tool_id[6:] if tool_id.startswith("toolu_") else tool_id


def _openai_tools_to_anthropic(tools: Optional[List[Dict[str, Any]]]) -> Optional[List[Dict[str, Any]]]:
    result = []
    for tool in tools or []:
        if not isinstance(tool, dict) or tool.get("type") != "function":
            continue
        fn = tool.get("function", {})
        if not fn.get("name"):
            continue
        result.append({
            "name": fn.get("name", ""),
            "description": fn.get("description", ""),
            "input_schema": fn.get("parameters") or {"type": "object", "properties": {}}
        })
    return result if result else None


def _openai_tool_choice_to_anthropic(tool_choice: Any) -> Optional[Dict[str, Any]]:
    if isinstance(tool_choice, str):
        if tool_choice == "required":
            return {"type": "any"}
        if tool_choice == "auto":
            return {"type": "auto"}
        if tool_choice == "none":
            return {"type": "none"}
        return None
    if isinstance(tool_choice, dict) and tool_choice.get("type") == "function":
        return {"type": "tool", "name": tool_choice.get("function", {}).get("name", "")}
    return None


def _map_anthropic_stop_to_openai(stop_reason: Optional[str], has_tool: bool = False) -> str:
    if stop_reason in ("max_tokens", "length"):
        return "length"
    if stop_reason == "tool_use" or has_tool:
        return "tool_calls"
    if stop_reason == "content_filter":
        return "content_filter"
    return "stop"


def openai_chat_to_anthropic(req: OpenAIRequest) -> AnthropicRequest:
    system_parts: List[str] = []
    messages: List[Message] = []

    for msg in req.messages:
        role = msg.role
        text = _content_to_text(msg.content)

        if role in ("system", "developer"):
            if text:
                system_parts.append(text)

        elif role == "assistant":
            blocks: List[Dict[str, Any]] = []
            if text:
                blocks.append({"type": "text", "text": text})
            for tc in getattr(msg, "tool_calls", None) or []:
                fn = tc.get("function", {})
                blocks.append({
                    "type": "tool_use",
                    "id": tc.get("id") or f"toolu_{uuid.uuid4().hex}",
                    "name": fn.get("name", ""),
                    "input": _safe_json_loads(fn.get("arguments")),
                })
            messages.append(Message(role="assistant", content=blocks or [{"type": "text", "text": ""}]))

        elif role == "tool":
            tool_blocks = _content_to_blocks(msg.content)
            tr_content: Any = tool_blocks if any(b.get("type") == "image" for b in tool_blocks) else text
            tr_block = {
                "type": "tool_result",
                "tool_use_id": getattr(msg, "tool_call_id", "") or "",
                "content": tr_content,
            }
            # Collapse consecutive `role: "tool"` turns into a single Anthropic user message
            if messages and messages[-1].role == "user" and isinstance(messages[-1].content, list) and all(
                isinstance(b, dict) and b.get("type") == "tool_result" for b in messages[-1].content
            ):
                messages[-1].content.append(tr_block)
            else:
                messages.append(Message(role="user", content=[tr_block]))

        else:  # user
            blocks = _content_to_blocks(msg.content)
            if any(block.get("type") == "image" for block in blocks):
                messages.append(Message(role="user", content=blocks))
            elif text:
                messages.append(Message(role="user", content=text))

    max_tokens = req.max_tokens or getattr(req, "max_completion_tokens", None)

    stop = req.stop
    if isinstance(stop, str):
        stop = [stop]

    anthropic_req = AnthropicRequest(
        model=req.model,
        messages=messages,
        system="\n".join(system_parts) if system_parts else None,
        max_tokens=max_tokens,
        stream=bool(req.stream),
        temperature=req.temperature,
        top_p=req.top_p,
        stop_sequences=stop,
        tools=_openai_tools_to_anthropic(req.tools),
        tool_choice=_openai_tool_choice_to_anthropic(req.tool_choice),
    )

    # Preserve reasoning-effort hints from Codex so providers receive them verbatim.
    effort = getattr(req, "reasoning_effort", None)
    if effort:
        anthropic_req.reasoning_effort = effort

    return anthropic_req


# ---------------------------------------------------------------------------
# Response translation: Anthropic Messages → OpenAI Chat Completions
# ---------------------------------------------------------------------------

def _message_content_to_openai(resp: AnthropicResponse) -> Dict[str, Any]:
    text_parts: List[str] = []
    tool_calls: List[Dict[str, Any]] = []

    for block in resp.content:
        block_type = block.get("type")
        if block_type == "text" and block.get("text"):
            text_parts.append(block["text"])
        elif block_type == "tool_use":
            tool_calls.append({
                "id": _strip_toolu(block.get("id", "")),
                "type": "function",
                "function": {
                    "name": block.get("name", ""),
                    "arguments": json.dumps(block.get("input", {})),
                },
            })

    message: Dict[str, Any] = {
        "role": "assistant",
        "content": "\n".join(text_parts) if text_parts else None,
        "refusal": None,
    }
    if tool_calls:
        message["tool_calls"] = tool_calls
    return message


def anthropic_response_to_openai_chat(resp: AnthropicResponse, requested_model: str) -> Dict[str, Any]:
    has_tool = any(b.get("type") == "tool_use" for b in resp.content)
    finish_reason = _map_anthropic_stop_to_openai(resp.stop_reason, has_tool=has_tool)
    prompt_tokens = resp.usage.input_tokens
    cached_tokens = resp.usage.cache_read_input_tokens
    if cached_tokens > prompt_tokens:
        prompt_tokens += cached_tokens

    return {
        "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": requested_model,
        "choices": [{
            "index": 0,
            "message": _message_content_to_openai(resp),
            "finish_reason": finish_reason,
        }],
        "usage": _openai_usage(
            prompt_tokens=prompt_tokens,
            completion_tokens=resp.usage.output_tokens,
            cached_tokens=cached_tokens,
            reasoning_tokens=resp.usage.reasoning_tokens,
        ),
    }


# ---------------------------------------------------------------------------
# Streaming translation: Anthropic SSE events → OpenAI chunk lines
# ---------------------------------------------------------------------------

def _sse_data(payload: Dict[str, Any]) -> str:
    return f"data: {json.dumps(payload)}\n\n"


def _openai_usage(
    *,
    prompt_tokens: int,
    completion_tokens: int,
    cached_tokens: int = 0,
    reasoning_tokens: int = 0,
) -> Dict[str, Any]:
    usage: Dict[str, Any] = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
    }
    if cached_tokens:
        usage["prompt_tokens_details"] = {"cached_tokens": cached_tokens}
    if reasoning_tokens:
        usage["completion_tokens_details"] = {"reasoning_tokens": reasoning_tokens}
    return usage


def openai_error_line(
    message: str,
    *,
    code: Optional[str] = None,
    error_type: Optional[str] = None,
    param: Optional[str] = None,
) -> str:
    error: Dict[str, Any] = {
        "message": message,
        "type": error_type or "api_error",
        "code": code,
    }
    if param is not None:
        error["param"] = param
    return _sse_data({"error": error})


def _chunk(chat_id: str, model: str, delta: Dict[str, Any],
           finish_reason: Optional[str] = None, usage: Optional[Dict[str, Any]] = None) -> str:
    payload: Dict[str, Any] = {
        "id": chat_id,
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    if usage is not None:
        payload["usage"] = usage
    return _sse_data(payload)


async def anthropic_events_to_openai_stream(
    events: AsyncIterator[SSEEvent],
    requested_model: str,
    on_complete: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> AsyncIterator[str]:
    """Consume Anthropic SSEEvents from a provider and emit OpenAI SSE chunk lines."""
    chat_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    prompt_tokens = 0
    completion_tokens = 0
    cached_tokens = 0
    reasoning_tokens = 0
    finish_reason: Optional[str] = None
    stop_reason: Optional[str] = None
    tool_index = -1
    block_to_tool_idx: Dict[int, int] = {}
    saw_stop = False
    has_text = False

    yield _chunk(chat_id, requested_model, {"role": "assistant", "content": ""})

    async for event in events:
        data = event.data
        event_type = data.get("type")

        if event_type == "message_start":
            usage = data.get("message", {}).get("usage", {}) or {}
            if isinstance(usage, dict):
                prompt_tokens = usage.get("input_tokens", 0) or prompt_tokens
                if usage.get("cache_read_input_tokens"):
                    cached_tokens = usage.get("cache_read_input_tokens", 0) or 0
                if usage.get("reasoning_tokens"):
                    reasoning_tokens = usage.get("reasoning_tokens", 0) or 0

        elif event_type == "content_block_start":
            anth_idx = int(data.get("index", 0) or 0)
            block = data.get("content_block", {}) or {}
            if block.get("type") == "tool_use":
                tool_index += 1
                block_to_tool_idx[anth_idx] = tool_index
                yield _chunk(chat_id, requested_model, {
                    "tool_calls": [{
                        "index": tool_index,
                        "id": _strip_toolu(block.get("id", "")),
                        "type": "function",
                        "function": {"name": block.get("name", ""), "arguments": ""},
                    }]
                })

        elif event_type == "content_block_delta":
            anth_idx = int(data.get("index", 0) or 0)
            delta = data.get("delta", {}) or {}
            if delta.get("type") == "text_delta":
                text_piece = delta.get("text", "")
                if str(text_piece or "").strip():
                    has_text = True
                yield _chunk(chat_id, requested_model, {"content": text_piece})
            elif delta.get("type") == "input_json_delta":
                mapped_idx = block_to_tool_idx.get(anth_idx, max(tool_index, 0))
                yield _chunk(chat_id, requested_model, {
                    "tool_calls": [{
                        "index": mapped_idx,
                        "function": {"arguments": delta.get("partial_json", "")},
                    }]
                })

        elif event_type == "message_delta":
            stop_reason = data.get("delta", {}).get("stop_reason")
            if stop_reason:
                finish_reason = _map_anthropic_stop_to_openai(stop_reason, has_tool=tool_index >= 0)
            usage = data.get("usage", {}) or {}
            completion_tokens = usage.get("output_tokens", completion_tokens)
            if usage.get("input_tokens"):
                prompt_tokens = usage.get("input_tokens", prompt_tokens)
            if usage.get("cache_read_input_tokens"):
                cached_tokens = usage.get("cache_read_input_tokens", 0)
            if usage.get("reasoning_tokens"):
                reasoning_tokens = usage.get("reasoning_tokens", 0)

        elif event_type == "error":
            error_obj = data.get("error", {}) if isinstance(data.get("error"), dict) else {}
            yield openai_error_line(
                error_obj.get("message", "Unknown provider error"),
                code=error_obj.get("code"),
                error_type=error_obj.get("type"),
                param=error_obj.get("param"),
            )
            yield "data: [DONE]\n\n"
            return

        elif event_type == "message_stop":
            saw_stop = True
            break

    if finish_reason is None:
        finish_reason = "tool_calls" if tool_index >= 0 else "stop"
    if cached_tokens > prompt_tokens:
        prompt_tokens += cached_tokens

    if on_complete is not None:
        try:
            on_complete({
                "finish_reason": finish_reason,
                "stop_reason": stop_reason,
                "has_tool": tool_index >= 0,
                "saw_stop": saw_stop,
                "has_text": has_text,
            })
        except Exception:
            pass
    yield _chunk(chat_id, requested_model, {}, finish_reason=finish_reason,
                 usage=_openai_usage(
                     prompt_tokens=prompt_tokens,
                     completion_tokens=completion_tokens,
                     cached_tokens=cached_tokens,
                     reasoning_tokens=reasoning_tokens,
                 ))
    yield "data: [DONE]\n\n"
