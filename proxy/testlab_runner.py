"""Headless CLI runner and Claude JSONL parser used by the Test lab.

Extracted from the retired agent bridge so process-group cleanup, timeouts and
CLI flags stay in one place without keeping the bridge service around.
"""
from __future__ import annotations

import asyncio
import json
import os
import signal
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Deque, Dict, List, Optional, Set

from proxy.process_utils import kill_tree

STDERR_LINES = 40
KILL_GRACE_SEC = 5.0
MAX_LINE_BYTES = 64 * 1024 * 1024

MAX_TOOL_PREVIEW = 200
MAX_RESULT_PREVIEW = 160
MAX_DENIALS = 5
MAX_STEP_INPUT = 160

TESTLAB_CLAUDE_ALLOWED_TOOLS = ["Bash", "Read", "Write", "Edit", "Glob", "Grep"]


class TurnTimeout(RuntimeError):
    pass


class RunError(RuntimeError):
    pass


@dataclass
class RunnerConfig:
    key_router_url: str = "http://127.0.0.1:8082"
    turn_timeout_sec: int = 1800


def proxy_env(cfg: RunnerConfig) -> Dict[str, str]:
    env = os.environ.copy()
    base = cfg.key_router_url.rstrip("/")
    env["ANTHROPIC_BASE_URL"] = base
    env["ANTHROPIC_API_KEY"] = "key-router"
    env["OPENAI_BASE_URL"] = f"{base}/v1"
    env["KEY_ROUTER_API_KEY"] = "key-router"
    return env


# ------------------------------------------------------------------ CLI argv

# Test lab runs headless with auto-denied permission prompts; never wait for a human.
CLAUDE_TESTLAB_PERMISSION = ["--permission-mode", "dontAsk"]
CODEX_TESTLAB_PERMISSION = ["-s", "workspace-write"]


def claude_argv(model: str = "", stream_input: bool = False) -> List[str]:
    argv = [
        "claude",
        "-p",
        "--output-format", "stream-json",
        "--verbose",
        "--permission-prompts", "none",
    ]
    if stream_input:
        argv += ["--input-format", "stream-json"]
    argv += CLAUDE_TESTLAB_PERMISSION
    argv += ["--effort", "high"]
    if model:
        argv += ["--model", model]
    argv += ["--allowedTools", *TESTLAB_CLAUDE_ALLOWED_TOOLS]
    return argv


def codex_argv(
    model: str = "",
    workdir: Path | str | None = None,
    image_paths: Optional[List[str]] = None,
) -> List[str]:
    argv = ["codex", "exec"]
    argv += CODEX_TESTLAB_PERMISSION
    argv += ["--json", "--skip-git-repo-check"]
    if workdir is not None:
        argv += ["-C", str(workdir)]
    for image in image_paths or []:
        argv += ["-i", image]
    if model:
        argv += ["-m", model]
    argv += ["-c", 'model_reasoning_effort="high"']
    return argv


def build_invocation(
    cli: str,
    model: str,
    workdir: Path,
    stream_input: bool = False,
    image_paths: Optional[List[str]] = None,
) -> tuple[List[str], Path]:
    if cli == "claude":
        return claude_argv(model=model, stream_input=stream_input), workdir
    return codex_argv(model=model, workdir=workdir, image_paths=image_paths), workdir


def claude_stdin(prompt: str, images: List[Dict[str, Any]]) -> str:
    """One stream-json input line carrying text and image blocks."""
    content: List[Dict[str, Any]] = []
    if prompt:
        content.append({"type": "text", "text": prompt})
    content.extend(images)
    return json.dumps(
        {"type": "user", "message": {"role": "user", "content": content}},
        ensure_ascii=False,
    ) + "\n"


# --------------------------------------------------------------- process run

@dataclass
class RunningTurn:
    chat_key: str
    pid: int
    agent_id: str
    started: float = field(default_factory=time.time)
    process: Optional[asyncio.subprocess.Process] = None

    def kill(self, sig: int = signal.SIGTERM) -> None:
        kill_tree(self.pid, sig)
        if self.process is not None:
            try:
                self.process.kill()
            except (ProcessLookupError, OSError):
                pass


class ActiveTurns:
    def __init__(self) -> None:
        self._turns: Dict[str, RunningTurn] = {}

    def add(self, turn: RunningTurn) -> None:
        self._turns[turn.chat_key] = turn

    def remove(self, chat_key: str) -> None:
        self._turns.pop(chat_key, None)

    def get(self, chat_key: str) -> Optional[RunningTurn]:
        return self._turns.get(chat_key)

    def kill(self, chat_key: str) -> bool:
        turn = self._turns.get(chat_key)
        if turn is None:
            return False
        turn.kill()
        return True

    def all(self) -> Dict[str, RunningTurn]:
        return dict(self._turns)


async def _drain(stream: Optional[asyncio.StreamReader], sink: Deque[str]) -> None:
    if stream is None:
        return
    try:
        while True:
            line = await stream.readline()
            if not line:
                break
            sink.append(line.decode("utf-8", "replace").rstrip())
    except (asyncio.CancelledError, OSError, ValueError):
        pass


