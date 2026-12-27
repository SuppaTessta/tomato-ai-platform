"""Circuit breaker state machine: CLOSED -> OPEN -> HALF-OPEN -> CLOSED/OPEN."""

import asyncio
import os

import pytest
import redis.asyncio as aioredis

from tomato.gateway.breaker import CircuitBreaker


async def state(breaker, provider="p"):
    note = await breaker.redis.get(breaker.open_key(provider))
    return breaker.state(float(note) if note else None)


@pytest.fixture
async def breaker():
    r = aioredis.from_url(os.environ["REDIS_URL"], decode_responses=True)
    await r.flushdb()
    yield CircuitBreaker(r, threshold=3, window_s=30, cooldown_ms=200)
    await r.aclose()


async def test_opens_after_threshold(breaker):
    assert await breaker.allow("p") and await state(breaker) == "closed"
    assert await breaker.record_failure("p") is False
    assert await breaker.record_failure("p") is False
    assert await breaker.record_failure("p") is True  # 3rd failure opens it
    assert await state(breaker) == "open"
    assert await breaker.allow("p") is False


async def report(breaker, calls: str) -> list[bool]:
    """ "+" is a good answer, "-" a failure. Says for every failure whether the circuit is open now."""
    return [await breaker.record_failure("p") for c in calls if c == "-" or await breaker.record_success("p")]


async def test_a_healthy_provider_may_fail_now_and_then(breaker):
    assert True not in await report(breaker, "++++-+-++-+-")  # 4 of 12: annoying, but it works


async def test_a_sick_provider_is_shut_too(breaker):
    """Every second call fails. There are never three failures in a row, but asking it does more harm than good."""
    assert await report(breaker, "+-+-") == [False, False]
    assert await report(breaker, "+-") == [True]


async def test_a_stream_that_breaks_off_was_no_success(breaker):
    """Its first words counted as a success. If it dies in the middle, that is taken back. Otherwise a company that
    breaks off every second stream looks as if two of three calls were fine, and is never given a break."""
    opened = []
    for _ in range(3):
        await breaker.record_success("p")  # this stream reaches its end
        await breaker.record_success("p")  # this one begins well ...
        opened.append(await breaker.record_failure("p", broke_off=True))  # ... and stops in the middle
    assert opened == [False, False, True]


async def test_after_an_outage_everything_is_forgotten(breaker):
    await report(breaker, "---")
    await asyncio.sleep(0.25)  # cooldown passes
    await breaker.record_success("p")  # the probe worked
    assert await report(breaker, "--") == [False, False]  # needs three again


@pytest.mark.parametrize("late", ["+", "-"])
async def test_late_answers_do_not_move_an_open_circuit(breaker, late):
    """Requests that began before the circuit opened still come back. A company that is sick gives good answers in between:
    each of them closed the circuit again, so it was open for 0.2 seconds instead of 20."""
    await report(breaker, "---")
    until = await breaker.redis.get(breaker.open_key("p"))
    await report(breaker, late * 4)
    assert await breaker.redis.get(breaker.open_key("p")) == until and not await breaker.allow("p")


async def test_half_open_allows_exactly_one_probe(breaker):
    for _ in range(3):
        await breaker.record_failure("p")
    await asyncio.sleep(0.25)  # cooldown passes
    assert await state(breaker) == "half_open"
    results = await asyncio.gather(*[breaker.allow("p") for _ in range(10)])
    assert results.count(True) == 1  # only one probe


async def test_probe_success_closes(breaker):
    for _ in range(3):
        await breaker.record_failure("p")
    await asyncio.sleep(0.25)
    assert await breaker.allow("p")
    await breaker.record_success("p")
    assert await state(breaker) == "closed"


async def test_probe_failure_reopens(breaker):
    for _ in range(3):
        await breaker.record_failure("p")
    await asyncio.sleep(0.25)
    assert await breaker.allow("p")
    assert await breaker.record_failure("p") is True  # one failure is enough now
    assert await state(breaker) == "open"


async def test_providers_are_independent(breaker):
    for _ in range(3):
        await breaker.record_failure("a")
    assert await breaker.allow("b")


async def test_fails_open_when_redis_is_down():
    dead = aioredis.from_url("redis://localhost:1/0", socket_connect_timeout=0.2)
    b = CircuitBreaker(dead, threshold=1, window_s=30, cooldown_ms=200)
    assert await b.allow("p") is True  # don't block traffic
    assert await b.record_failure("p") is False
