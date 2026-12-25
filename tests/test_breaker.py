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
    assert await breaker.record_failure("p") is True       # 3rd failure opens it
    assert await state(breaker) == "open"
    assert await breaker.allow("p") is False


async def test_success_resets_failure_count(breaker):
    await breaker.record_failure("p")
    await breaker.record_failure("p")
    await breaker.record_success("p")
    assert await breaker.record_failure("p") is False      # count started again


async def test_half_open_allows_exactly_one_probe(breaker):
    for _ in range(3):
        await breaker.record_failure("p")
    await asyncio.sleep(0.25)                              # cooldown passes
    assert await state(breaker) == "half_open"
    results = await asyncio.gather(*[breaker.allow("p") for _ in range(10)])
    assert results.count(True) == 1                        # only one probe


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
    assert await breaker.record_failure("p") is True       # one failure is enough now
    assert await state(breaker) == "open"


async def test_providers_are_independent(breaker):
    for _ in range(3):
        await breaker.record_failure("a")
    assert await breaker.allow("b")


async def test_fails_open_when_redis_is_down():
    dead = aioredis.from_url("redis://localhost:1/0", socket_connect_timeout=0.2)
    b = CircuitBreaker(dead, threshold=1, window_s=30, cooldown_ms=200)
    assert await b.allow("p") is True                      # don't block traffic
    assert await b.record_failure("p") is False
