import json
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

from models.anthropic import AnthropicRequest, AnthropicResponse, AnthropicUsage, Message
from models.events import SSEEvent
from proxy.context_recovery import call_with_context_recovery, stream_with_context_recovery
from proxy.context_shrink import (
    drop_oldest_turns,
    keep_last_turn_only,
    shrink_request,
    trim_large_tool_results,
)
from proxy.server import app

client = TestClient(app)


def _http_error(status: int, body: str) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "http://upstream.test/chat/completions")
    response = httpx.Response(status, text=body)
    return httpx.HTTPStatusError("bad response", request=request, response=response)


def _request_with_turns():
    return AnthropicRequest(
        model="gpt-5-codex",
        messages=[
            Message(role="user", content="first"),
            Message(role="assistant", content=[
                {"type": "tool_use", "id": "toolu_c1", "name": "exec_command", "input": {"cmd": "ls"}},
            ]),
            Message(role="user", content=[
                {"type": "tool_result", "tool_use_id": "toolu_c1", "content": "a.txt\nb.txt"},
            ]),
            Message(role="assistant", content="listed"),
            Message(role="user", content="second"),
            Message(role="assistant", content=[
                {"type": "tool_use", "id": "toolu_c2", "name": "exec_command", "input": {"cmd": "pwd"}},
            ]),
            Message(role="user", content=[
                {"type": "tool_result", "tool_use_id": "toolu_c2", "content": "/repo"},
            ]),
        ],
    )


def test_trim_large_tool_results_keeps_pairing():
    request = AnthropicRequest(
        model="m",
        messages=[
            Message(role="user", content="run"),
            Message(role="assistant", content=[
                {"type": "tool_use", "id": "toolu_1", "name": "exec_command", "input": {"cmd": "cat big"}},
            ]),
            Message(role="user", content=[
                {"type": "tool_result", "tool_use_id": "toolu_1", "content": "x" * 50000},
            ]),
        ],
    )

    assert trim_large_tool_results(request, cap=1000) is True
    result = request.messages[2].content[0]
    assert result["type"] == "tool_result"
    assert result["tool_use_id"] == "toolu_1"
    assert len(result["content"]) < 50000
    assert "truncated" in result["content"]
    assert request.messages[1].content[0]["id"] == "toolu_1"


def test_drop_oldest_turns_never_splits_tool_pair():
    request = _request_with_turns()

    assert drop_oldest_turns(request) is True
    roles = [m.role for m in request.messages]
    assert roles[0] == "user"
    tool_use_ids = {
        block["id"]
        for m in request.messages if isinstance(m.content, list)
        for block in m.content if isinstance(block, dict) and block.get("type") == "tool_use"
    }
    tool_result_ids = {
        block["tool_use_id"]
        for m in request.messages if isinstance(m.content, list)
        for block in m.content if isinstance(block, dict) and block.get("type") == "tool_result"
    }
    assert tool_use_ids == tool_result_ids
    assert "toolu_c2" in tool_use_ids


def test_keep_last_turn_only_keeps_pair():
    request = _request_with_turns()

    assert keep_last_turn_only(request) is True
    assert request.messages[0].content == "second"
    assert request.messages[1].content[0]["id"] == "toolu_c2"
    assert request.messages[2].content[0]["tool_use_id"] == "toolu_c2"


def test_shrink_levels_escalate():
    request = AnthropicRequest(
        model="m",
        messages=[
            Message(role="user", content="old"),
            Message(role="assistant", content="ok"),
            Message(role="user", content="new"),
        ],
    )
    assert shrink_request(request, 0) is False  # no images
    assert shrink_request(request, 1) is False  # no huge tool result
    assert shrink_request(request, 2) is True   # drops the oldest turn


def _success_response():
    return AnthropicResponse(
        id="msg_ok",
        model="m",
        content=[{"type": "text", "text": "ok"}],
        stop_reason="end_turn",
        usage=AnthropicUsage(input_tokens=5, output_tokens=2),
    )


@pytest.mark.asyncio
async def test_call_with_context_recovery_shrinks_and_retries():
    request = _request_with_turns()

    class Provider:
        def __init__(self):
            self.bodies = []

        async def translate_request(self, req):
            self.bodies.append(len(req.messages))
            return {"messages": [m.role for m in req.messages]}

        async def generate(self, body):
            if len(self.bodies) == 1:
                raise _http_error(400, '{"type":"error","error":{"type":"invalid_request_error","message":"prompt is too long: 300000 tokens > 200000 maximum"}}')
            return _success_response()

    provider = Provider()
    response = await call_with_context_recovery(provider, request)

    assert response.content[0]["text"] == "ok"
    assert len(provider.bodies) == 2
    assert provider.bodies[1] < provider.bodies[0]


@pytest.mark.asyncio
async def test_call_with_context_recovery_gives_up_when_nothing_to_shrink():
    request = AnthropicRequest(model="m", messages=[Message(role="user", content="hi")])

    class Provider:
        async def translate_request(self, req):
            return {}

        async def generate(self, body):
            raise _http_error(400, '{"error":{"code":"context_length_exceeded","message":"too long"}}')

    with pytest.raises(httpx.HTTPStatusError):
        await call_with_context_recovery(Provider(), request)


