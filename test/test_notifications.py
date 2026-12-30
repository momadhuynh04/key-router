import base64
import io
import json
import struct
import wave
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from config import notifications
from models.anthropic import AnthropicResponse, AnthropicUsage, AnthropicRequest, Message
from models.events import SSEEvent
from proxy import turn_detection
from proxy.server import app

client = TestClient(app)

_real_play = notifications.play


@pytest.fixture
def notify_env(tmp_path, monkeypatch):
    config_path = tmp_path / "config.json"
    config_path.write_text("{}", encoding="utf-8")
    sound_dir = tmp_path / "sounds"
    monkeypatch.setattr(notifications, "_get_config_path", lambda: str(config_path))
    monkeypatch.setattr(notifications, "_get_sound_dir", lambda: sound_dir)
    monkeypatch.setattr(notifications, "play", _real_play)
    notifications._last_played = 0.0
    yield config_path, sound_dir


def _wav_bytes(duration_sec: float = 0.1) -> bytes:
    buffer = io.BytesIO()
    sample_rate = 8000
    frames = [int(20000 * __import__("math").sin(i / 5)) for i in range(int(sample_rate * duration_sec))]
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(sample_rate)
        writer.writeframes(struct.pack("<" + "h" * len(frames), *frames))
    return buffer.getvalue()


def test_notification_defaults(notify_env):
    settings = notifications.get_settings()
    assert settings["enabled"] is True
    assert settings["sound"] == "default"
    assert settings["sounds"] == [
        {"id": "default", "name": "Default chime", "builtin": True}
    ]


def test_set_notifications_and_validation(notify_env):
    saved = notifications.set_settings(False, "default")
    assert saved["enabled"] is False
    assert saved["sound"] == "default"
    assert notifications.get_settings()["enabled"] is False

    with pytest.raises(ValueError):
        notifications.set_settings(True, "missing.wav")


def test_default_sound_is_generated_loud_wav(notify_env):
    path = notifications.default_sound_path()

    assert path.is_file()
    assert path.name == "default.wav"
    with wave.open(str(path), "rb") as reader:
        assert reader.getnchannels() == 1
        assert reader.getsampwidth() == 2
        frames = struct.unpack("<" + "h" * reader.getnframes(), reader.readframes(reader.getnframes()))
    assert len(frames) > 8000
    assert max(abs(frame) for frame in frames) > 25000
    # The generated default file must not show up as an uploaded custom sound.
    assert [s["id"] for s in notifications.list_sounds()] == ["default"]


def test_upload_list_select_and_delete_custom_sound(notify_env):
    data = _wav_bytes()
    sound_id = notifications.save_uploaded_sound(
        "My Alert!!.WAV", base64.b64encode(data).decode()
    )
    assert sound_id == "my_alert.wav"
    sound_dir = notify_env[1]
    assert (sound_dir / sound_id).is_file()

    settings = notifications.set_settings(True, sound_id)
    assert settings["sound"] == sound_id
    assert any(s["id"] == sound_id and not s["builtin"] for s in settings["sounds"])

    assert notifications.delete_uploaded_sound(sound_id) is True
    assert not (sound_dir / sound_id).exists()
    assert notifications.get_settings()["sound"] == "default"


def test_upload_validation(notify_env):
    with pytest.raises(ValueError):
        notifications.save_uploaded_sound("sound.txt", base64.b64encode(b"x").decode())
    with pytest.raises(ValueError):
        notifications.save_uploaded_sound("default.wav", base64.b64encode(b"x").decode())
    with pytest.raises(ValueError):
        notifications.save_uploaded_sound("bad.wav", "not base64")
    with pytest.raises(ValueError):
        notifications.save_uploaded_sound("empty.wav", "")
    with pytest.raises(ValueError):
        notifications.save_uploaded_sound(
            "huge.wav", base64.b64encode(b"x" * (notifications.MAX_SOUND_BYTES + 1)).decode()
        )


def test_notify_respects_enabled_sound_and_debounce(notify_env, monkeypatch):
    notifications._last_played = 0.0
    notifications.set_settings(True, "default")
    played_paths = []
    monkeypatch.setattr(notifications, "_start_play", lambda path: played_paths.append(path))

    assert notifications.notify_agent_done("codex") is True
    assert played_paths[-1].name == "default.wav"

    # Within the debounce window the same completion burst is ignored.
    assert notifications.notify_agent_done("codex") is False
    assert len(played_paths) == 1

    assert _real_play(force=True) is True
    assert len(played_paths) == 2

    notifications._last_played = 0.0
    notifications.set_settings(False, "default")
    assert notifications.notify_agent_done("codex") is False
    assert len(played_paths) == 2


