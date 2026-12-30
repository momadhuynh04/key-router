import json
import re
import time
import httpx
from typing import AsyncIterator, Dict, Any
from provider.base import (
    BaseProvider,
    anthropic_wire_body,
    is_claude_model,
    iter_anthropic_sse_lines,
    parse_anthropic_response,
)
from provider.openai_base import OpenAIBaseProvider
from config.secrets import get_builtin_key, get_builtin_base_url
from models.anthropic import AnthropicRequest, AnthropicResponse
from models.events import SSEEvent


# Some OpenRouter models (Meta Muse Ember, MiniMax M2.5, Claude via OpenRouter, …)
# report `reasoning.mandatory = true` and reject `thinking: {type: "disabled"}`
# with HTTP 400 "Reasoning is mandatory for this endpoint and cannot be disabled."
# Claude Code sends that field on its small non-agentic calls (max_tokens=64), so the
# proxy must re-enable reasoning and leave enough room for the visible answer.
_REASONING_CACHE_TTL = 3600.0
_DEFAULT_REASONING_BUDGET = 1024
_ANSWER_ROOM = 1024
# Codex omits max_output_tokens entirely; a mandatory-reasoning model then reasons
# at its default effort and can truncate the answer/tool arguments. Give it a normal
# agentic output cap instead of leaving the upstream default in place.
_MISSING_MAX_TOKENS_FLOOR = 8192
_reasoning_cache: Dict[str, tuple[float, bool]] = {}


async def _reasoning_is_mandatory(model: str, base_url: str, headers: Dict[str, str]) -> bool:
    """Whether OpenRouter refuses to disable reasoning for this model.

    Metadata comes from OpenRouter's per-model endpoint (`/v1/model/<id>`), which carries
    a `reasoning` object with a `mandatory` flag. Results are cached per model so the
    lookup runs at most once per TTL; any failure is treated as "not mandatory" so a
    metadata outage never breaks a request (the old behaviour was a loud 400, not worse).
    """
    now = time.monotonic()
    cached = _reasoning_cache.get(model)
    if cached and now - cached[0] < _REASONING_CACHE_TTL:
        return cached[1]
    mandatory = False
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            resp = await client.get(f"{base_url}/v1/model/{model}", headers=headers)
            if resp.status_code == 200:
                reasoning = (resp.json().get("data") or {}).get("reasoning") or {}
                mandatory = bool(reasoning.get("mandatory"))
    except Exception:
        mandatory = False
    _reasoning_cache[model] = (now, mandatory)
    return mandatory


class OpenRouterProvider(OpenAIBaseProvider):
    supports_openai: bool = True

    def __init__(self, target_model: str):
        super().__init__(
            target_model=target_model,
            base_url=f"{get_builtin_base_url('openrouter').rstrip('/')}/v1",
            api_key=get_builtin_key("openrouter"),
        )

    def _get_headers(self) -> Dict[str, str]:
        headers = super()._get_headers()
        headers.update({
            "HTTP-Referer": "https://github.com/momadhuynh04/key-router",
            "X-Title": "key-router Proxy"
        })
        return headers

    async def translate_request(self, anthropic_request: AnthropicRequest) -> Dict[str, Any]:
        body = await super().translate_request(anthropic_request)
        # Same mandatory-reasoning quirk as the Anthropic-native path, but on Chat
        # Completions a tiny `max_tokens` silently yields an empty answer
        # (`finish_reason: "length"`) instead of a 400. Codex also omits
        # `max_output_tokens`, which leaves the model's default reasoning effort to
        # consume the whole budget and truncate tool-call arguments mid-object.
        max_tokens = body.get("max_tokens")
        if isinstance(max_tokens, int) and max_tokens >= _DEFAULT_REASONING_BUDGET + _ANSWER_ROOM:
            return body
        meta_base = get_builtin_base_url("openrouter").rstrip("/")
        if not await _reasoning_is_mandatory(self.target_model, meta_base, self._get_headers()):
            return body
        budget = _DEFAULT_REASONING_BUDGET
        req_thinking = anthropic_request.thinking
        if req_thinking is not None and req_thinking.type == "enabled" and req_thinking.budget_tokens:
            budget = max(_DEFAULT_REASONING_BUDGET, req_thinking.budget_tokens)
        # OpenRouter accepts `reasoning.effort` OR `reasoning.max_tokens`, not both.
        body.pop("reasoning_effort", None)
        body.setdefault("reasoning", {"max_tokens": budget})
        needed = _MISSING_MAX_TOKENS_FLOOR if max_tokens is None else budget + _ANSWER_ROOM
        if not isinstance(body.get("max_tokens"), int) or body["max_tokens"] < needed:
            body["max_tokens"] = needed
        return body


