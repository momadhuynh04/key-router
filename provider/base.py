from abc import ABC, abstractmethod
from typing import AsyncIterator, Dict, Any
from models.anthropic import AnthropicRequest, AnthropicResponse
from models.events import SSEEvent

DEFAULT_ANTHROPIC_MAX_TOKENS = 32768

_INTERNAL_REQUEST_FIELDS = (
    "reasoning_effort",
    "response_format",
    "parallel_tool_calls",
    "tool_meta",
    "web_search",
)


def anthropic_wire_body(anthropic_request: AnthropicRequest) -> Dict[str, Any]:
    """Serialize the internal request for a native Anthropic `/v1/messages` upstream.

    Drops proxy-only extras (AnthropicRequest allows extra fields) and guarantees
    `max_tokens`: Codex omits `max_output_tokens`, while the Messages API requires it.
    """
    body = anthropic_request.model_dump(exclude_none=True)
    for field in _INTERNAL_REQUEST_FIELDS:
        body.pop(field, None)
    if not body.get("max_tokens"):
        body["max_tokens"] = DEFAULT_ANTHROPIC_MAX_TOKENS
    return body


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
