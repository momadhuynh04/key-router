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
from models.anthropic import AnthropicRequest, AnthropicResponse
from models.events import SSEEvent


class GenericOpenAIProvider(OpenAIBaseProvider):
    supports_openai: bool = True

    def __init__(self, target_model: str, base_url: str, api_key: str, extra_headers: Dict[str, str] = None):
        super().__init__(target_model=target_model, base_url=base_url.rstrip("/"), api_key=api_key)
        self.extra_headers = extra_headers or {}

    def _get_headers(self) -> Dict[str, str]:
        headers = super()._get_headers()
        headers.update(self.extra_headers)
        return headers


class GenericAnthropicProvider(BaseProvider):
    supports_anthropic: bool = True

    def __init__(self, target_model: str, base_url: str, api_key: str, extra_headers: Dict[str, str] = None):
        super().__init__(target_model)
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.extra_headers = extra_headers or {}
        self._anthropic_beta: str = ""

    async def translate_request(self, anthropic_request: AnthropicRequest) -> Dict[str, Any]:
        self._anthropic_beta = str(getattr(anthropic_request, "_anthropic_beta", "") or "")
        claude_target = is_claude_model(self.target_model)
        body = anthropic_wire_body(
            anthropic_request,
            strip_beta_fields=not claude_target,
            strip_server_tools=not claude_target,
        )
        body["model"] = self.target_model
        return body

    async def translate_response(self, provider_response: Dict[str, Any]) -> AnthropicResponse:
        return parse_anthropic_response(provider_response)

    def _get_headers(self) -> Dict[str, str]:
        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        if self._anthropic_beta and is_claude_model(self.target_model):
            headers["anthropic-beta"] = self._anthropic_beta
        headers.update(self.extra_headers)
        return headers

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
