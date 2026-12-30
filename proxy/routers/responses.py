import asyncio
import httpx
from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from config.logging import logger, log_error, log_warn
from config.runtime_settings import get_runtime
from config import notifications
from models.openai_compat import ResponsesRequest
from proxy.context_recovery import (
    call_with_context_recovery,
    peek_stream,
    stream_with_context_recovery,
)
from proxy.errors import (
    ErrorInfo,
    extract_upstream_error,
    is_context_length_error,
    openai_error,
    responses_failed_sse,
)
from proxy.rate_limit import RateLimitError, rate_limited
from proxy.router import provider_router
from proxy import image_context, turn_detection
from proxy.responses_ingress import (
    responses_to_anthropic,
    anthropic_response_to_responses_object,
    anthropic_events_to_responses_stream,
    has_native_tool_call,
    stream_text,
    stream_events,
    response_text,
    looks_like_action_narration,
    AGENTIC_NUDGE,
    _is_garbled,
)
from proxy.retry import AGENTIC_RETRY_ATTEMPTS

router = APIRouter()
STREAM_KEEPALIVE_SECONDS = 15.0


def _error_info(exc: Exception) -> ErrorInfo:
    if isinstance(exc, RateLimitError):
        return ErrorInfo(
            status=429,
            message=str(exc),
            code="rate_limit_exceeded",
            error_type="rate_limit_error",
        )
    info = extract_upstream_error(exc)
    if is_context_length_error(info.message) or info.code == "context_length_exceeded":
        info.code = "context_length_exceeded"
        info.error_type = "invalid_request_error"
        info.param = "input"
        info.status = 400
    if isinstance(exc, httpx.HTTPStatusError) and exc.response is not None and info.status == 500:
        info.status = exc.response.status_code
    return info


def _notify_responses_final(final: dict, enabled: bool = True) -> None:
    if not enabled:
        return
    if not isinstance(final, dict) or final.get("status") != "completed":
        return
    items = final.get("output") or []
    if any(
        isinstance(item, dict) and (
            item.get("type") in ("function_call", "custom_tool_call")
            or str(item.get("type", "")).endswith("_call")
        )
        for item in items
    ):
        return
    has_final_text = False
    for item in items:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        if item.get("phase") == "commentary":
            continue
        for part in item.get("content") or []:
            if isinstance(part, dict) and str(part.get("text") or "").strip():
                has_final_text = True
                break
        if has_final_text:
            break
    if not has_final_text:
        return
    notifications.notify_agent_done("codex")


def _failed_sse(exc: Exception) -> str:
    info = _error_info(exc)
    log_error(f"[❌] Responses error {info.code or 'server_error'}: {info.message[:2000]}")
    return responses_failed_sse(None, info, sequence_number=0)


def _http_error(exc: Exception):
    info = _error_info(exc)
    log_error(f"[❌] Responses error {info.code or 'server_error'}: {info.message[:2000]}")
    return openai_error(
        info.status or 500,
        info.message or str(exc),
        code=info.code,
        error_type=info.error_type,
        param=info.param,
    )


def _append_nudge_once(anthropic_request) -> None:
    existing = anthropic_request.system or ""
    if AGENTIC_NUDGE in existing:
        return
    anthropic_request.system = (existing + "\n\n" + AGENTIC_NUDGE).strip()


def _bump_max_tokens(anthropic_request, base_max) -> int:
    cur = getattr(anthropic_request, "_retry_max_tokens", None) or base_max or 8192
    nxt = cur * 2
    if nxt <= cur:
        nxt = cur + 4096
    nxt = min(nxt, 64000)
    if nxt < cur:
        nxt = cur
    anthropic_request._retry_max_tokens = nxt  # type: ignore
    return nxt


async def _collect_with_keepalive(provider, anthropic_request, events_buffer: list):
    """Collect upstream events while emitting SSE comment heartbeats every 15s."""
    queue: asyncio.Queue = asyncio.Queue()

    async def _produce():
        try:
            async for ev in stream_with_context_recovery(provider, anthropic_request):
                await queue.put(("event", ev))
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
                yield ": keepalive\n\n"
                continue
            if kind == "event":
                events_buffer.append(item)
            elif kind == "error":
                raise item
            else:
                return
    finally:
        if not task.done():
            task.cancel()


