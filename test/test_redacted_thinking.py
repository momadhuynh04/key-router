import json
from unittest.mock import patch, AsyncMock

from fastapi.testclient import TestClient

from models.anthropic import AnthropicResponse, AnthropicUsage
from models.events import SSEEvent
from proxy.routers.anthropic import _strip_redacted_blocks
from proxy.server import app

client = TestClient(app)


def _events(*items):
    return [SSEEvent(event=i["type"], data=i) for i in items]


def test_strip_redacted_blocks_renumbers_indices():
    stream = _events(
        {"type": "message_start", "message": {"id": "msg_1", "content": []}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "redacted_thinking", "data": "abc"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1, "content_block": {"type": "thinking", "thinking": ""}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "thinking_delta", "thinking": "hmm"}},
        {"type": "content_block_stop", "index": 1},
        {"type": "content_block_start", "index": 2, "content_block": {"type": "tool_use", "id": "toolu_1", "name": "Read", "input": {}}},
        {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": "{}"}},
        {"type": "content_block_stop", "index": 2},
        {"type": "message_stop"},
    )

    out = _strip_redacted_blocks(stream)

    types = [ev.data["type"] for ev in out]
    assert types == [
        "message_start",
        "content_block_start",
        "content_block_delta",
        "content_block_stop",
        "content_block_start",
        "content_block_delta",
        "content_block_stop",
        "message_stop",
    ]
    assert out[1].data["content_block"]["type"] == "thinking"
    assert out[1].data["index"] == 0
    assert out[2].data["index"] == 0
    assert out[3].data["index"] == 0
    assert out[4].data["content_block"]["type"] == "tool_use"
    assert out[4].data["index"] == 1
    assert out[5].data["index"] == 1
    assert out[7].data["type"] == "message_stop"


def test_strip_redacted_blocks_only_keeps_other_types():
    stream = _events(
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "hi"}},
        {"type": "content_block_stop", "index": 0},
    )
    out = _strip_redacted_blocks(stream)
    assert [ev.data["index"] for ev in out] == [0, 0, 0]


@patch("proxy.server.provider_router.get_provider")
def test_stream_drops_redacted_thinking(mock_get_provider):
    mock_provider = AsyncMock()
    mock_provider.translate_request = AsyncMock(return_value={})

    async def mock_stream(*args, **kwargs):
        for ev in _events(
            {"type": "message_start", "message": {"id": "msg_1", "content": [], "usage": {"input_tokens": 0, "output_tokens": 0}}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "redacted_thinking", "data": "secret"}},
            {"type": "content_block_stop", "index": 0},
            {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "done"}},
            {"type": "content_block_stop", "index": 1},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 1}},
            {"type": "message_stop"},
        ):
            yield ev

    mock_provider.stream = mock_stream
    mock_get_provider.return_value = mock_provider

    payload = {
        "model": "claude",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
    }

    with client.stream("POST", "/v1/messages", json=payload) as response:
        body = "".join(response.iter_text())

    assert "redacted_thinking" not in body
    parsed = [
        json.loads(line[len("data: "):])
        for line in body.splitlines()
        if line.startswith("data: ")
    ]
    starts = [e for e in parsed if e.get("type") == "content_block_start"]
    assert [e["index"] for e in starts] == [0]
    assert starts[0]["content_block"]["type"] == "text"
    assert any(e.get("delta", {}).get("text") == "done" for e in parsed)


@patch("proxy.server.provider_router.get_provider")
def test_non_stream_drops_redacted_thinking(mock_get_provider):
    mock_provider = AsyncMock()
    mock_provider.translate_request = AsyncMock(return_value={})
    mock_provider.generate = AsyncMock(
        return_value=AnthropicResponse(
            id="msg_1",
            model="stealth/crouton-alpha",
            content=[
                {"type": "redacted_thinking", "data": "secret"},
                {"type": "text", "text": "ok"},
            ],
            stop_reason="end_turn",
            usage=AnthropicUsage(input_tokens=1, output_tokens=1),
        )
    )
    mock_get_provider.return_value = mock_provider

    payload = {
        "model": "claude",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": False,
    }

    response = client.post("/v1/messages", json=payload)

    assert response.status_code == 200
    assert [b["type"] for b in response.json()["content"]] == ["text"]
