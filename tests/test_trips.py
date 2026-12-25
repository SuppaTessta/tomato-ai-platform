"""Many customers at the same moment, few trips to the databases.

Measured on the live server on 24 Dec 2026: when 50 requests arrived together, each of them waited
about 100 ms for us. Almost all of it was walking: 250 single questions to Redis, 50 to Postgres.
"""

import asyncio
import gc
import os
from collections import Counter

import pytest
from redis.exceptions import ConnectionError as RedisIsDown
from redis.exceptions import ResponseError

from tomato.gateway import auth as gateway_auth
from tomato.gateway.app import app as gateway_app
from tomato.gateway.limits import RateLimiter
from tomato.redis_trips import SharedTrips

from .test_gateway_basic import auth
from .test_resilience import chat


@pytest.fixture
async def redis():
    r = SharedTrips.from_url(os.environ["REDIS_URL"], decode_responses=True)
    await r.flushdb()
    yield r
    await r.aclose()


@pytest.fixture
def trips(monkeypatch):
    """Counts how often we walk to Redis, and how many questions we carry each time."""
    seen = []
    walk = SharedTrips._walk

    async def counting(self, orders):
        seen.append(len(orders))
        await walk(self, orders)

    monkeypatch.setattr(SharedTrips, "_walk", counting)
    return seen


async def test_questions_of_the_same_moment_share_one_trip(redis, trips):
    await asyncio.gather(*(redis.set(f"k{i}", i) for i in range(50)))
    assert trips == [50]
    assert await asyncio.gather(*(redis.get(f"k{i}") for i in range(50))) == [str(i) for i in range(50)]
    assert trips == [50, 50]                          # and everybody got his own answer


async def test_the_same_question_is_asked_once(redis, trips):
    await redis.hset("budget", "spent", 7)
    trips.clear()
    answers = await asyncio.gather(*(redis.hmget("budget", "spent", "tokens") for _ in range(50)), redis.get("x"))
    assert answers == [["7", None]] * 50 + [None] and trips == [2]
    assert await asyncio.gather(*(redis.incr("n") for _ in range(50))) == list(range(1, 51))     # but counting is counting


async def test_a_single_question_goes_at_once(redis, trips):
    await redis.set("a", 1)
    assert await redis.get("a") == "1" and trips == [1, 1]


async def test_a_wrong_question_only_hurts_the_one_who_asked_it(redis):
    await redis.set("name", "Asha")
    good, bad, also_good = await asyncio.gather(redis.get("name"), redis.incr("name"), redis.incr("n"),
                                                return_exceptions=True)
    assert good == "Asha" and isinstance(bad, ResponseError) and also_good == 1


async def test_who_leaves_early_does_not_stop_the_others(redis):
    await redis.set("a", "1")
    async def ask():
        return await redis.get("a")

    leaving, staying = asyncio.create_task(ask()), asyncio.create_task(ask())
    await asyncio.sleep(0)
    leaving.cancel()
    assert await staying == "1"
    with pytest.raises(asyncio.CancelledError):
        await leaving


async def test_if_redis_is_down_everybody_hears_it():
    dead = SharedTrips.from_url("redis://localhost:1/0", socket_connect_timeout=0.2)
    answers = await asyncio.gather(*(dead.get("a") for _ in range(3)), return_exceptions=True)
    assert [type(a) for a in answers] == [RedisIsDown] * 3
    await dead.aclose()


async def test_the_rate_limit_counts_right_in_a_shared_trip(redis, trips):
    await redis.script_flush()                        # Redis has just been restarted: it has forgotten our script
    limiter = RateLimiter(redis)
    decisions = await asyncio.gather(*(limiter.hit("k", 30) for _ in range(50)))
    assert sum(d.allowed for d in decisions) == 30
    trips.clear()
    await asyncio.gather(*(limiter.hit("k", 30) for _ in range(50)))
    assert trips == [50]


# ---------- the same idea for Postgres: who shows this card? ----------

@pytest.fixture
def lookups(gateway, monkeypatch):
    """Counts the questions "whose key is this?" that reach Postgres."""
    seen = Counter()
    ask = gateway_auth._look_up

    async def counting(pool, key_hash):
        seen[key_hash] += 1
        return await ask(pool, key_hash)

    monkeypatch.setattr(gateway_auth, "_look_up", counting)
    return seen


async def crowd(gateway, *keys):
    return await asyncio.gather(*(gateway.post("/v1/chat/completions", json=chat(f"hi {i}"), headers=auth(k))
                                  for i, k in enumerate(keys)))


async def test_fifty_requests_with_the_same_key_ask_postgres_once(gateway, api_key, lookups):
    assert {r.status_code for r in await crowd(gateway, *[api_key] * 50)} == {200}
    assert list(lookups.values()) == [1]


async def test_nothing_is_remembered_so_a_revoked_key_stops_at_once(gateway, api_key, control, lookups):
    assert (await crowd(gateway, api_key))[0].status_code == 200
    await gateway_app.state.pool.execute("UPDATE api_keys SET revoked_at = now() WHERE key_hash = $1", *lookups)
    assert {r.status_code for r in await crowd(gateway, *[api_key] * 5)} == {401}
    assert list(lookups.values()) == [2] and not gateway_auth._on_the_way


async def test_every_key_gets_its_own_team(gateway, control, lookups):
    keys = [(await control.post("/api/eval/team", json={"rpm": n})).json()["api_key"] for n in (11, 22)]
    replies = await crowd(gateway, *keys * 3)
    assert [r.headers["x-ratelimit-limit-requests"] for r in replies] == ["11", "22"] * 3
    assert sorted(lookups.values()) == [1, 1]


async def test_a_customer_who_hangs_up_does_not_lock_out_the_others(gateway, api_key, lookups):
    first = asyncio.create_task(crowd(gateway, api_key))
    while not gateway_auth._on_the_way:
        await asyncio.sleep(0)
    others = asyncio.create_task(crowd(gateway, *[api_key] * 3))
    await asyncio.sleep(0)
    first.cancel()
    assert [r.status_code for r in await others] == [200] * 3


async def test_a_failed_lookup_is_not_remembered_either(gateway, api_key, monkeypatch):
    real, calls = gateway_auth._look_up, []

    async def broken_once(pool, key_hash):
        calls.append(1)
        await asyncio.sleep(0.01)
        if len(calls) == 1:
            raise ConnectionRefusedError("Postgres is restarting")
        return await real(pool, key_hash)

    monkeypatch.setattr(gateway_auth, "_look_up", broken_once)
    with pytest.raises(ConnectionRefusedError):
        await crowd(gateway, api_key)
    assert (await crowd(gateway, api_key))[0].status_code == 200


# ---------- all together ----------

async def test_the_cleaner_leaves_the_furniture_alone(gateway):
    """A full garbage collection used to stop the gateway for 80 ms. Now it only looks at new things."""
    assert gc.get_freeze_count() > 50_000 and len(gc.get_objects()) < gc.get_freeze_count() / 2


async def test_a_crowd_needs_few_trips_to_redis(gateway, api_key, trips):
    """Rate limit, budget, resting model, circuit, note of success, trace: that was six trips for every
    request, 300 for this crowd. Together they need about eight."""
    assert {r.status_code for r in await crowd(gateway, *[api_key] * 50)} == {200}
    while gateway_app.state.background:
        await asyncio.gather(*gateway_app.state.background)
    assert len(trips) < 60 and sum(trips) < 200       # fewer trips, and fewer questions on each of them
