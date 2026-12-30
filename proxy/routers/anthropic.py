import asyncio
import httpx
import json
from typing import Optional
from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from config.logging import logger, log_error, log_warn
from config.runtime_settings import get_runtime
from config import notifications
from models.anthropic import AnthropicRequest
from models.events import SSEEvent
from provider.base import is_claude_model
from proxy.rate_limit import RateLimitError, rate_limited
from proxy.router import provider_router
from proxy import image_context, turn_detection
from proxy.context_recovery import (
    call_with_context_recovery,
    peek_stream,
    stream_with_context_recovery,
)
from proxy.errors import anthropic_error, extract_upstream_error, is_context_length_error
from proxy.retry import AGENTIC_RETRY_ATTEMPTS
from proxy.token_estimate import estimate_anthropic_tokens
from proxy.responses_ingress import has_native_tool_call, stream_text, looks_like_action_narration, AGENTIC_NUDGE, _is_garbled

router = APIRouter()


def _short_preview(text: str, n: int = 120) -> str:
    t = text.strip().replace("\n", " ")
    return (t[:n] + "…") if len(t) > n else t


def _anthropic_error_info(exc: Exception) -> tuple[int, str, str]:
    if isinstance(exc, RateLimitError):
        return 429, str(exc), "rate_limit_error"
    info = extract_upstream_error(exc)
    is_ctx = is_context_length_error(info.message) or info.code == "context_length_exceeded"
    if is_ctx:
        info.code = "context_length_exceeded"
        info.error_type = "invalid_request_error"
        info.status = 400
    if isinstance(exc, httpx.HTTPStatusError) and exc.response is not None:
        status = 400 if is_ctx else exc.response.status_code
        message = info.message
        if not message:
            try:
                detail = exc.response.text[:2000]
            except Exception:
                detail = str(exc)
            message = f"Provider API Error {status}: {detail}"
        return status, message[:2000], info.error_type or ("invalid_request_error" if status == 400 else "api_error")
    return info.status or 500, (info.message or str(exc))[:2000], info.error_type or "api_error"


def _anthropic_stream_error(exc: Exception) -> str:
    _, message, error_type = _anthropic_error_info(exc)
    return (
        "event: error\ndata: "
        + json.dumps({
            "type": "error",
            "error": {"type": error_type, "message": message},
        })
        + "\n\n"
    )


def _append_nudge_once(request: AnthropicRequest) -> None:
    if isinstance(request.system, list):
        if any(isinstance(b, dict) and b.get("text") == AGENTIC_NUDGE for b in request.system):
            return
        request.system.append({"type": "text", "text": AGENTIC_NUDGE})
    else:
        existing = request.system or ""
        if AGENTIC_NUDGE in existing:
            return
        request.system = (existing + "\n\n" + AGENTIC_NUDGE).strip()


def _fold_system_messages(request: AnthropicRequest) -> None:
    """Move `role: "system"` entries out of `messages` into the top-level system prompt.

    Claude Code >= 2.1.3xx sends its Environment/context block as a second message
    with `role: "system"`. Anthropic-native upstreams only accept `user`/`assistant`
    and reject it with "Invalid discriminator value ... at messages.N.role"; the
    OpenAI translation would silently drop the text. Folding it into `system` keeps
    the context for every provider.
    """
    if not request.messages:
        return
    system_texts = []
    kept = []
    for message in request.messages:
        if message.role != "system":
            kept.append(message)
            continue
        content = message.content
        if isinstance(content, str):
            if content.strip():
                system_texts.append(content)
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    text = block.get("text") or ""
                    if text.strip():
                        system_texts.append(text)
    request.messages = kept
    if not system_texts:
        return
    extra = "\n\n".join(system_texts)
    if isinstance(request.system, list):
        request.system.append({"type": "text", "text": extra})
    else:
        request.system = ((request.system or "") + "\n\n" + extra).strip()


