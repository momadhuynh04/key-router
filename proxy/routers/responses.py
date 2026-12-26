import httpx
from fastapi import APIRouter
from fastapi.responses import StreamingResponse
from config.logging import logger, log_error, log_warn
from config.runtime_settings import get_runtime
from config import notifications
from models.openai_compat import ResponsesRequest
from proxy.context_recovery import call_with_context_recovery, stream_with_context_recovery
from proxy.errors import (
    ErrorInfo,
    extract_upstream_error,
    is_context_length_error,
    openai_error,
    responses_failed_sse,
)
from proxy.rate_limit import RateLimitError, rate_limited
from proxy.router import provider_router
from proxy import websearch, image_context, turn_detection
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


def _error_info(exc: Exception) -> ErrorInfo:
    if isinstance(exc, RateLimitError):
        return ErrorInfo(
            status=429,
            message=str(exc),
            code="rate_limit_error",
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
    notifications.notify_agent_done("codex")


def _failed_sse(exc: Exception) -> str:
    info = _error_info(exc)
    log_error(f"[❌] Responses error {info.code or 'api_error'}: {info.message[:2000]}")
    return responses_failed_sse(None, info)


def _http_error(exc: Exception):
    info = _error_info(exc)
    log_error(f"[❌] Responses error {info.code or 'api_error'}: {info.message[:2000]}")
    return openai_error(
        info.status or 500,
        info.message or str(exc),
        code=info.code,
        error_type=info.error_type,
        param=info.param,
    )


@router.post("/v1/responses")
async def handle_responses(request: ResponsesRequest):
    logger.info(f"[🤖] Received Responses API request from Codex for model: {request.model}")
    try:
        anthropic_request = responses_to_anthropic(request)
        notify_ok = turn_detection.should_notify(anthropic_request)
        compaction = turn_detection.is_compaction_request(anthropic_request)
        tool_meta = getattr(anthropic_request, "tool_meta", {}) or {}
        tool_schemas = {
            t.get("name"): (t.get("input_schema") or {})
            for t in (anthropic_request.tools or [])
            if isinstance(t, dict) and t.get("name")
        }
        image_context.prune(anthropic_request)
        passthrough = compaction or get_runtime()["stream_mode"] == "stream"
        if not compaction:
            websearch.enable(
                anthropic_request, always=bool(anthropic_request.tools)
            )
        if tool_schemas:
            logger.info(
                f"[🔧] Codex tools unwrapped: {list(tool_schemas.keys())} "
                f"| web_search={'on' if getattr(anthropic_request, 'web_search', False) else 'off'}"
            )
        attempts = 1 if passthrough else AGENTIC_RETRY_ATTEMPTS
        provider = rate_limited(provider_router.get_provider_for_openai(anthropic_request.model))

        if request.stream and passthrough:
            async def event_generator():
                try:
                    source = (
                        websearch.stream_with_search(provider, anthropic_request)
                        if getattr(anthropic_request, "web_search", False)
                        else stream_with_context_recovery(provider, anthropic_request)
                    )
                    async for line in anthropic_events_to_responses_stream(
                        source,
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
            async def event_generator():
                for attempt in range(attempts):
                    events_buffer = []
                    try:
                        if getattr(anthropic_request, "web_search", False):
                            events_buffer = await call_with_context_recovery(
                                provider,
                                anthropic_request,
                                call=lambda body: websearch.run_stream(
                                    provider, anthropic_request, body
                                ),
                            )
                        else:
                            async for ev in stream_with_context_recovery(provider, anthropic_request):
                                events_buffer.append(ev)
                    except Exception as e:
                        yield _failed_sse(e)
                        return

                    text = stream_text(events_buffer)
                    saw_stop = any(ev.data.get("type") == "message_stop" for ev in events_buffer)
                    premature_cut = not events_buffer or not saw_stop
                    truncated = any(
                        ev.data.get("type") == "message_delta" and ev.data.get("delta", {}).get("stop_reason") == "max_tokens"
                        for ev in events_buffer
                    )
                    empty_with_tools = bool(tool_schemas) and not text.strip() and not has_native_tool_call(events_buffer)
                    narrated = (
                        tool_schemas
                        and not has_native_tool_call(events_buffer)
                        and looks_like_action_narration(text)
                    )
                    garbled = bool(tool_schemas and not has_native_tool_call(events_buffer) and _is_garbled(text))
                    should_retry = (narrated or premature_cut or truncated or empty_with_tools or garbled)
                    if not should_retry or attempt == AGENTIC_RETRY_ATTEMPTS - 1:
                        if premature_cut:
                            log_warn(f"[⚠️] Upstream stream ended prematurely (no message_stop) after {attempt + 1} attempt(s)")
                        if truncated:
                            log_warn(f"[⚠️] Upstream truncated (max_tokens) after {attempt + 1} attempt(s)")
                        logger.info(f"[🔁] Attempt {attempt + 1}/{AGENTIC_RETRY_ATTEMPTS}")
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
                    logger.info(f"[🔁] {reason}, retrying ({attempt + 1}/{AGENTIC_RETRY_ATTEMPTS})")
                    anthropic_request.system = (
                        (anthropic_request.system or "") + "\n\n" + AGENTIC_NUDGE
                    ).strip()

            return StreamingResponse(event_generator(), media_type="text/event-stream")
        else:
            for attempt in range(attempts):
                if getattr(anthropic_request, "web_search", False):
                    response = await call_with_context_recovery(
                        provider,
                        anthropic_request,
                        call=lambda body: websearch.run_generate(
                            provider, anthropic_request, body
                        ),
                    )
                else:
                    response = await call_with_context_recovery(provider, anthropic_request)
                _rt = response_text(response)
                _has_tool = any(b.get("type") == "tool_use" for b in response.content)
                narrated = tool_schemas and not _has_tool and looks_like_action_narration(_rt)
                garbled_ns = bool(tool_schemas and not _has_tool and _is_garbled(_rt))
                truncated = response.stop_reason == "max_tokens"
                should_retry = narrated or truncated or garbled_ns
                if not should_retry or attempt == AGENTIC_RETRY_ATTEMPTS - 1:
                    if truncated:
                        log_warn(f"[⚠️] Codex non-stream truncated (max_tokens)")
                    result = anthropic_response_to_responses_object(
                        response, request.model, tool_schemas, tool_meta=tool_meta
                    )
                    _notify_responses_final(result, notify_ok)
                    return result
                if garbled_ns:
                    reason = "garbled output without tool call"
                else:
                    reason = "truncated (max_tokens)" if truncated else "narrated without tool call"
                logger.info(f"[🔁] Codex {reason}, retrying ({attempt + 1}/{AGENTIC_RETRY_ATTEMPTS})")
                anthropic_request.system = (
                    (anthropic_request.system or "") + "\n\n" + AGENTIC_NUDGE
                ).strip()

    except Exception as e:
        return _http_error(e)
