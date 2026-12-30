import asyncio
import json
import sys

import pytest

from proxy import testlab_runner as runner
from proxy.testlab_runner import (
    ActiveTurns,
    RunError,
    RunnerConfig,
    TurnState,
    claude_argv,
    claude_stdin,
    codex_argv,
    feed,
    run_cli,
)


def test_claude_argv_never_waits_for_prompts():
    argv = claude_argv(model="opus")
    assert argv[0] == "claude"
    assert "-p" in argv
    assert argv[argv.index("--permission-prompts") + 1] == "none"
    assert argv[argv.index("--permission-mode") + 1] == "dontAsk"
    assert argv[argv.index("--model") + 1] == "opus"


def test_stream_input_flag_is_opt_in():
    plain = claude_argv()
    assert "--input-format" not in plain
    streaming = claude_argv(stream_input=True)
    assert streaming[streaming.index("--input-format") + 1] == "stream-json"


def test_claude_stdin_carries_text_and_images():
    block = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "abc"}}
    line = claude_stdin("mô tả ảnh", [block])
    assert line.endswith("\n")
    payload = json.loads(line)
    assert payload["message"]["content"] == [{"type": "text", "text": "mô tả ảnh"}, block]
    assert json.loads(claude_stdin("", [block]))["message"]["content"] == [block]


def test_codex_argv_flags():
    argv = codex_argv(model="gpt-5.6", workdir="/tmp/proj", image_paths=["/tmp/a.png"])
    assert argv[:2] == ["codex", "exec"]
    assert argv[argv.index("-s") + 1] == "workspace-write"
    assert argv[argv.index("-C") + 1] == "/tmp/proj"
    assert argv[argv.index("-i") + 1] == "/tmp/a.png"
    assert argv[argv.index("-m") + 1] == "gpt-5.6"
    assert 'model_reasoning_effort="high"' in argv


def _feed(events, state=None):
    state = state or TurnState()
    out = []
    for event in events:
        out.extend(feed(event, state))
    return "".join(out), state


def test_feed_text_tool_and_result():
    text, state = _feed([
        {"type": "system", "session_id": "s1"},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Xin chào"}]}},
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "total 2"}]}},
        {"type": "result", "result": "Xong.", "is_error": False, "duration_ms": 10, "num_turns": 1},
    ])
    assert "Xin chào" in text and "Bash" in text and "total 2" in text
    assert state.session_id == "s1"
    assert state.final_text == "Xong."
    assert state.steps == [{"tool": "Bash", "input": '{"command": "ls"}'}]


def test_feed_keeps_all_steps_and_denials():
    blocks = [{"type": "tool_use", "id": f"t{i}", "name": "Bash", "input": {"command": f"c{i}"}} for i in range(35)]
    text, state = _feed([
        {"type": "assistant", "message": {"content": blocks}},
        {"type": "result", "is_error": True, "error": "boom",
         "permission_denials": [{"tool_name": "Bash", "tool_input": {"command": "rm"}}]},
    ])
    assert len(state.steps) == 35
    assert state.is_error is True
    assert "boom" in text
    assert "Blocked by permissions" in text


def test_long_jsonl_line_is_read(tmp_path):
    script = (
        "import json, sys\n"
        "sys.stdout.write(json.dumps({'type': 'result', 'pad': 'a' * 200000}) + '\\n')\n"
        "sys.stdout.flush()\n"
    )

    async def consume():
        events = []
        async for event in run_cli(
            RunnerConfig(turn_timeout_sec=15),
            [sys.executable, "-c", script],
            tmp_path,
            "",
            "chat",
            "a1",
            ActiveTurns(),
        ):
            events.append(event)
        return events

    events = asyncio.run(consume())
    assert len(events) == 1
    assert len(events[0]["pad"]) == 200_000


def test_over_limit_line_raises_run_error(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "MAX_LINE_BYTES", 4096)
    script = "import sys; sys.stdout.write('x' * 20000 + '\\n')"

    async def consume():
        async for _ in run_cli(
            RunnerConfig(turn_timeout_sec=15),
            [sys.executable, "-c", script],
            tmp_path,
            "",
            "chat",
            "a1",
            ActiveTurns(),
        ):
            pass

    with pytest.raises(RunError):
        asyncio.run(consume())
