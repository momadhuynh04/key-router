import httpx
from typing import AsyncIterator, Dict, Any
from provider.base import (
    BaseProvider,
    anthropic_wire_body,
    iter_anthropic_sse_lines,
    parse_anthropic_response,
)
from provider.openai_base import OpenAIBaseProvider
from models.anthropic import AnthropicRequest, AnthropicResponse
from models.events import SSEEvent
from config.secrets import get_builtin_key, get_builtin_base_url


class DeepSeekAnthropicProvider(BaseProvider):
    supports_anthropic: bool = True

    def __init__(self, target_model: str):
        super().__init__(target_model)
        self.api_key = get_builtin_key("deepseek")
        self.base_url = get_builtin_base_url("deepseek_anthropic").rstrip("/")

    async def translate_request(self, anthropic_request: AnthropicRequest) -> Dict[str, Any]:
        body = anthropic_wire_body(
            anthropic_request,
            strip_beta_fields=True,
            strip_server_tools=True,
        )
        body["model"] = self.target_model
        return body

    async def translate_response(self, provider_response: Dict[str, Any]) -> AnthropicResponse:
        return parse_anthropic_response(provider_response)

    def _get_headers(self) -> Dict[str, str]:
        return {
            "x-api-key": self.api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }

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


DeepSeekProvider = DeepSeekAnthropicProvider


class DeepSeekOpenAIProvider(OpenAIBaseProvider):
    supports_openai: bool = True

    def __init__(self, target_model: str):
        super().__init__(
            target_model=target_model,
            base_url=get_builtin_base_url("deepseek_openai").rstrip("/"),
            api_key=get_builtin_key("deepseek"),
        )
