import json
from abc import ABC, abstractmethod
from typing import AsyncIterator, Dict, Any, List, Optional
from models.anthropic import AnthropicRequest, AnthropicResponse
from models.events import SSEEvent

DEFAULT_ANTHROPIC_MAX_TOKENS = 32768

_INTERNAL_REQUEST_FIELDS = (
    "reasoning_effort",
    "response_format",
    "parallel_tool_calls",
    "tool_meta",
    "extra_body",
    "_anthropic_beta",
)

# Beta body fields emitted by Claude Code 2.1.3xx that non-Claude Anthropic shims
# (DeepSeek /anthropic, OpenRouter non-Claude, etc.) reject with HTTP 400.
_CLAUDE_BETA_BODY_FIELDS = (
    "output_config",
    "context_management",
)

_EFFORT_TO_BUDGET = {
    "low": 2000,
    "medium": 6000,
    "high": 12000,
    "xhigh": 24000,
    "max": 32000,
}


def is_claude_model(model: str) -> bool:
    lower = str(model or "").lower()
    return "claude" in lower


def is_anthropic_server_tool(tool: Any) -> bool:
    """True for Anthropic-hosted server tools (web_search_20250305, tool_search_tool_*, etc.)
    which declare a versioned `type` and omit `input_schema`.
    """
    if not isinstance(tool, dict):
        return False
    ttype = tool.get("type")
    if not ttype or ttype == "custom":
        return False
    return "input_schema" not in tool


def anthropic_wire_body(
    anthropic_request: AnthropicRequest,
    *,
    strip_beta_fields: bool = False,
    strip_server_tools: bool = False,
) -> Dict[str, Any]:
    """Serialize the internal request for a native Anthropic `/v1/messages` upstream.

    Drops proxy-only extras (AnthropicRequest allows extra fields), honors
    `_retry_max_tokens`, and guarantees `max_tokens`: Codex omits
    `max_output_tokens`, while the Messages API requires it.
    """
    body = anthropic_request.model_dump(exclude_none=True)
    for field in _INTERNAL_REQUEST_FIELDS:
        body.pop(field, None)

    retry_max = getattr(anthropic_request, "_retry_max_tokens", None)
    if isinstance(retry_max, int) and retry_max > 0:
        body["max_tokens"] = retry_max
    if not body.get("max_tokens"):
        body["max_tokens"] = DEFAULT_ANTHROPIC_MAX_TOKENS

    # Clean up thinking.display (beta hint rejected by many gateways)
    thinking = body.get("thinking")
    if isinstance(thinking, dict):
        thinking = dict(thinking)
        thinking.pop("display", None)
        if strip_beta_fields and thinking.get("type") == "adaptive":
            effort = ""
            out_cfg = body.get("output_config")
            if isinstance(out_cfg, dict):
                effort = str(out_cfg.get("effort") or "").lower()
            budget = _EFFORT_TO_BUDGET.get(effort, 8000)
            max_tok = int(body.get("max_tokens") or DEFAULT_ANTHROPIC_MAX_TOKENS)
            if max_tok > 2048:
                thinking = {"type": "enabled", "budget_tokens": min(budget, max_tok - 1024)}
            else:
                thinking = None
        if thinking is None:
            body.pop("thinking", None)
        else:
            body["thinking"] = thinking

    if strip_beta_fields:
        for field in _CLAUDE_BETA_BODY_FIELDS:
            body.pop(field, None)

    # Filter/sanitize tools for shims that reject server tools or defer_loading
    tools = body.get("tools")
    if isinstance(tools, list):
        cleaned_tools: List[Dict[str, Any]] = []
        for t in tools:
            if not isinstance(t, dict):
                continue
            if strip_server_tools and is_anthropic_server_tool(t):
                continue
            if strip_beta_fields and "defer_loading" in t:
                t = {k: v for k, v in t.items() if k != "defer_loading"}
            cleaned_tools.append(t)
        if cleaned_tools:
            body["tools"] = cleaned_tools
        else:
            body.pop("tools", None)
            body.pop("tool_choice", None)

    # Strip unsigned thinking blocks (e.g. replayed from Codex Responses ingress)
    # and empty assistant text blocks that strict Anthropic APIs reject.
    messages = body.get("messages")
    if isinstance(messages, list):
        cleaned_msgs = []
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            content = msg.get("content")
            if isinstance(content, list):
                new_blocks = []
                for b in content:
                    if not isinstance(b, dict):
                        continue
                    btype = b.get("type")
                    if btype == "thinking" and not b.get("signature"):
                        continue
                    if btype == "text" and msg.get("role") == "assistant" and b.get("text") == "":
                        continue
                    new_blocks.append(b)
                if not new_blocks:
                    new_blocks = [{"type": "text", "text": " "}]
                msg = {**msg, "content": new_blocks}
            cleaned_msgs.append(msg)
        body["messages"] = cleaned_msgs

    return body


def parse_anthropic_response(provider_response: Any) -> AnthropicResponse:
    """Validate an Anthropic JSON response, raising on HTTP-200 error envelopes."""
    if isinstance(provider_response, dict) and (
        provider_response.get("type") == "error" or provider_response.get("error")
    ):
        err = provider_response.get("error")
        if isinstance(err, dict):
            msg = err.get("message") or json.dumps(err)
        else:
            msg = str(err or provider_response)
        raise RuntimeError(f"Upstream error: {msg}")
    return AnthropicResponse(**provider_response)


async def iter_anthropic_sse_lines(response) -> AsyncIterator[SSEEvent]:
    """Parse an Anthropic SSE stream, tolerating `data:{...}` without space,
    raising on in-stream error events and on completely empty streams.
    """
    yielded = False
    async for line in response.aiter_lines():
        if not line or not line.startswith("data:"):
            continue
        data_str = line[5:].lstrip()
        if not data_str or data_str == "[DONE]":
            if data_str == "[DONE]":
                break
            continue
        try:
            chunk = json.loads(data_str)
        except json.JSONDecodeError:
            continue
        if not isinstance(chunk, dict):
            continue
        if chunk.get("type") == "error" or (chunk.get("error") and chunk.get("type") not in ("content_block_delta", "message_delta")):
            err = chunk.get("error")
            if isinstance(err, dict):
                msg = err.get("message") or json.dumps(err)
            else:
                msg = str(err or chunk)
            raise RuntimeError(f"Upstream error: {msg}")
        event_type = chunk.get("type", "ping")
        yielded = True
        yield SSEEvent(event=event_type, data=chunk)
    if not yielded:
        raise RuntimeError("Upstream closed the stream without sending any data")


class BaseProvider(ABC):
    supports_anthropic: bool = False
    supports_openai: bool = False

    def __init__(self, target_model: str):
        self.target_model = target_model

    @abstractmethod
    async def translate_request(self, anthropic_request: AnthropicRequest) -> Dict[str, Any]:
        """Convert Anthropic Messages body to provider-native body."""
        pass

    @abstractmethod
    async def translate_response(self, provider_response: Dict[str, Any]) -> AnthropicResponse:
        """Convert provider-native response to Anthropic Messages response."""
        pass

    @abstractmethod
    async def stream(self, request_body: Dict[str, Any]) -> AsyncIterator[SSEEvent]:
        """Send request and yield Anthropic-compatible SSE events."""
        yield SSEEvent(event="ping", data={}) # yield for type hint

    @abstractmethod
    async def generate(self, request_body: Dict[str, Any]) -> AnthropicResponse:
        """Send request and return AnthropicResponse (non-streaming)."""
        pass