def test_settings_notifications_api(notify_env, monkeypatch):
    played = []
    monkeypatch.setattr(notifications, "_start_play", lambda path: played.append(path))

    data = client.get("/api/settings").json()
    assert data["notifications"]["enabled"] is True
    assert data["notifications"]["sound"] == "default"

    response = client.put("/api/settings/notifications", json={"enabled": False, "sound": "default"})
    assert response.status_code == 200
    assert response.json()["notifications"]["enabled"] is False

    uploaded = client.post("/api/settings/notifications/sound", json={
        "filename": "ping.wav",
        "data_base64": base64.b64encode(_wav_bytes()).decode(),
    })
    assert uploaded.status_code == 200
    assert uploaded.json()["notifications"]["sound"] == "ping.wav"

    assert client.post("/api/settings/notifications/test").status_code == 200
    assert played and played[-1].name == "ping.wav"

    deleted = client.delete("/api/settings/notifications/sound/ping.wav")
    assert deleted.status_code == 200
    assert deleted.json()["notifications"]["sound"] == "default"
    assert client.delete("/api/settings/notifications/sound/nope.wav").status_code == 404


def _response(content, stop_reason="end_turn"):
    return AnthropicResponse(
        id="msg_1",
        model="m",
        content=content,
        stop_reason=stop_reason,
        usage=AnthropicUsage(input_tokens=3, output_tokens=2),
    )


def _stream(events):
    async def gen(_body):
        for event in events:
            yield event

    return gen


_CODEX_TOOLS = [{
    "type": "function", "name": "exec_command",
    "parameters": {"type": "object", "properties": {"cmd": {"type": "string"}}},
}]
_CLAUDE_TOOLS = [{
    "name": "Bash", "input_schema": {"type": "object", "properties": {}},
}]


@patch("proxy.server.provider_router.get_provider")
def test_responses_nonstream_notifies_only_without_tool_call(mock_get_provider, monkeypatch):
    calls = []
    monkeypatch.setattr(notifications, "notify_agent_done", lambda source="": calls.append(source) or True)
    mock_provider = mock_get_provider.return_value
    mock_provider.translate_request = AsyncMock(return_value={})

    mock_provider.generate = AsyncMock(
        return_value=_response([{"type": "text", "text": "done"}])
    )
    response = client.post("/v1/responses", json={
        "model": "gpt-5-codex", "input": "hi", "tools": _CODEX_TOOLS,
    })
    assert response.status_code == 200
    assert calls == ["codex"]

    calls.clear()
    # No tools = not an agent turn (auxiliary/helper request).
    response = client.post("/v1/responses", json={"model": "gpt-5-codex", "input": "hi"})
    assert response.status_code == 200
    assert calls == []

    calls.clear()
    mock_provider.generate = AsyncMock(
        return_value=_response(
            [{"type": "tool_use", "id": "toolu_1", "name": "exec_command", "input": {"cmd": "ls"}}],
            stop_reason="tool_use",
        )
    )
    response = client.post("/v1/responses", json={
        "model": "gpt-5-codex", "input": "hi", "tools": _CODEX_TOOLS,
    })
    assert response.status_code == 200
    assert calls == []


@patch("proxy.server.provider_router.get_provider")
def test_responses_notifies_with_codex_additional_tools(mock_get_provider, monkeypatch):
    calls = []
    monkeypatch.setattr(notifications, "notify_agent_done", lambda source="": calls.append(source) or True)
    mock_provider = mock_get_provider.return_value
    mock_provider.translate_request = AsyncMock(return_value={})
    mock_provider.generate = AsyncMock(
        return_value=_response([{"type": "text", "text": "done"}])
    )

    response = client.post("/v1/responses", json={
        "model": "gpt-5-codex",
        "input": [
            {"type": "additional_tools", "tools": [{
                "type": "namespace", "name": "functions", "tools": [
                    {"type": "custom", "name": "exec", "description": "Run JavaScript"},
                ],
            }]},
            {"type": "message", "role": "user", "content": [
                {"type": "input_text", "text": "hi"},
            ]},
        ],
    })

    assert response.status_code == 200
    assert calls == ["codex"]


