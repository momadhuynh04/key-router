import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from models.anthropic import AnthropicRequest, Message, Thinking
from provider.openrouter.adapter import (
    OpenRouterProvider,
    OpenRouterAnthropicProvider,
)
import provider.openrouter.adapter as adapter


@pytest.fixture(autouse=True)
def clear_reasoning_cache():
    adapter._reasoning_cache.clear()
    yield
    adapter._reasoning_cache.clear()


@pytest.mark.asyncio
async def test_translate_request():
    provider = OpenRouterProvider(target_model="openrouter/qwen/qwen3.7-plus")

    anthropic_req = AnthropicRequest(
        model="claude-3-7-sonnet-20250219",
        messages=[Message(role="user", content="Hello")],
        stream=False
    )

    openai_req = await provider.translate_request(anthropic_req)

    assert openai_req["model"] == "openrouter/qwen/qwen3.7-plus"
    assert openai_req["messages"][0]["role"] == "user"
    assert openai_req["messages"][0]["content"] == "Hello"
    assert openai_req["stream"] is False


def _request(max_tokens=64, thinking=None):
    return AnthropicRequest(
        model="claude",
        messages=[{"role": "user", "content": "hi"}],
        max_tokens=max_tokens,
        thinking=thinking,
    )


@pytest.mark.asyncio
async def test_mandatory_model_reenables_disabled_thinking():
    """`thinking: disabled` on a mandatory-reasoning model must not reach OpenRouter."""
    provider = OpenRouterAnthropicProvider(target_model="meta/muse-ember-1.1:free")
    with patch.object(adapter, "_reasoning_is_mandatory", new=AsyncMock(return_value=True)):
        body = await provider.translate_request(
            _request(max_tokens=64, thinking=Thinking(type="disabled"))
        )

    assert body["thinking"] == {"type": "enabled", "budget_tokens": adapter._DEFAULT_REASONING_BUDGET}
    assert body["max_tokens"] >= adapter._DEFAULT_REASONING_BUDGET + adapter._ANSWER_ROOM


@pytest.mark.asyncio
async def test_mandatory_model_bumps_tiny_max_tokens_without_thinking():
    """Even without a thinking field, a tiny max_tokens leaves no room for the answer."""
    provider = OpenRouterAnthropicProvider(target_model="minimax/minimax-m2.5")
    with patch.object(adapter, "_reasoning_is_mandatory", new=AsyncMock(return_value=True)):
        body = await provider.translate_request(_request(max_tokens=64))

    assert body["thinking"]["type"] == "enabled"
    assert body["max_tokens"] >= adapter._DEFAULT_REASONING_BUDGET + adapter._ANSWER_ROOM


@pytest.mark.asyncio
async def test_non_mandatory_model_keeps_disabled_thinking():
    provider = OpenRouterAnthropicProvider(target_model="meta-llama/llama-3-8b-instruct")
    with patch.object(adapter, "_reasoning_is_mandatory", new=AsyncMock(return_value=False)):
        body = await provider.translate_request(
            _request(max_tokens=64, thinking=Thinking(type="disabled"))
        )

    assert body["thinking"] == {"type": "disabled"}
    assert body["max_tokens"] == 64


@pytest.mark.asyncio
async def test_large_request_skips_metadata_lookup():
    """A normal agentic turn must not pay for the per-model metadata round-trip."""
    provider = OpenRouterAnthropicProvider(target_model="meta/muse-ember-1.1:free")
    mock_lookup = AsyncMock(return_value=True)
    with patch.object(adapter, "_reasoning_is_mandatory", new=mock_lookup):
        body = await provider.translate_request(_request(max_tokens=128000))

    mock_lookup.assert_not_called()
    assert "thinking" not in body
    assert body["max_tokens"] == 128000


@pytest.mark.asyncio
async def test_reasoning_metadata_is_parsed_and_cached():
    response = MagicMock(status_code=200)
    response.json.return_value = {"data": {"reasoning": {"mandatory": True}}}
    client = MagicMock()
    client.get = AsyncMock(return_value=response)
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)

    with patch.object(adapter.httpx, "AsyncClient", return_value=client):
        first = await adapter._reasoning_is_mandatory("meta/muse-ember-1.1:free", "http://test", {})
        second = await adapter._reasoning_is_mandatory("meta/muse-ember-1.1:free", "http://test", {})

    assert first is True
    assert second is True
    assert client.get.await_count == 1


@pytest.mark.asyncio
async def test_reasoning_metadata_failure_is_not_mandatory():
    client = MagicMock()
    client.get = AsyncMock(side_effect=RuntimeError("offline"))
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)

    with patch.object(adapter.httpx, "AsyncClient", return_value=client):
        mandatory = await adapter._reasoning_is_mandatory("meta/muse-ember-1.1:free", "http://test", {})

    assert mandatory is False


@pytest.mark.asyncio
async def test_chat_path_bumps_tiny_request_for_mandatory_model():
    """Codex uses the Chat Completions adapter; a tiny budget returns empty content."""
    provider = OpenRouterProvider(target_model="meta/muse-ember-1.1:free")
    with patch.object(adapter, "_reasoning_is_mandatory", new=AsyncMock(return_value=True)):
        body = await provider.translate_request(_request(max_tokens=64))

    assert body["reasoning"] == {"max_tokens": adapter._DEFAULT_REASONING_BUDGET}
    assert body["max_tokens"] >= adapter._DEFAULT_REASONING_BUDGET + adapter._ANSWER_ROOM


@pytest.mark.asyncio
async def test_chat_path_large_request_untouched():
    provider = OpenRouterProvider(target_model="meta/muse-ember-1.1:free")
    mock_lookup = AsyncMock(return_value=True)
    with patch.object(adapter, "_reasoning_is_mandatory", new=mock_lookup):
        body = await provider.translate_request(_request(max_tokens=128000))

    mock_lookup.assert_not_called()
    assert "reasoning" not in body
    assert body["max_tokens"] == 128000


@pytest.mark.asyncio
async def test_chat_path_missing_max_tokens_gets_reasoning_room():
    """Codex omits max_output_tokens; mandatory reasoning then truncates tool args."""
    provider = OpenRouterProvider(target_model="meta/muse-ember-1.1:free")
    with patch.object(adapter, "_reasoning_is_mandatory", new=AsyncMock(return_value=True)):
        body = await provider.translate_request(_request(max_tokens=None))

    assert body["reasoning"] == {"max_tokens": adapter._DEFAULT_REASONING_BUDGET}
    assert body["max_tokens"] == adapter._MISSING_MAX_TOKENS_FLOOR