def _strip_thinking_display(request: AnthropicRequest) -> None:
    """Drop the `thinking.display` beta hint before forwarding.

    Claude Code >= 2.1.3xx sends `thinking: {"type": "adaptive", "display": "updates"}`.
    Anthropic-compatible gateways that do not implement the thinking-display beta reject
    the whole request with `Invalid input at thinking`. The value only controls how the
    thinking summary is rendered, so dropping it lets the upstream use its default.
    """
    thinking = request.thinking
    if thinking is None:
        return
    extra = getattr(thinking, "__pydantic_extra__", None)
    if isinstance(extra, dict):
        extra.pop("display", None)


_DROPPED_BLOCK_TYPES = {"redacted_thinking"}


def _strip_redacted_blocks(events: list[SSEEvent]) -> list[SSEEvent]:
    """Remove `redacted_thinking` blocks from an Anthropic SSE stream, renumbering indices.

    OpenRouter's stealth models answer with opaque `redacted_thinking` blocks on every
    turn. Claude Code's transcript renderer has no branch for them (it prints
    "Unsupported content type: redacted_thinking") and their base64 payloads get echoed
    back in each follow-up request, inflating the context for no benefit. Clients index
    content blocks positionally, so surviving blocks must be renumbered after a drop.
    """
    dropped: set[int] = set()
    out: list[SSEEvent] = []
    for ev in events:
        event_type = ev.data.get("type")
        if event_type == "content_block_start":
            index = ev.data.get("index", 0)
            if ev.data.get("content_block", {}).get("type") in _DROPPED_BLOCK_TYPES:
                dropped.add(index)
                continue
        elif event_type in ("content_block_delta", "content_block_stop"):
            index = ev.data.get("index", 0)
            if index in dropped:
                continue
        else:
            out.append(ev)
            continue
        shift = sum(1 for d in dropped if d < index)
        if shift:
            ev = SSEEvent(event=ev.event, data={**ev.data, "index": index - shift})
        out.append(ev)
    return out


def _drop_redacted_content(content: list) -> list:
    return [block for block in content if block.get("type") not in _DROPPED_BLOCK_TYPES]


def _is_compaction_request(request: AnthropicRequest) -> bool:
    return turn_detection.is_compaction_request(request)


STREAM_KEEPALIVE_SECONDS = 15.0


async def _collect_attempt(provider, anthropic_request, buf: list, state: dict):
    """Collect one upstream attempt into `buf`, yielding SSE pings while it runs.

    The proxy buffers a turn so it can retry, which means the client sees zero bytes
    until generation finishes. Claude Code aborts a silent stream after a few minutes
    ("[Stall] stream_idle_partial"), so slow turns need a heartbeat to stay alive.
    """
    queue: asyncio.Queue = asyncio.Queue()

    async def _produce():
        try:
            async for event in stream_with_context_recovery(provider, anthropic_request):
                await queue.put(("event", event))
        except Exception as exc:
            await queue.put(("error", exc))
        finally:
            await queue.put(("done", None))

    task = asyncio.create_task(_produce())
    try:
        while True:
            try:
                kind, item = await asyncio.wait_for(queue.get(), STREAM_KEEPALIVE_SECONDS)
            except asyncio.TimeoutError:
                yield 'event: ping\ndata: {"type": "ping"}\n\n'
                continue
            if kind == "event":
                buf.append(item)
                if (
                    item.data.get("type") == "message_delta"
                    and item.data.get("delta", {}).get("stop_reason") == "max_tokens"
                ):
                    state["truncated"] = True
            elif kind == "error":
                raise item
            else:
                return
    finally:
        if not task.done():
            task.cancel()


async def _await_with_pings(coro, holder: dict):
    """Await a buffered coroutine, yielding SSE pings so the client keeps the stream."""
    task = asyncio.create_task(coro)
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=STREAM_KEEPALIVE_SECONDS)
            if done:
                holder["value"] = task.result()
                return
            yield 'event: ping\ndata: {"type": "ping"}\n\n'
    finally:
        if not task.done():
            task.cancel()


