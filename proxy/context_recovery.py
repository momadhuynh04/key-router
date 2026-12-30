"""Router-level recovery for context-length errors, shared by every provider.

Providers are retried with a progressively shrunk internal request before the error
is surfaced. Streaming can only recover if the upstream fails before any event has
been emitted; providers therefore delay `message_start` until the HTTP status and
the first real chunk are known.
"""

from typing import AsyncIterator

from config.logging import log_warn
from models.anthropic import AnthropicRequest
from models.events import SSEEvent
from proxy.context_shrink import MAX_SHRINK_LEVELS, shrink_request
from proxy.errors import is_context_length_error, upstream_error_text


def _is_context_exception(exc: Exception) -> bool:
    return is_context_length_error(upstream_error_text(exc)) or is_context_length_error(str(exc))


def _next_shrink(request: AnthropicRequest, level: int) -> tuple[bool, int]:
    while level < MAX_SHRINK_LEVELS:
        changed = shrink_request(request, level)
        level += 1
        if changed:
            return True, level
    return False, level


def _log_shrink(request: AnthropicRequest, level: int) -> None:
    log_warn(
        f"[⚠️] Context length exceeded — shrinking request to retry "
        f"(level={level}, model={request.model})"
    )


async def call_with_context_recovery(provider, anthropic_request: AnthropicRequest, call=None):
    """Translate, call, and retry after shrinking on context-length errors.

    Works for non-streaming calls and buffered helpers that return a value.
    """
    level = 0
    while True:
        body = await provider.translate_request(anthropic_request)
        try:
            if call is not None:
                return await call(body)
            return await provider.generate(body)
        except Exception as exc:
            if not _is_context_exception(exc):
                raise
            changed, level = _next_shrink(anthropic_request, level)
            if not changed:
                raise
            _log_shrink(anthropic_request, level)


def _is_context_error_event(event: SSEEvent) -> bool:
    data = event.data if isinstance(event.data, dict) else {}
    if event.event != "error" and data.get("type") != "error":
        return False
    err = data.get("error")
    msg = err.get("message") if isinstance(err, dict) else str(err or data.get("message") or "")
    return is_context_length_error(msg)


async def stream_with_context_recovery(
    provider, anthropic_request: AnthropicRequest, call=None
) -> AsyncIterator[SSEEvent]:
    """Open a stream and recover only if the error arrives before the first event."""
    level = 0
    while True:
        body = await provider.translate_request(anthropic_request)
        events = call(body) if call is not None else provider.stream(body)
        try:
            first = await events.__anext__()
        except StopAsyncIteration:
            return
        except Exception as exc:
            if not _is_context_exception(exc):
                raise
            changed, level = _next_shrink(anthropic_request, level)
            if not changed:
                raise
            _log_shrink(anthropic_request, level)
            continue
        if _is_context_error_event(first):
            changed, level = _next_shrink(anthropic_request, level)
            if changed:
                _log_shrink(anthropic_request, level)
                continue
        yield first
        async for event in events:
            yield event
        return


async def peek_stream(events: AsyncIterator[SSEEvent]) -> AsyncIterator[SSEEvent]:
    """Await the first upstream event before committing HTTP 200 StreamingResponse.

    If the upstream fails immediately (400/401/403/404/422/429/529), the exception
    propagates out of this call so the FastAPI route can return the real HTTP status
    code and JSON error envelope instead of a misleading HTTP 200 SSE stream.
    """
    try:
        first = await events.__anext__()
    except StopAsyncIteration:
        async def _empty() -> AsyncIterator[SSEEvent]:
            if False:
                yield SSEEvent(event="ping", data={})
        return _empty()

    async def _chained() -> AsyncIterator[SSEEvent]:
        yield first
        async for event in events:
            yield event

    return _chained()