@pytest.mark.asyncio
async def test_stream_with_context_recovery_handles_error_before_first_event():
    request = _request_with_turns()

    class Provider:
        def __init__(self):
            self.attempts = 0

        async def translate_request(self, req):
            return {}

        async def stream(self, body):
            self.attempts += 1
            if self.attempts == 1:
                raise _http_error(400, '{"error":{"message":"This request exceeds the model\'s maximum context length","code":"context_length_exceeded"}}')
            yield SSEEvent(event="message_start", data={"type": "message_start", "message": {"usage": {"input_tokens": 1}}})
            yield SSEEvent(event="message_stop", data={"type": "message_stop"})

    provider = Provider()
    events = [ev async for ev in stream_with_context_recovery(provider, request)]

    assert provider.attempts == 2
    assert events[0].data["type"] == "message_start"


class _ContextFailingProvider:
    def __init__(self, *, stream: bool):
        self.is_stream = stream

    async def translate_request(self, request):
        return {}

    async def generate(self, body):
        raise _http_error(400, '{"error":{"message":"This request exceeds the model\'s maximum context length. Shorten or compact the conversation and retry","type":"invalid_request_error","param":"messages","code":"context_length_exceeded"}}')

    async def stream(self, body):
        raise _http_error(400, '{"error":{"message":"This request exceeds the model\'s maximum context length","type":"invalid_request_error","code":"context_length_exceeded"}}')
        yield  # pragma: no cover


@patch("proxy.server.provider_router.get_provider")
def test_responses_nonstream_context_error_code(mock_get_provider):
    mock_get_provider.return_value = _ContextFailingProvider(stream=False)

    response = client.post("/v1/responses", json={
        "model": "gpt-5-codex",
        "input": "hello",
    })

    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "context_length_exceeded"
    assert error["type"] == "invalid_request_error"
    assert error["param"] == "input"


@patch("proxy.server.provider_router.get_provider")
def test_responses_stream_context_error_code(mock_get_provider):
    mock_get_provider.return_value = _ContextFailingProvider(stream=True)

    response = client.post("/v1/responses", json={
        "model": "gpt-5-codex",
        "input": "hello",
        "stream": True,
    })

    assert response.status_code == 200
    events = []
    name = None
    for line in response.text.splitlines():
        if line.startswith("event: "):
            name = line[len("event: "):]
        elif line.startswith("data: ") and name:
            events.append((name, json.loads(line[len("data: "):])))
    failed = next(payload for ev_name, payload in events if ev_name == "response.failed")
    assert failed["response"]["error"]["code"] == "context_length_exceeded"
    assert failed["response"]["status"] == "failed"


@patch("proxy.server.provider_router.get_provider")
def test_responses_stream_error_event_maps_context_code(mock_get_provider):
    class ErrorEventProvider:
        async def translate_request(self, request):
            return {}

        async def stream(self, body):
            yield SSEEvent(event="message_start", data={
                "type": "message_start", "message": {"usage": {"input_tokens": 3}}
            })
            yield SSEEvent(event="error", data={
                "type": "error",
                "error": {"type": "invalid_request_error", "message": "prompt is too long: 300000 tokens > 200000 maximum"},
            })

    mock_get_provider.return_value = ErrorEventProvider()

    response = client.post("/v1/responses", json={
        "model": "gpt-5-codex",
        "input": "hello",
        "stream": True,
    })

    assert "response.failed" in response.text
    failed_line = next(
        line for line in response.text.splitlines() if line.startswith("data: ") and "response.failed" in line
    )
    failed = json.loads(failed_line[len("data: "):])
    assert failed["response"]["error"]["code"] == "context_length_exceeded"


@patch("proxy.server.provider_router.get_provider")
def test_responses_stream_recovers_by_shrinking(mock_get_provider):
    class FlakyProvider:
        def __init__(self):
            self.calls = 0

        async def translate_request(self, request):
            return {"messages": len(request.messages)}

        async def stream(self, body):
            self.calls += 1
            if self.calls == 1:
                raise _http_error(400, '{"error":{"code":"context_length_exceeded","message":"too long"}}')
            yield SSEEvent(event="message_start", data={
                "type": "message_start", "message": {"usage": {"input_tokens": 3}}
            })
            yield SSEEvent(event="content_block_start", data={
                "type": "content_block_start", "index": 0,
                "content_block": {"type": "text", "text": ""},
            })
            yield SSEEvent(event="content_block_delta", data={
                "type": "content_block_delta", "index": 0,
                "delta": {"type": "text_delta", "text": "ok"},
            })
            yield SSEEvent(event="content_block_stop", data={"type": "content_block_stop", "index": 0})
            yield SSEEvent(event="message_delta", data={
                "type": "message_delta", "delta": {"stop_reason": "end_turn"},
                "usage": {"output_tokens": 1, "input_tokens": 3},
            })
            yield SSEEvent(event="message_stop", data={"type": "message_stop"})

        async def generate(self, body):
            return _success_response()

    provider = FlakyProvider()
    mock_get_provider.return_value = provider

    response = client.post("/v1/responses", json={
        "model": "gpt-5-codex",
        "input": [
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "old"}]},
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "hi"}]},
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "new"}]},
        ],
        "stream": True,
    })

    assert provider.calls == 2
    assert "response.completed" in response.text
