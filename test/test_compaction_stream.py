import asyncio
import json
from unittest.mock import patch, AsyncMock

from fastapi.testclient import TestClient

from models.events import SSEEvent
from proxy.routers.anthropic import _is_compaction_request
from models.anthropic import AnthropicRequest
from proxy.server import app

client = TestClient(app)

TOOLS = [{
    "name": "Read",
    "description": "Read a file",
    "input_schema": {"type": "object", "properties": {"file_path": {"type": "string"}}},
}]

COMPACTION_PROMPT = (
    "[Request interrupted by user]\n\n"
    "CRITICAL: Respond with TEXT ONLY. Do NOT call any tools.\n\n"
    "Your entire response must be plain text: an <analysis> block followed by a <summary> block."
)


def _stream_events(text, stop="end_turn"):
    return [
        SSEEvent(event="message_start", data={"type": "message_start", "message": {"id": "m", "content": [], "usage": {"input_tokens": 1, "output_tokens": 0}}}),
        SSEEvent(event="content_block_start", data={"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
        SSEEvent(event="content_block_delta", data={"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}}),
        SSEEvent(event="content_block_stop", data={"type": "content_block_stop", "index": 0}),
        SSEEvent(event="message_delta", data={"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": 1}}),
        SSEEvent(event="message_stop", data={"type": "message_stop"}),
    ]


def test_compaction_request_detected():
    request = AnthropicRequest(model="claude", messages=[{"role": "user", "content": COMPACTION_PROMPT}])
    assert _is_compaction_request(request)


def test_normal_request_is_not_compaction():
    request = AnthropicRequest(model="claude", messages=[{"role": "user", "content": "Let me check the files."}])
    assert not _is_compaction_request(request)


@patch("proxy.server.provider_router.get_provider")
def test_compaction_stream_is_not_retried(mock_get_provider):
    calls = []
    mock_provider = AsyncMock()
    mock_provider.translate_request = AsyncMock(return_value={})

    async def mock_stream(*args, **kwargs):
        calls.append(1)
        for event in _stream_events("Let me work through this conversation chronologically."):
            yield event

    mock_provider.stream = mock_stream
    mock_get_provider.return_value = mock_provider

    payload = {
        "model": "claude",
        "tools": TOOLS,
        "messages": [{"role": "user", "content": COMPACTION_PROMPT}],
        "stream": True,
    }

    with client.stream("POST", "/v1/messages", json=payload) as response:
        body = "".join(response.iter_text())

    assert len(calls) == 1
    assert "Let me work through this conversation" in body
    assert '"type": "message_stop"' in body


@patch("proxy.server.provider_router.get_provider")
def test_slow_upstream_emits_keepalive_pings(mock_get_provider, monkeypatch):
    monkeypatch.setattr("proxy.routers.anthropic.STREAM_KEEPALIVE_SECONDS", 0.01)
    monkeypatch.setattr("proxy.websearch.configured", lambda: False)
    mock_provider = AsyncMock()
    mock_provider.translate_request = AsyncMock(return_value={})

    async def mock_stream(*args, **kwargs):
        for event in _stream_events("done"):
            await asyncio.sleep(0.03)
            yield event

    mock_provider.stream = mock_stream
    mock_get_provider.return_value = mock_provider

    payload = {
        "model": "claude",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
    }

    with client.stream("POST", "/v1/messages", json=payload) as response:
        body = "".join(response.iter_text())

    assert 'event: ping\ndata: {"type": "ping"}' in body
    assert '"type": "message_stop"' in body