@patch("proxy.server.provider_router.get_provider")
def test_responses_stream_notifies_only_without_tool_call(mock_get_provider, monkeypatch):
    calls = []
    monkeypatch.setattr(notifications, "notify_agent_done", lambda source="": calls.append(source) or True)
    mock_provider = mock_get_provider.return_value
    mock_provider.translate_request = AsyncMock(return_value={})

    text_events = [
        SSEEvent(event="message_start", data={"type": "message_start", "message": {"usage": {"input_tokens": 3}}}),
        SSEEvent(event="content_block_start", data={"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
        SSEEvent(event="content_block_delta", data={"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "done"}}),
        SSEEvent(event="content_block_stop", data={"type": "content_block_stop", "index": 0}),
        SSEEvent(event="message_delta", data={"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 1}}),
        SSEEvent(event="message_stop", data={"type": "message_stop"}),
    ]
    mock_provider.stream = _stream(text_events)
    response = client.post("/v1/responses", json={
        "model": "gpt-5-codex", "input": "hi", "stream": True, "tools": _CODEX_TOOLS,
    })
    assert response.status_code == 200
    assert calls == ["codex"]

    calls.clear()
    tool_events = [
        SSEEvent(event="message_start", data={"type": "message_start", "message": {"usage": {"input_tokens": 3}}}),
        SSEEvent(event="content_block_start", data={"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": "toolu_1", "name": "exec_command", "input": {}}}),
        SSEEvent(event="content_block_delta", data={"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": "{}"}}),
        SSEEvent(event="content_block_stop", data={"type": "content_block_stop", "index": 0}),
        SSEEvent(event="message_delta", data={"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 1}}),
        SSEEvent(event="message_stop", data={"type": "message_stop"}),
    ]
    mock_provider.stream = _stream(tool_events)
    response = client.post("/v1/responses", json={
        "model": "gpt-5-codex", "input": "hi", "stream": True, "tools": _CODEX_TOOLS,
    })
    assert response.status_code == 200
    assert calls == []


@patch("proxy.server.provider_router.get_provider")
def test_messages_nonstream_and_stream_notifications(mock_get_provider, monkeypatch):
    calls = []
    monkeypatch.setattr(notifications, "notify_agent_done", lambda source="": calls.append(source) or True)
    mock_provider = mock_get_provider.return_value
    mock_provider.translate_request = AsyncMock(return_value={})
    mock_provider.generate = AsyncMock(
        return_value=_response([{"type": "text", "text": "done"}])
    )

    def _messages_body(**extra):
        return {
            "model": "claude", "max_tokens": 100, "tools": _CLAUDE_TOOLS,
            "messages": [{"role": "user", "content": "hi"}], **extra,
        }

    response = client.post("/v1/messages", json=_messages_body())
    assert response.status_code == 200
    assert calls == ["claude-code"]

    calls.clear()
    # No tools = auxiliary/helper request: no notification.
    response = client.post("/v1/messages", json={
        "model": "claude", "max_tokens": 100,
        "messages": [{"role": "user", "content": "hi"}],
    })
    assert response.status_code == 200
    assert calls == []

    calls.clear()
    mock_provider.generate = AsyncMock(
        return_value=_response(
            [{"type": "tool_use", "id": "toolu_1", "name": "Read", "input": {"file_path": "x"}}],
            stop_reason="tool_use",
        )
    )
    response = client.post("/v1/messages", json=_messages_body())
    assert response.status_code == 200
    assert calls == []

    calls.clear()
    stream_events = [
        SSEEvent(event="message_start", data={"type": "message_start", "message": {"usage": {"input_tokens": 3}}}),
        SSEEvent(event="content_block_start", data={"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
        SSEEvent(event="content_block_delta", data={"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "done"}}),
        SSEEvent(event="content_block_stop", data={"type": "content_block_stop", "index": 0}),
        SSEEvent(event="message_delta", data={"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 1}}),
        SSEEvent(event="message_stop", data={"type": "message_stop"}),
    ]
    mock_provider.stream = _stream(stream_events)
    response = client.post("/v1/messages", json=_messages_body(stream=True))
    assert response.status_code == 200
    assert calls == ["claude-code"]

    calls.clear()
    tool_stream = [
        SSEEvent(event="message_start", data={"type": "message_start", "message": {"usage": {"input_tokens": 3}}}),
        SSEEvent(event="content_block_start", data={"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": "toolu_1", "name": "Read", "input": {}}}),
        SSEEvent(event="content_block_delta", data={"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": "{}"}}),
        SSEEvent(event="content_block_stop", data={"type": "content_block_stop", "index": 0}),
        SSEEvent(event="message_delta", data={"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 1}}),
        SSEEvent(event="message_stop", data={"type": "message_stop"}),
    ]
    mock_provider.stream = _stream(tool_stream)
    response = client.post("/v1/messages", json=_messages_body(stream=True))
    assert response.status_code == 200
    assert calls == []


def test_turn_detection_excludes_auxiliary_and_compaction():
    tools = _CLAUDE_TOOLS
    real = AnthropicRequest(
        model="claude", tools=tools,
        messages=[Message(role="user", content="fix the bug")],
    )
    assert turn_detection.should_notify(real) is True

    side_query = AnthropicRequest(
        model="claude", tools=tools,
        system="You run a web search for another Claude model, which is waiting on the result.",
        messages=[Message(role="user", content="Perform a web search for the query: x")],
    )
    assert turn_detection.should_notify(side_query) is False

    classifier = AnthropicRequest(
        model="claude", tools=tools,
        system="You are a security monitor for autonomous AI coding agents.",
        messages=[Message(role="user", content="<transcript>...</transcript>")],
    )
    assert turn_detection.should_notify(classifier) is False

    compaction = AnthropicRequest(
        model="claude", tools=tools,
        messages=[Message(role="user", content=(
            "You are performing a CONTEXT CHECKPOINT COMPACTION. Create a handoff summary."
        ))],
    )
    assert turn_detection.should_notify(compaction) is False

    no_tools = AnthropicRequest(
        model="claude",
        messages=[Message(role="user", content="hi")],
    )
    assert turn_detection.should_notify(no_tools) is False


def test_turn_detection_excludes_subagents_memory_and_headers():
    tools = _CLAUDE_TOOLS
    base = AnthropicRequest(
        model="claude", tools=tools,
        messages=[Message(role="user", content="run tests")],
    )
    assert turn_detection.should_notify(base) is True

    # Claude Code subagent via SubagentHandback tool
    sub_tool = AnthropicRequest(
        model="claude",
        tools=tools + [{"name": "SubagentHandback", "input_schema": {"type": "object"}}],
        messages=[Message(role="user", content="verify files")],
    )
    assert turn_detection.should_notify(sub_tool) is False

    # Claude Code subagent via earlier <system-reminder> message
    sub_msg = AnthropicRequest(
        model="claude",
        tools=tools,
        messages=[
            Message(role="user", content="<system-reminder>\nYour final report is delivered through SubagentHandback: call it when done."),
            Message(role="assistant", content="checking..."),
            Message(role="user", content="tool output"),
        ],
    )
    assert turn_detection.should_notify(sub_msg) is False

    # Post-turn memory extraction & Codex rollout/title background prompts
    mem_extract = AnthropicRequest(
        model="claude", tools=tools,
        system="You are now acting as the memory extraction subagent. Analyze the most recent turn.",
        messages=[Message(role="user", content="update memories")],
    )
    assert turn_detection.should_notify(mem_extract) is False

    rollout = AnthropicRequest(
        model="gpt-5-codex", tools=_CODEX_TOOLS,
        system="Analyze this rollout and produce JSON with `rollout_summary` and `rollout_slug`.",
        messages=[Message(role="user", content="rollout")],
    )
    assert turn_detection.should_notify(rollout) is False

    # tool_choice=none & structured JSON output side queries
    tc_none = AnthropicRequest(
        model="claude", tools=tools,
        tool_choice={"type": "none"},
        messages=[Message(role="user", content="classify")],
    )
    assert turn_detection.should_notify(tc_none) is False

    structured = AnthropicRequest(
        model="claude", tools=tools,
        output_config={"format": {"type": "json_schema", "schema": {"type": "object"}}},
        messages=[Message(role="user", content="evaluate")],
    )
    assert turn_detection.should_notify(structured) is False

    # Subagent & auxiliary headers (Claude Code + Codex)
    for hdr in (
        {"x-claude-code-parent-agent-id": "agent-123"},
        {"x-claude-code-auxiliary-type": "classifier"},
        {"x-claude-code-compaction": "1"},
        {"x-claude-runner-nested-call": "true"},
        {"x-openai-subagent": "review"},
        {"x-codex-parent-thread-id": "thr-abc"},
        {"x-codex-guardian": "1"},
        {"x-openai-memgen-request": "true"},
    ):
        assert turn_detection.should_notify(base, headers=hdr) is False, hdr


@patch("proxy.server.provider_router.get_provider")
def test_passthrough_stream_never_notifies_on_error_cut_empty_or_subagent(mock_get_provider, monkeypatch):
    from config import runtime_settings

    calls = []
    monkeypatch.setattr(notifications, "notify_agent_done", lambda source="": calls.append(source) or True)
    monkeypatch.setattr(
        runtime_settings,
        "get_runtime",
        lambda: {"stream_mode": "stream", "rate_limit_rpm": 0, "rate_limit_max_wait_sec": 120, "codex_context_window": 0},
    )
    mock_provider = mock_get_provider.return_value
    mock_provider.translate_request = AsyncMock(return_value={})
    mock_provider.target_model = "test-model"

    def _msg_body():
        return {
            "model": "claude",
            "max_tokens": 100,
            "stream": True,
            "tools": _CLAUDE_TOOLS,
            "messages": [{"role": "user", "content": "hi"}],
        }

    # 1. Mid-stream error event must NOT notify
    mock_provider.stream = _stream([
        SSEEvent(event="message_start", data={"type": "message_start", "message": {"usage": {"input_tokens": 3}}}),
        SSEEvent(event="error", data={"type": "error", "error": {"type": "api_error", "message": "boom"}}),
    ])
    assert client.post("/v1/messages", json=_msg_body()).status_code == 200
    assert calls == []

    # 2. Premature EOF (no message_stop) must NOT notify
    mock_provider.stream = _stream([
        SSEEvent(event="message_start", data={"type": "message_start", "message": {"usage": {"input_tokens": 3}}}),
        SSEEvent(event="content_block_start", data={"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
        SSEEvent(event="content_block_delta", data={"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "partial..."}}),
    ])
    assert client.post("/v1/messages", json=_msg_body()).status_code == 200
    assert calls == []

    # 3. Thinking-only (no visible text) must NOT notify
    mock_provider.stream = _stream([
        SSEEvent(event="message_start", data={"type": "message_start", "message": {"usage": {"input_tokens": 3}}}),
        SSEEvent(event="content_block_start", data={"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}}),
        SSEEvent(event="content_block_delta", data={"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "hmm"}}),
        SSEEvent(event="content_block_stop", data={"type": "content_block_stop", "index": 0}),
        SSEEvent(event="message_delta", data={"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 2}}),
        SSEEvent(event="message_stop", data={"type": "message_stop"}),
    ])
    assert client.post("/v1/messages", json=_msg_body()).status_code == 200
    assert calls == []

    # 4. pause_turn must NOT notify
    mock_provider.stream = _stream([
        SSEEvent(event="message_start", data={"type": "message_start", "message": {"usage": {"input_tokens": 3}}}),
        SSEEvent(event="content_block_start", data={"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
        SSEEvent(event="content_block_delta", data={"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "pausing"}}),
        SSEEvent(event="content_block_stop", data={"type": "content_block_stop", "index": 0}),
        SSEEvent(event="message_delta", data={"type": "message_delta", "delta": {"stop_reason": "pause_turn"}, "usage": {"output_tokens": 2}}),
        SSEEvent(event="message_stop", data={"type": "message_stop"}),
    ])
    assert client.post("/v1/messages", json=_msg_body()).status_code == 200
    assert calls == []

    # 5. Subagent header on /v1/responses must NOT notify; premature EOF on /v1/responses must NOT notify
    complete_events = [
        SSEEvent(event="message_start", data={"type": "message_start", "message": {"usage": {"input_tokens": 3}}}),
        SSEEvent(event="content_block_start", data={"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
        SSEEvent(event="content_block_delta", data={"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "subagent done"}}),
        SSEEvent(event="content_block_stop", data={"type": "content_block_stop", "index": 0}),
        SSEEvent(event="message_delta", data={"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 2}}),
        SSEEvent(event="message_stop", data={"type": "message_stop"}),
    ]
    mock_provider.stream = _stream(complete_events)
    resp = client.post(
        "/v1/responses",
        json={"model": "gpt-5-codex", "input": "hi", "stream": True, "tools": _CODEX_TOOLS},
        headers={"x-openai-subagent": "thread_spawn"},
    )
    assert resp.status_code == 200
    assert calls == []

    # Premature EOF (missing message_stop) on /v1/responses must NOT notify
    mock_provider.stream = _stream(complete_events[:-1])
    resp = client.post(
        "/v1/responses",
        json={"model": "gpt-5-codex", "input": "hi", "stream": True, "tools": _CODEX_TOOLS},
    )
    assert resp.status_code == 200
    assert calls == []

    # Real completed main turn DOES notify
    mock_provider.stream = _stream(complete_events)
    resp = client.post(
        "/v1/responses",
        json={"model": "gpt-5-codex", "input": "hi", "stream": True, "tools": _CODEX_TOOLS},
    )
    assert resp.status_code == 200
    assert calls == ["codex"]
