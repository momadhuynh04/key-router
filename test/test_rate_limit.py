import asyncio

import pytest

from proxy import rate_limit


class Clock:
    def __init__(self, start: float = 1000.0):
        self.now = start

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture(autouse=True)
def clean_window():
    rate_limit.reset()
    yield
    rate_limit.reset()


def _settings(monkeypatch, rpm: int, max_wait: int = 120, holder: dict | None = None):
    state = holder if holder is not None else {"rpm": rpm, "max_wait": max_wait}
    monkeypatch.setattr(
        rate_limit,
        "get_runtime",
        lambda: {
            "stream_mode": "retry",
            "rate_limit_rpm": state["rpm"],
            "rate_limit_max_wait_sec": state["max_wait"],
        },
    )
    return state


def _clock(monkeypatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(rate_limit.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(rate_limit.asyncio, "sleep", clock.sleep)
    return clock


def test_zero_rpm_is_noop(monkeypatch):
    _settings(monkeypatch, 0)
    clock = _clock(monkeypatch)

    async def run():
        for _ in range(50):
            await rate_limit.acquire()

    asyncio.run(run())
    assert clock.now == 1000.0


def test_allows_rpm_then_holds_until_window_frees(monkeypatch):
    _settings(monkeypatch, 2)
    clock = _clock(monkeypatch)

    async def run():
        await rate_limit.acquire()
        await rate_limit.acquire()
        started = clock.now
        await rate_limit.acquire()
        return clock.now - started

    assert asyncio.run(run()) == pytest.approx(60.0)


def test_raises_when_max_wait_is_exceeded(monkeypatch):
    _settings(monkeypatch, 1, max_wait=5)
    clock = _clock(monkeypatch)

    async def run():
        await rate_limit.acquire()
        with pytest.raises(rate_limit.RateLimitError) as exc:
            await rate_limit.acquire()
        return exc.value

    error = asyncio.run(run())
    assert error.rpm == 1
    assert clock.now == 1000.0


def test_changing_rpm_resets_the_window(monkeypatch):
    holder = _settings(monkeypatch, 1, holder={"rpm": 1, "max_wait": 120})
    _clock(monkeypatch)

    async def run():
        await rate_limit.acquire()
        holder["rpm"] = 3
        await rate_limit.acquire()
        await rate_limit.acquire()

    asyncio.run(run())


def test_wrapper_delegates_and_counts_calls(monkeypatch):
    _settings(monkeypatch, 1)
    clock = _clock(monkeypatch)
    seen = []

    class Provider:
        base_url = "http://test"

        async def stream(self, body):
            seen.append("stream")
            yield body

        async def generate(self, body):
            seen.append("generate")
            return body

    async def run():
        provider = rate_limit.rate_limited(Provider())
        assert provider.base_url == "http://test"
        assert [chunk async for chunk in provider.stream({"n": 1})] == [{"n": 1}]
        started = clock.now
        assert await provider.generate({"n": 2}) == {"n": 2}
        return clock.now - started

    waited = asyncio.run(run())
    assert seen == ["stream", "generate"]
    assert waited == pytest.approx(60.0)


def test_rate_limited_is_idempotent(monkeypatch):
    _settings(monkeypatch, 0)
    provider = type("P", (), {})()
    wrapped = rate_limit.rate_limited(provider)
    assert rate_limit.rate_limited(wrapped) is wrapped