async def run_cli(
    cfg: RunnerConfig,
    argv: List[str],
    cwd: Path,
    prompt: str,
    chat_key: str,
    agent_id: str,
    turns: ActiveTurns,
) -> AsyncIterator[Dict[str, Any]]:
    """Spawn the CLI and yield each JSON event. Always cleans up the process tree."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(cwd),
            env=proxy_env(cfg),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
            limit=MAX_LINE_BYTES,
        )
    except FileNotFoundError as e:
        raise RunError(f"CLI {argv[0]!r} not found in PATH") from e

    turn = RunningTurn(chat_key=chat_key, pid=proc.pid, agent_id=agent_id, process=proc)
    turns.add(turn)
    err_sink: Deque[str] = deque(maxlen=STDERR_LINES)
    err_task = asyncio.create_task(_drain(proc.stderr, err_sink))
    loop = asyncio.get_running_loop()
    deadline = loop.time() + cfg.turn_timeout_sec
    timed_out = False

    try:
        try:
            proc.stdin.write(prompt.encode("utf-8"))
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            try:
                proc.stdin.close()
            except (BrokenPipeError, OSError):
                pass

        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                timed_out = True
                raise TurnTimeout(f"Turn exceeded {cfg.turn_timeout_sec}s and was stopped")
            try:
                line = await asyncio.wait_for(proc.stdout.readline(), remaining)
            except asyncio.TimeoutError as e:
                timed_out = True
                raise TurnTimeout(f"Turn exceeded {cfg.turn_timeout_sec}s and was stopped") from e
            except ValueError as e:
                raise RunError(
                    f"CLI emitted a line larger than {MAX_LINE_BYTES // (1024 * 1024)} MiB"
                ) from e
            if not line:
                break
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line.decode("utf-8", "replace"))
            except json.JSONDecodeError:
                continue

        await proc.wait()
        if proc.returncode and not timed_out:
            detail = "\n".join(err_sink)[-800:]
            raise RunError(
                f"{argv[0]} exited with code {proc.returncode}"
                + (f": {detail}" if detail else "")
            )
    finally:
        turns.remove(chat_key)
        if proc.returncode is None:
            kill_tree(proc.pid, signal.SIGTERM)
            try:
                await asyncio.wait_for(proc.wait(), KILL_GRACE_SEC)
            except asyncio.TimeoutError:
                kill_tree(proc.pid, signal.SIGKILL)
                try:
                    await asyncio.wait_for(proc.wait(), KILL_GRACE_SEC)
                except asyncio.TimeoutError:
                    pass
        if not err_task.done():
            err_task.cancel()
        try:
            await err_task
        except (asyncio.CancelledError, Exception):
            pass


TURNS = ActiveTurns()


# ------------------------------------------------------- Claude JSONL parse

def _clip(value: Any, limit: int) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    text = " ".join(str(text).split())
    return text[:limit] + "…" if len(text) > limit else text


@dataclass
class TurnState:
    session_id: Optional[str] = None
    emitted: bool = False
    final_text: str = ""
    denials: List[dict] = field(default_factory=list)
    is_error: bool = False
    error_text: str = ""
    cost_usd: Optional[float] = None
    duration_ms: Optional[int] = None
    num_turns: Optional[int] = None
    steps: List[dict] = field(default_factory=list)
    tool_ids: Set[str] = field(default_factory=set)


def feed(event: Dict[str, Any], state: TurnState) -> List[str]:
    etype = event.get("type")
    sid = event.get("session_id")
    if sid:
        state.session_id = sid
    if etype == "assistant":
        return _feed_assistant(event, state)
    if etype == "user":
        return _feed_user(event, state)
    if etype == "result":
        return _feed_result(event, state)
    return []


def _feed_assistant(event: Dict[str, Any], state: TurnState) -> List[str]:
    out: List[str] = []
    message = event.get("message") or {}
    for block in message.get("content") or []:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            text = block.get("text") or ""
            if text:
                state.emitted = True
                out.append(text)
        elif btype == "tool_use":
            name = block.get("name") or "tool"
            tool_id = block.get("id")
            if tool_id:
                state.tool_ids.add(str(tool_id))
            state.steps.append({
                "tool": name,
                "input": _clip(block.get("input"), MAX_STEP_INPUT),
            })
            out.append(f"\n\n**▸ {name}** `{_clip(block.get('input'), MAX_TOOL_PREVIEW)}`\n\n")
    return out


def _feed_user(event: Dict[str, Any], state: TurnState) -> List[str]:
    out: List[str] = []
    message = event.get("message") or {}
    for block in message.get("content") or []:
        if not isinstance(block, dict) or block.get("type") != "tool_result":
            continue
        content = block.get("content")
        if isinstance(content, list):
            content = "\n".join(
                c.get("text", "") for c in content if isinstance(c, dict)
            )
        preview = _clip(content, MAX_RESULT_PREVIEW)
        if preview:
            out.append(f"> ↩ {preview}\n\n")
    return out


def _feed_result(event: Dict[str, Any], state: TurnState) -> List[str]:
    out: List[str] = []
    state.is_error = bool(event.get("is_error"))
    state.denials = event.get("permission_denials") or []
    state.cost_usd = event.get("total_cost_usd")
    state.duration_ms = event.get("duration_ms")
    state.num_turns = event.get("num_turns")
    state.final_text = event.get("result") or ""
    state.error_text = event.get("error") or ""

    if state.is_error:
        msg = state.error_text or state.final_text or "the agent returned an error"
        state.emitted = True
        out.append(f"⚠️ **Error:** {_clip(msg, 300)}")
    elif not state.emitted and state.final_text:
        state.emitted = True
        out.append(state.final_text)

    if state.denials:
        items = []
        for d in state.denials[:MAX_DENIALS]:
            if not isinstance(d, dict):
                continue
            name = d.get("tool_name") or "?"
            items.append(f"`{name}` {_clip(d.get('tool_input') or '', 80)}")
        out.append("\n\n⛔ **Blocked by permissions:** " + "; ".join(items))
    return out