class OpenRouterAnthropicProvider(BaseProvider):
    supports_anthropic: bool = True

    def __init__(self, target_model: str):
        super().__init__(target_model)
        self.base_url = get_builtin_base_url("openrouter").rstrip("/")
        self.api_key = get_builtin_key("openrouter")
        self._anthropic_beta: str = ""

    def _get_headers(self) -> Dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://github.com/momadhuynh04/key-router",
            "X-Title": "key-router Proxy",
            "anthropic-version": "2023-06-01",
        }
        if self._anthropic_beta and is_claude_model(self.target_model):
            headers["anthropic-beta"] = self._anthropic_beta
        return headers

    def _sanitize_tools(self, body: Dict[str, Any]):
        tools = body.get("tools")
        if not isinstance(tools, list):
            return
        def clean_schema(node):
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
                    # Cohere strict validator rejects many valid ECMA patterns; drop pattern for cohere targets
                    if "cohere" in self.target_model.lower() or "north" in self.target_model.lower():
                        node.pop("pattern", None)
                for v in list(node.values()):
                    clean_schema(v)
            elif isinstance(node, list):
                for item in node:
                    clean_schema(item)
        for t in tools:
            if isinstance(t, dict):
                schema = t.get("input_schema")
                if isinstance(schema, dict):
                    clean_schema(schema)
                else:
                    clean_schema(t)
        body["tools"] = tools

    async def _ensure_mandatory_reasoning(self, body: Dict[str, Any], anthropic_request: AnthropicRequest) -> None:
        """Re-enable reasoning for models that refuse to disable it.

        Only bodies that either disable thinking or ask for a very small answer are
        checked, so ordinary requests never pay for the metadata round-trip. When the
        model is mandatory, reasoning is turned on and `max_tokens` is raised above the
        reasoning budget — otherwise the model spends the whole budget thinking and
        returns an empty answer with `stop_reason: max_tokens`.
        """
        thinking = body.get("thinking")
        disabled = isinstance(thinking, dict) and thinking.get("type") == "disabled"
        max_tokens = body.get("max_tokens")
        tiny_budget = not isinstance(max_tokens, int) or max_tokens < _DEFAULT_REASONING_BUDGET + _ANSWER_ROOM
        if not (disabled or tiny_budget):
            return
        if not await _reasoning_is_mandatory(self.target_model, self.base_url, self._get_headers()):
            return
        budget = _DEFAULT_REASONING_BUDGET
        req_thinking = anthropic_request.thinking
        if req_thinking is not None and req_thinking.type == "enabled" and req_thinking.budget_tokens:
            budget = max(_DEFAULT_REASONING_BUDGET, req_thinking.budget_tokens)
        body["thinking"] = {"type": "enabled", "budget_tokens": budget}
        # Anthropic/OpenRouter reject non-1 temperature / top_p / top_k when thinking is enabled.
        body.pop("temperature", None)
        body.pop("top_p", None)
        body.pop("top_k", None)
        needed = _MISSING_MAX_TOKENS_FLOOR if anthropic_request.max_tokens is None else budget + _ANSWER_ROOM
        if not isinstance(body.get("max_tokens"), int) or body["max_tokens"] < needed:
            body["max_tokens"] = needed

    async def translate_request(self, anthropic_request: AnthropicRequest) -> Dict[str, Any]:
        self._anthropic_beta = str(getattr(anthropic_request, "_anthropic_beta", "") or "")
        claude_target = is_claude_model(self.target_model)
        body = anthropic_wire_body(
            anthropic_request,
            strip_beta_fields=not claude_target,
            strip_server_tools=not claude_target,
        )
        body["model"] = self.target_model
        self._sanitize_tools(body)
        if "dots" in self.target_model.lower():
            if anthropic_request.max_tokens and anthropic_request.max_tokens < 8192:
                body["max_tokens"] = 16384
            elif not anthropic_request.max_tokens:
                body["max_tokens"] = 16384
            if anthropic_request.tools and not anthropic_request.tool_choice:
                body["tool_choice"] = {"type": "auto"}
        if "cohere" in self.target_model.lower() or "north" in self.target_model.lower():
            body.pop("chat_template_kwargs", None)
        await self._ensure_mandatory_reasoning(body, anthropic_request)
        return body

    async def translate_response(self, provider_response: Dict[str, Any]) -> AnthropicResponse:
        return parse_anthropic_response(provider_response)

    async def generate(self, request_body: Dict[str, Any]) -> AnthropicResponse:
        async with httpx.AsyncClient(timeout=httpx.Timeout(300.0)) as client:
            resp = await client.post(
                f"{self.base_url}/v1/messages",
                headers=self._get_headers(),
                json=request_body,
            )
            resp.raise_for_status()
            return await self.translate_response(resp.json())

    async def stream(self, request_body: Dict[str, Any]) -> AsyncIterator[SSEEvent]:
        request_body["stream"] = True
        async with httpx.AsyncClient(timeout=httpx.Timeout(300.0)) as client:
            async with client.stream(
                "POST",
                f"{self.base_url}/v1/messages",
                headers=self._get_headers(),
                json=request_body,
            ) as response:
                if response.status_code != 200:
                    await response.aread()
                response.raise_for_status()
                async for event in iter_anthropic_sse_lines(response):
                    yield event