async def _forward_stream(
    events,
    tracker: Optional[dict] = None,
    *,
    strip_redacted: bool = True,
):
    """Forward an upstream stream chunk by chunk, optionally dropping redacted_thinking blocks."""
    dropped: set[int] = set()
    async for event in events:
        data = event.data
        event_type = data.get("type")
        if tracker is not None:
            if event_type == "content_block_start":
                cb = data.get("content_block") or {}
                cb_type = cb.get("type")
                if cb_type in ("tool_use", "server_tool_use"):
                    tracker["has_tool"] = True
                elif cb_type == "text" and str(cb.get("text") or "").strip():
                    tracker["has_text"] = True
            elif event_type == "content_block_delta":
                delta = data.get("delta") or {}
                if delta.get("type") == "text_delta" and str(delta.get("text") or "").strip():
                    tracker["has_text"] = True
            elif event_type == "message_delta":
                stop_reason = data.get("delta", {}).get("stop_reason")
                if stop_reason:
                    tracker["stop_reason"] = stop_reason
            elif event_type == "error":
                tracker["has_error"] = True
            elif event_type == "message_stop":
                tracker["saw_stop"] = True
        if strip_redacted:
            if event_type == "content_block_start":
                index = data.get("index", 0)
                if data.get("content_block", {}).get("type") in _DROPPED_BLOCK_TYPES:
                    dropped.add(index)
                    continue
            elif event_type in ("content_block_delta", "content_block_stop"):
                index = data.get("index", 0)
                if index in dropped:
                    continue
            if dropped and event_type in ("content_block_start", "content_block_delta", "content_block_stop"):
                shift = sum(1 for d in dropped if d < data.get("index", 0))
                if shift:
                    event = SSEEvent(event=event.event, data={**data, "index": data.get("index", 0) - shift})
        yield event.format()


def _bump_max_tokens(anthropic_req: AnthropicRequest, base_max: Optional[int]) -> int:
    cur = getattr(anthropic_req, "_retry_max_tokens", None) or base_max or 4096
    nxt = cur * 2
    if nxt <= cur:
        nxt = cur + 2048
    nxt = min(nxt, 64000)
    if nxt < cur:
        nxt = cur
    anthropic_req._retry_max_tokens = nxt  # type: ignore
    return nxt


