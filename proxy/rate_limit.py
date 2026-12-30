import asyncio
import time
from collections import deque
from typing import Any, AsyncIterator, Deque, Dict

from config.logging import logger
from config.runtime_settings import get_runtime
from models.events import SSEEvent

WINDOW_SECONDS = 60.0


class RateLimitError(Exception):
    """Raised when a request waited longer than `rate_limit_max_wait_sec` for a slot."""

    def __init__(self, message: str, rpm: int, waited: float):
        super().__init__(message)
        self.rpm = rpm
        self.waited = waited


_lock: asyncio.Lock | None = None
_lock_loop: asyncio.AbstractEventLoop | None = None
_stamps: Deque[float] = deque()
_last_rpm = 0


def _get_lock() -> asyncio.Lock:
    global _lock, _lock_loop
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if _lock is None or _lock_loop is not loop:
        _lock = asyncio.Lock()
        _lock_loop = loop
    return _lock


def reset() -> None:
    """Drop the sliding window (used by tests and when the limit changes)."""
    global _last_rpm, _lock, _lock_loop
    _stamps.clear()
    _last_rpm = 0
    _lock = None
    _lock_loop = None


async def acquire() -> None:
    """Reserve an upstream call slot, holding the request until the window has room."""
    global _last_rpm
    waited = 0.0
    logged = False
    while True:
        runtime = get_runtime()
        rpm = int(runtime["rate_limit_rpm"])
        max_wait = float(runtime["rate_limit_max_wait_sec"])
        if rpm <= 0:
            return
        lock = _get_lock()
        async with lock:
            if rpm != _last_rpm:
                _stamps.clear()
                _last_rpm = rpm
            now = time.monotonic()
            while _stamps and now - _stamps[0] >= WINDOW_SECONDS:
                _stamps.popleft()
            if len(_stamps) < rpm:
                _stamps.append(now)
                return
            wait = max(0.01, WINDOW_SECONDS - (now - _stamps[0]))
        if waited + wait > max_wait:
            raise RateLimitError(
                f"Rate limit reached ({rpm} requests/minute) and the request waited "
                f"{waited:.0f}s (max {max_wait:.0f}s)",
                rpm=rpm,
                waited=waited,
            )
        if not logged:
            logger.info(f"[⏳] Rate limit {rpm}/min reached — holding request for {wait:.1f}s")
            logged = True
        await asyncio.sleep(wait)
        waited += wait


class RateLimitedProvider:
    """Delegates to the real provider, reserving a rate-limit slot per upstream call.

    Wrapping at the ingress boundary keeps the count honest: agentic retries and the
    retries and any nested provider calls go through `stream` / `generate`.
    """

    def __init__(self, inner: Any):
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def stream(self, request_body: Dict[str, Any]) -> AsyncIterator[SSEEvent]:
        await acquire()
        async for event in self._inner.stream(request_body):
            yield event

    async def generate(self, request_body: Dict[str, Any]) -> Any:
        await acquire()
        return await self._inner.generate(request_body)


def rate_limited(provider: Any) -> RateLimitedProvider:
    if isinstance(provider, RateLimitedProvider):
        return provider
    return RateLimitedProvider(provider)
