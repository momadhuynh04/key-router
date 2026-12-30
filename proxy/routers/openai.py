import time
import httpx
from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from config.logging import logger, log_error
from config import notifications
from models.openai_compat import OpenAIRequest
from proxy.context_recovery import (
    call_with_context_recovery,
    peek_stream,
    stream_with_context_recovery,
)
from proxy.errors import ErrorInfo, extract_upstream_error, is_context_length_error, openai_error
from proxy.router import provider_router
from proxy import image_context, turn_detection
from proxy.rate_limit import RateLimitError, rate_limited
from proxy.openai_ingress import (
    openai_chat_to_anthropic,
    anthropic_response_to_openai_chat,
    anthropic_events_to_openai_stream,
    openai_error_line,
)

router = APIRouter()


@router.get("/v1/models")
async def list_v1_models():
    """OpenAI-compatible model listing for Codex and generic OpenAI clients."""
    models = []
    seen = set()
    try:
        from config.client_models import get_client_config

        conf = get_client_config("codex")
        for mid in list(conf.get("selected") or []):
            s = str(mid or "").strip()
            if s and s not in seen:
                seen.add(s)
                models.append(s)
        default_m = str(conf.get("default_model") or "").strip()
        if default_m and default_m not in seen:
            seen.add(default_m)
            models.insert(0, default_m)
    except Exception:
        pass
    now = int(time.time())
    return {
        "object": "list",
        "data": [
            {"id": m, "object": "model", "created": now, "owned_by": "key-router"}
            for m in models
        ],
    }


def _chat_error_info(exc: Exception) -> ErrorInfo:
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
        info.param = "messages"
        info.status = 400
    if isinstance(exc, httpx.HTTPStatusError) and exc.response is not None and info.status == 500:
        info.status = exc.response.status_code
    return info


@router.post("/v1/chat/completions")
async def handle_chat_completions(request: OpenAIRequest, raw_request: Request):
    logger.info(f"[🤖] Received request from OpenAI-compatible client (Codex) for model: {request.model}")
    try:
        anthropic_request = openai_chat_to_anthropic(request)
        notify_ok = turn_detection.should_notify(anthropic_request, headers=raw_request.headers)
        image_context.prune(anthropic_request)
        provider = rate_limited(provider_router.get_provider_for_openai(anthropic_request.model))

        def _notify_openai_final(info: dict) -> None:
            if not notify_ok or info.get("has_tool"):
                return
            if not info.get("saw_stop", True) or not info.get("has_text"):
                return
            if info.get("stop_reason") in ("tool_use", "max_tokens", "pause_turn"):
                return
            if info.get("finish_reason") in ("tool_calls", "length"):
                return
            notifications.notify_agent_done("openai")

        if request.stream:
            upstream_stream = await peek_stream(
                stream_with_context_recovery(provider, anthropic_request)
            )

            async def event_generator():
                try:
                    async for line in anthropic_events_to_openai_stream(
                        upstream_stream,
                        request.model,
                        on_complete=_notify_openai_final,
                    ):
                        yield line
                except Exception as e:
                    info = _chat_error_info(e)
                    log_error(info.message[:2000])
                    yield openai_error_line(
                        info.message,
                        code=info.code,
                        error_type=info.error_type,
                        param=info.param,
                    )
                    yield "data: [DONE]\n\n"

            return StreamingResponse(event_generator(), media_type="text/event-stream")
        else:
            response = await call_with_context_recovery(provider, anthropic_request)
            payload = anthropic_response_to_openai_chat(response, request.model)
            message = (payload.get("choices") or [{}])[0].get("message") or {}
            if (
                notify_ok
                and not message.get("tool_calls")
                and bool(str(message.get("content") or "").strip())
                and response.stop_reason not in ("tool_use", "max_tokens", "pause_turn")
            ):
                notifications.notify_agent_done("openai")
            return payload

    except Exception as e:
        info = _chat_error_info(e)
        log_error(info.message[:2000])
        return openai_error(
            info.status or 500,
            info.message or str(e),
            code=info.code,
            error_type=info.error_type,
            param=info.param,
        )