@router.post("/v1/messages")
async def handle_messages(request: AnthropicRequest, raw_request: Request):
    logger.info(f"[🚀] Received request from Claude Code for model: {request.model} (tools={len(request.tools or [])} max_tokens={request.max_tokens} stream={request.stream})")
    beta_header = raw_request.headers.get("anthropic-beta")
    if beta_header:
        request._anthropic_beta = beta_header  # type: ignore
    _fold_system_messages(request)
    _strip_thinking_display(request)
    image_context.prune(request)
    compaction = turn_detection.is_compaction_request(request, headers=raw_request.headers)
    notify_ok = turn_detection.should_notify(request, headers=raw_request.headers)
    stream_mode = get_runtime()["stream_mode"]
    passthrough = compaction or stream_mode == "stream"
    try:
        provider = rate_limited(provider_router.get_provider_for_anthropic(request.model))
        target_model = str(getattr(provider, "target_model", "") or "")
        strip_redacted = not is_claude_model(target_model)
        anthropic_req = request
        tool_choice_none = isinstance(anthropic_req.tool_choice, dict) and anthropic_req.tool_choice.get("type") == "none"
        is_agentic = (
            bool(anthropic_req.tools)
            and not passthrough
            and not tool_choice_none
            and turn_detection.has_agent_tools(anthropic_req)
        )
        if compaction:
            logger.info("[📄] Compaction/summarize request — streaming through without agentic retry")
        elif passthrough:
            logger.info("[⚡] stream_mode=stream — passing the upstream stream through without retry")

        def _is_empty_or_narration(text: str, has_tool_use: bool) -> bool:
            if has_tool_use:
                return False
            if not text or not text.strip():
                return True
            return looks_like_action_narration(text)

        if request.stream:
            if passthrough:
                # Peek the first event before committing HTTP 200 so immediate upstream
                # 4xx/429/529 failures return real HTTP status codes to Claude Code.
                upstream_stream = await peek_stream(
                    stream_with_context_recovery(provider, anthropic_req)
                )

                async def passthrough_generator():
                    tracker: dict = {
                        "has_tool": False,
                        "has_text": False,
                        "has_error": False,
                        "saw_stop": False,
                        "stop_reason": None,
                    }
                    succeeded = False
                    try:
                        async for chunk in _forward_stream(
                            upstream_stream,
                            tracker,
                            strip_redacted=strip_redacted,
                        ):
                            yield chunk
                        succeeded = True
                    except Exception as e:
                        log_error(_anthropic_error_info(e)[1])
                        yield _anthropic_stream_error(e)
                    if (
                        succeeded
                        and notify_ok
                        and not compaction
                        and not tracker["has_tool"]
                        and not tracker["has_error"]
                        and tracker["saw_stop"]
                        and tracker["has_text"]
                        and tracker["stop_reason"] not in ("tool_use", "max_tokens", "pause_turn")
                    ):
                        notifications.notify_agent_done("claude-code")

                return StreamingResponse(passthrough_generator(), media_type="text/event-stream")

            async def event_generator():
                nonlocal anthropic_req
                base_max = anthropic_req.max_tokens
                for attempt in range(AGENTIC_RETRY_ATTEMPTS):
                    buf: list = []
                    truncated = False
                    try:
                        state = {"truncated": False}
                        async for chunk in _collect_attempt(
                            provider, anthropic_req, buf, state
                        ):
                            yield chunk
                        truncated = state["truncated"]
                    except Exception as e:
                        log_error(_anthropic_error_info(e)[1])
                        yield _anthropic_stream_error(e)
                        return

                    if strip_redacted:
                        buf = _strip_redacted_blocks(buf)
                    has_error_ev = any(ev.data.get("type") == "error" for ev in buf)
                    saw_stop = any(ev.data.get("type") == "message_stop" for ev in buf)
                    premature = (not buf or not saw_stop) and not has_error_ev
                    has_tool = has_native_tool_call(buf)
                    text = stream_text(buf)
                    final_stop_reason = None
                    for ev in buf:
                        if ev.data.get("type") == "message_delta":
                            sr = (ev.data.get("delta") or {}).get("stop_reason")
                            if sr:
                                final_stop_reason = sr
                    garbled = not has_tool and _is_garbled(text)
                    should_retry = is_agentic and not has_error_ev and (
                        (not has_tool and (premature or truncated or _is_empty_or_narration(text, has_tool) or garbled))
                        or truncated
                        or garbled
                    )
                    if not should_retry or attempt == AGENTIC_RETRY_ATTEMPTS - 1:
                        if premature:
                            log_warn(f"[⚠️] Claude Code stream premature cut (no message_stop) attempt {attempt+1} text_preview={_short_preview(text)!r} has_tool={has_tool}")
                        if truncated:
                            log_warn(f"[⚠️] Claude Code stream truncated (max_tokens) attempt {attempt+1} text_preview={_short_preview(text)!r}")
                        elif not premature and not has_tool and text:
                            logger.info(f"[📝] Claude Code stop={_short_preview(text)!r} (no tool, will NOT retry)")
                        for ev in buf:
                            yield ev.format()
                        if (
                            notify_ok
                            and not compaction
                            and not has_tool
                            and not truncated
                            and not premature
                            and not has_error_ev
                            and bool(text.strip())
                            and final_stop_reason not in ("tool_use", "max_tokens", "pause_turn")
                        ):
                            notifications.notify_agent_done("claude-code")
                        return
                    if garbled:
                        reason = "garbled without tool call"
                    else:
                        reason = "premature cut" if premature else ("truncated" if truncated else "empty/narration without tool call")
                    if truncated:
                        nxt = _bump_max_tokens(anthropic_req, base_max)
                        logger.info(f"[🔁] Claude Code truncated → bumping max_tokens to {nxt} before retry {attempt+2}/{AGENTIC_RETRY_ATTEMPTS}")
                    logger.info(f"[🔁] Claude Code {reason}, retrying {attempt+1}/{AGENTIC_RETRY_ATTEMPTS} text_preview={_short_preview(text)!r}")
                    _append_nudge_once(anthropic_req)

            return StreamingResponse(event_generator(), media_type="text/event-stream")
        else:
            from proxy.responses_ingress import response_text
            base_max_ns = anthropic_req.max_tokens
            for attempt in range(AGENTIC_RETRY_ATTEMPTS):
                response = await call_with_context_recovery(provider, anthropic_req)
                has_tool = any(b.get("type") == "tool_use" for b in response.content)
                text = response_text(response)
                truncated = response.stop_reason == "max_tokens"
                garbled_ns = not has_tool and _is_garbled(text)
                should_retry = is_agentic and (
                    (not has_tool and (truncated or _is_empty_or_narration(text, has_tool) or garbled_ns)) or truncated or garbled_ns
                )
                if not should_retry or attempt == AGENTIC_RETRY_ATTEMPTS - 1:
                    if truncated:
                        log_warn(f"[⚠️] Claude Code non-stream truncated (max_tokens) — surfacing to client text_preview={_short_preview(text)!r}")
                    elif not has_tool and text and is_agentic:
                        logger.info(f"[📝] Claude Code stop (no tool) sr={response.stop_reason} text_preview={_short_preview(text)!r}")
                    payload = response.model_dump(exclude_none=True)
                    if strip_redacted:
                        payload["content"] = _drop_redacted_content(payload.get("content", []))
                    if not payload["content"]:
                        payload["content"] = [{"type": "text", "text": ""}]
                    if (
                        notify_ok
                        and not compaction
                        and not has_tool
                        and not truncated
                        and bool(text.strip())
                        and response.stop_reason not in ("tool_use", "max_tokens", "pause_turn")
                    ):
                        notifications.notify_agent_done("claude-code")
                    return payload
                if truncated:
                    nxt = _bump_max_tokens(anthropic_req, base_max_ns)
                    logger.info(f"[🔁] Claude Code truncated non-stream → bumping max_tokens to {nxt}")
                if garbled_ns:
                    reason = "garbled without tool call"
                else:
                    reason = "truncated" if truncated else "empty/narration"
                logger.info(f"[🔁] Claude Code {reason} without tool call, retrying {attempt+1}/{AGENTIC_RETRY_ATTEMPTS} text_preview={_short_preview(text)!r}")
                _append_nudge_once(anthropic_req)

    except Exception as e:
        status, message, error_type = _anthropic_error_info(e)
        log_error(message)
        return anthropic_error(status, message, error_type)


@router.post("/v1/messages/count_tokens")
@router.post("/v1/messages/count_tokens/")
async def count_tokens(request: Request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    if not body.get("messages") and not body.get("system") and not body.get("tools"):
        return {"input_tokens": 100}
    try:
        req_obj = AnthropicRequest.model_validate({
            "model": body.get("model") or "unknown",
            "messages": body.get("messages") or [],
            "system": body.get("system"),
            "tools": body.get("tools"),
        })
        token_count = estimate_anthropic_tokens(req_obj)
    except Exception:
        token_count = max(1, len(json.dumps(body, ensure_ascii=False)) // 4)
    return {"input_tokens": max(1, int(token_count))}