@router.post("/v1/responses")
async def handle_responses(request: ResponsesRequest, raw_request: Request):
    logger.info(f"[🤖] Received Responses API request from Codex for model: {request.model}")
    try:
        anthropic_request = responses_to_anthropic(request)
        notify_ok = turn_detection.should_notify(anthropic_request, headers=raw_request.headers)
        compaction = turn_detection.is_compaction_request(anthropic_request, headers=raw_request.headers)
        tool_meta = getattr(anthropic_request, "tool_meta", {}) or {}
        tool_schemas = {
            t.get("name"): (t.get("input_schema") or {})
            for t in (anthropic_request.tools or [])
            if isinstance(t, dict) and t.get("name")
        }
        image_context.prune(anthropic_request)
        passthrough = compaction or get_runtime()["stream_mode"] == "stream"
        if tool_schemas:
            logger.info(
                f"[🔧] Codex tools unwrapped: {list(tool_schemas.keys())}"
            )
        attempts = 1 if passthrough else AGENTIC_RETRY_ATTEMPTS
        provider = rate_limited(provider_router.get_provider_for_openai(anthropic_request.model))

        if request.stream and passthrough:
            # Peek the first upstream event BEFORE returning HTTP 200 SSE so permanent
            # 4xx/429 upstream errors return real HTTP status codes (stopping Codex from
            # treating them as transient stream disconnects and retrying 5x).
            upstream_stream = await peek_stream(
                stream_with_context_recovery(provider, anthropic_request)
            )

            async def event_generator():
                try:
                    async for line in anthropic_events_to_responses_stream(
                        upstream_stream,
                        request.model,
                        tool_schemas,
                        tool_meta=tool_meta,
                        on_complete=lambda final: _notify_responses_final(final, notify_ok),
                    ):
                        yield line
                except Exception as e:
                    yield _failed_sse(e)

            return StreamingResponse(event_generator(), media_type="text/event-stream")

        if request.stream:
            base_max = anthropic_request.max_tokens

            async def event_generator():
                for attempt in range(attempts):
                    events_buffer = []
                    try:
                        async for keepalive in _collect_with_keepalive(
                            provider, anthropic_request, events_buffer
                        ):
                            yield keepalive
                    except Exception as e:
                        yield _failed_sse(e)
                        return

                    text = stream_text(events_buffer)
                    has_error_ev = any(ev.data.get("type") == "error" for ev in events_buffer)
                    saw_stop = any(ev.data.get("type") == "message_stop" for ev in events_buffer)
                    premature_cut = (not events_buffer or not saw_stop) and not has_error_ev
                    truncated = any(
                        ev.data.get("type") == "message_delta" and ev.data.get("delta", {}).get("stop_reason") == "max_tokens"
                        for ev in events_buffer
                    )
                    empty_with_tools = bool(tool_schemas) and not text.strip() and not has_native_tool_call(events_buffer)
                    narrated = (
                        bool(tool_schemas)
                        and not has_native_tool_call(events_buffer)
                        and looks_like_action_narration(text)
                    )
                    garbled = bool(tool_schemas and not has_native_tool_call(events_buffer) and _is_garbled(text))
                    should_retry = not has_error_ev and (
                        narrated or premature_cut or truncated or empty_with_tools or garbled
                    )
                    if not should_retry or attempt == attempts - 1:
                        if premature_cut:
                            log_warn(f"[⚠️] Upstream stream ended prematurely (no message_stop) after {attempt + 1} attempt(s)")
                        if truncated:
                            log_warn(f"[⚠️] Upstream truncated (max_tokens) after {attempt + 1} attempt(s)")
                        logger.info(f"[🔁] Attempt {attempt + 1}/{attempts}")
                        async for line in anthropic_events_to_responses_stream(
                            stream_events(events_buffer), request.model, tool_schemas,
                            tool_meta=tool_meta,
                            on_complete=lambda final: _notify_responses_final(final, notify_ok),
                        ):
                            yield line
                        return
                    if garbled:
                        reason = "garbled output without tool call"
                    elif truncated:
                        reason = "truncated (max_tokens)"
                    elif premature_cut:
                        reason = "premature stream cut"
                    else:
                        reason = "narration without tool call"
                    if truncated:
                        nxt = _bump_max_tokens(anthropic_request, base_max)
                        logger.info(f"[🔁] Codex truncated → bumping max_tokens to {nxt}")
                    logger.info(f"[🔁] {reason}, retrying ({attempt + 1}/{attempts})")
                    _append_nudge_once(anthropic_request)

            return StreamingResponse(event_generator(), media_type="text/event-stream")
        else:
            base_max_ns = anthropic_request.max_tokens
            for attempt in range(attempts):
                response = await call_with_context_recovery(provider, anthropic_request)
                _rt = response_text(response)
                _has_tool = any(b.get("type") == "tool_use" for b in response.content)
                empty_with_tools = bool(tool_schemas) and not _rt.strip() and not _has_tool
                narrated = bool(tool_schemas) and not _has_tool and looks_like_action_narration(_rt)
                garbled_ns = bool(tool_schemas and not _has_tool and _is_garbled(_rt))
                truncated = response.stop_reason == "max_tokens"
                should_retry = narrated or truncated or garbled_ns or empty_with_tools
                if not should_retry or attempt == attempts - 1:
                    if truncated:
                        log_warn("[⚠️] Codex non-stream truncated (max_tokens)")
                    result = anthropic_response_to_responses_object(
                        response, request.model, tool_schemas, tool_meta=tool_meta
                    )
                    _notify_responses_final(result, notify_ok)
                    return result
                if garbled_ns:
                    reason = "garbled output without tool call"
                elif truncated:
                    reason = "truncated (max_tokens)"
                elif empty_with_tools:
                    reason = "empty output without tool call"
                else:
                    reason = "narrated without tool call"
                if truncated:
                    nxt = _bump_max_tokens(anthropic_request, base_max_ns)
                    logger.info(f"[🔁] Codex non-stream truncated → bumping max_tokens to {nxt}")
                logger.info(f"[🔁] Codex {reason}, retrying ({attempt + 1}/{attempts})")
                _append_nudge_once(anthropic_request)

    except Exception as e:
        return _http_error(e)
