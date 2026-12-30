import json
from unittest.mock import patch, AsyncMock

import pytest
from fastapi.testclient import TestClient

from models.events import SSEEvent
from proxy import rate_limit
from proxy.server import app

client = TestClient(app)

NARRATION = "Let me check the files first."


def _stream_events(text: str):
    return [
        SSEEvent(event="message_start", data={"type": "message_start", "message": {"id": "m", "content": [], "usage": {"input_tokens": 1, "output_tokens": 0}}}),
        SSEEvent(event="content_block_start", data={"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
        SSEEvent(event="content_block_delta", data={"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}}),
        SSEEvent(event="content_block_stop", data={"type": "content_block_stop", "index": 0}),
        SSEEvent(event="message_delta", data={"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 1}}),
        SSEEvent(event="message_stop", data={"type": "message_stop"}),
    ]


@pytest.fixture
def runtime(monkeypatch):
    def _set(mode: str, rpm: int = 0):
        values = {"stream_mode": mode, "rate_limit_rpm": rpm, "rate_limit_max_wait_sec": 120}
        monkeypatch.setattr("proxy.routers.anthropic.get_runtime", lambda: values)
        monkeypatch.setattr("proxy.routers.responses.get_runtime", lambda: values)
        monkeypatch.setattr("proxy.rate_limit.get_runtime", lambda: values)
        rate_limit.reset()

    yield _set
    rate_limit.reset()


def _provider(calls: list):
    class Provider:
        async def translate_request(self, request, *args, **kwargs):
            return {}

        async def stream(self, body):
            calls.append(1)
            for event in _stream_events(NARRATION):
                yield event

        async def generate(self, body):
            calls.append(1)
            from models.anthropic import AnthropicResponse, AnthropicUsage
            return AnthropicResponse(
                id="msg_1",
                model="test",
                content=[{"type": "text", "text": NARRATION}],
                stop_reason="end_turn",
                usage=AnthropicUsage(input_tokens=1, output_tokens=1),
            )

    return Provider()


@patch("proxy.server.provider_router.get_provider")
def test_messages_stream_mode_forwards_without_retry(mock_get_provider, runtime):
    runtime("stream")
    calls = []
    mock_get_provider.return_value = _provider(calls)

    with client.stream("POST", "/v1/messages", json={
        "model": "claude",
        "tools": [{"name": "Read", "input_schema": {"type": "object", "properties": {}}}],
        "messages": [{"role": "user", "content": "go"}],
        "stream": True,
    }) as response:
        body = "".join(response.iter_text())

    assert len(calls) == 1
    assert NARRATION in body


@patch("proxy.server.provider_router.get_provider")
def test_messages_retry_mode_still_retries_narration(mock_get_provider, runtime):
    runtime("retry")
    calls = []
    mock_get_provider.return_value = _provider(calls)

    with client.stream("POST", "/v1/messages", json={
        "model": "claude",
        "tools": [{"name": "Read", "input_schema": {"type": "object", "properties": {}}}],
        "messages": [{"role": "user", "content": "go"}],
        "stream": True,
    }) as response:
        "".join(response.iter_text())

    assert len(calls) == 3


@patch("proxy.server.provider_router.get_provider")
def test_messages_non_stream_skips_retry_in_stream_mode(mock_get_provider, runtime):
    runtime("stream")
    calls = []
    mock_get_provider.return_value = _provider(calls)

    response = client.post("/v1/messages", json={
        "model": "claude",
        "tools": [{"name": "Read", "input_schema": {"type": "object", "properties": {}}}],
        "messages": [{"role": "user", "content": "go"}],
        "stream": False,
    })

    assert response.status_code == 200
    assert len(calls) == 1


@patch("proxy.server.provider_router.get_provider")
def test_responses_stream_mode_forwards_without_retry(mock_get_provider, runtime):
    runtime("stream")
    calls = []
    mock_get_provider.return_value = _provider(calls)

    with client.stream("POST", "/v1/responses", json={
        "model": "gpt-5-codex",
        "input": "go",
        "stream": True,
    }) as response:
        body = "".join(response.iter_text())

    assert len(calls) == 1
    assert NARRATION in body


@patch("proxy.server.provider_router.get_provider")
def test_messages_returns_429_when_rate_limit_wait_exceeds_max(mock_get_provider, runtime):
    runtime("retry", rpm=1)
    calls = []
    mock_get_provider.return_value = _provider(calls)

    payload = {
        "model": "claude",
        "messages": [{"role": "user", "content": "go"}],
        "stream": False,
    }

    with patch("proxy.rate_limit.get_runtime", return_value={
        "stream_mode": "retry", "rate_limit_rpm": 1, "rate_limit_max_wait_sec": 0,
    }):
        first = client.post("/v1/messages", json=payload)
        second = client.post("/v1/messages", json=payload)

    assert first.status_code == 200
    assert second.status_code == 429
    assert second.json()["error"]["type"] == "rate_limit_error"


@patch("proxy.server.provider_router.get_provider")
def test_messages_stream_surfaces_upstream_error(mock_get_provider, runtime):
    runtime("stream")

    class FailingProvider:
        async def translate_request(self, request, *args, **kwargs):
            return {}

        async def stream(self, body):
            raise RuntimeError("Upstream error: nim quota exceeded")
            yield  # pragma: no cover

    mock_get_provider.return_value = FailingProvider()

    response = client.post("/v1/messages", json={
        "model": "claude",
        "messages": [{"role": "user", "content": "go"}],
        "stream": True,
    })

    # Pre-stream failures surface as real HTTP error JSON (not HTTP 200 SSE)
    # so Claude Code SDK retries/backoffs and auto-compact triggers work properly.
    assert response.status_code == 500
    payload = response.json()
    assert payload["type"] == "error"
    assert "nim quota exceeded" in payload["error"]["message"]


@patch("proxy.server.provider_router.get_provider")
def test_messages_midstream_error_emits_sse_error_event(mock_get_provider, runtime):
    runtime("stream")

    class MidstreamFailingProvider:
        async def translate_request(self, request, *args, **kwargs):
            return {}

        async def stream(self, body):
            yield SSEEvent(event="message_start", data={
                "type": "message_start", "message": {"id": "m", "usage": {"input_tokens": 2}},
            })
            raise RuntimeError("Upstream error: connection reset mid-stream")

    mock_get_provider.return_value = MidstreamFailingProvider()

    with client.stream("POST", "/v1/messages", json={
        "model": "claude",
        "messages": [{"role": "user", "content": "go"}],
        "stream": True,
    }) as response:
        assert response.status_code == 200
        body = "".join(response.iter_text())

    assert "event: error" in body
    assert "connection reset mid-stream" in body
