"""Whose key is this? The gateway remembers the answer, but never longer than it is true."""

import asyncio
import time

import pytest

from tomato.control.admin import router
from tomato.gateway import auth as cards_module
from tomato.gateway.app import app as gateway_app
from tomato.gateway.background import all_done
from tomato.teams import EDITION

from .test_gateway_basic import auth
from .test_resilience import chat

ADMIN = {"Authorization": "Bearer test-admin-token"}


@pytest.fixture
def asked(gateway, monkeypatch):
    """Notes every question that reaches Postgres."""
    seen, cards = [], gateway_app.state.cards
    ask = cards._ask_postgres

    async def noting(key):
        seen.append(key)
        return await ask(key)

    monkeypatch.setattr(cards, "_ask_postgres", noting)
    return seen


async def crowd(gateway, *keys, **headers):
    return await asyncio.gather(
        *(
            gateway.post("/v1/chat/completions", json=chat(f"hi {i}"), headers=auth(k) | headers)
            for i, k in enumerate(keys)
        )
    )


async def make_team(control, **settings):
    made = (
        await control.post(
            "/api/admin/teams",
            json={"name": f"t-{id(settings)}-{asyncio.get_running_loop().time()}", **settings},
            headers=ADMIN,
        )
    ).json()
    return made["api_key"], made["team"]


async def test_postgres_is_asked_once_however_many_come(gateway, api_key, asked):
    assert {r.status_code for r in await crowd(gateway, *[api_key] * 50)} == {200}
    assert {r.status_code for r in await crowd(gateway, *[api_key] * 50)} == {200}
    assert len(asked) == 1


async def test_a_revoked_key_stops_at_the_very_next_request(gateway, control, asked):
    key, team = await make_team(control)
    assert (await crowd(gateway, key))[0].status_code == 200
    await control.delete(f"/api/admin/keys/{team['keys'][0]['id']}", headers=ADMIN)
    assert {r.status_code for r in await crowd(gateway, *[key] * 5)} == {401}
    assert {r.status_code for r in await crowd(gateway, *[key] * 5)} == {401}


async def test_a_changed_limit_topic_or_route_counts_from_the_next_request(gateway, control):
    key, team = await make_team(control)
    assert "x-ratelimit-limit-requests" not in (await crowd(gateway, key))[0].headers
    await control.patch(f"/api/admin/keys/{team['keys'][0]['id']}", json={"rpm": 7}, headers=ADMIN)
    assert (await crowd(gateway, key))[0].headers["x-ratelimit-limit-requests"] == "7"

    await control.put(f"/api/admin/teams/{team['id']}/routes/slow", json={"policy": "best_quality"}, headers=ADMIN)
    assert (await crowd(gateway, key, **{"X-Tomato-Route": "slow"}))[0].headers["x-tomato-route"] == "slow"
    await control.delete(f"/api/admin/teams/{team['id']}/routes/slow", headers=ADMIN)
    assert (await crowd(gateway, key, **{"X-Tomato-Route": "slow"}))[0].status_code == 400

    await control.patch(f"/api/admin/teams/{team['id']}", json={"budget_inr": 0}, headers=ADMIN)
    assert (await crowd(gateway, key))[0].status_code == 429
    await control.delete(f"/api/admin/teams/{team['id']}", headers=ADMIN)
    assert (await crowd(gateway, key))[0].status_code == 401


async def test_a_request_counts_once_even_if_the_card_is_checked_twice(gateway, control):
    key, _ = await make_team(control, rpm=5)
    _, other = await make_team(control)
    left = []
    for _ in range(4):
        left.append((await crowd(gateway, key))[0].headers["x-ratelimit-remaining-requests"])
        await control.patch(f"/api/admin/teams/{other['id']}", json={"budget_inr": 5}, headers=ADMIN)
    assert left == ["4", "3", "2", "1"]


async def test_every_change_in_the_control_room_is_announced(gateway, control):
    """If somebody adds a way to change a team and forgets to announce it, this test says so."""
    redis = gateway_app.state.redis
    _, team = await make_team(control)
    base, key = f"/api/admin/teams/{team['id']}", f"/api/admin/keys/{team['keys'][0]['id']}"
    changes = [
        ("PATCH", base, {"budget_inr": 5}),
        ("PATCH", key, {"rpm": 5}),
        ("PUT", base + "/routes/r", {"policy": "cheapest"}),
        ("DELETE", base + "/routes/r", None),
        ("DELETE", key, None),
        ("DELETE", base, None),
    ]
    # A new team or key was never known before, and the answers in the cache are not part of a card.
    harmless = {
        ("POST", "/api/admin/teams"),
        ("POST", "/api/admin/teams/{team_id}/keys"),
        ("DELETE", "/api/admin/teams/{team_id}/cache"),
    }
    all_changes = {(m, r.path) for r in router.routes for m in r.methods if m != "GET"}
    assert len(all_changes - harmless) == len(changes)
    for method, path, body in changes:
        before = int(await redis.get(EDITION) or 0)
        assert (await control.request(method, path, json=body, headers=ADMIN)).status_code == 200
        assert int(await redis.get(EDITION) or 0) == before + 1, path


async def test_a_change_during_the_question_is_noticed_at_the_next_request(gateway, control, monkeypatch):
    key, team = await make_team(control, rpm=5)
    pool, real = gateway_app.state.pool, gateway_app.state.pool.fetchrow

    async def slow(*args):  # the answer is on its way, and out of date when it arrives
        row = await real(*args)
        await control.patch(f"/api/admin/keys/{team['keys'][0]['id']}", json={"rpm": 9}, headers=ADMIN)
        monkeypatch.setattr(gateway_app.state.cards, "pool", pool)
        return row

    class SlowPool:
        fetchrow = staticmethod(slow)

    monkeypatch.setattr(gateway_app.state.cards, "pool", SlowPool)
    assert (await crowd(gateway, key))[0].headers["x-ratelimit-limit-requests"] == "5"
    assert (await crowd(gateway, key))[0].headers["x-ratelimit-limit-requests"] == "9"


async def test_without_redis_nothing_is_remembered(gateway, api_key, asked, monkeypatch):
    async def dead(*_):
        raise ConnectionError("Redis is down")

    await crowd(gateway, api_key)
    monkeypatch.setattr(gateway_app.state.redis, "get", dead)
    for _ in range(3):
        assert (await crowd(gateway, api_key))[0].status_code == 200
    assert len(asked) == 4


async def test_without_postgres_the_teams_we_know_are_still_served(gateway, control, api_key, monkeypatch):
    stranger, _ = await make_team(control)
    await crowd(gateway, api_key)

    async def dead(*_):
        raise ConnectionRefusedError("Postgres is down")

    monkeypatch.setattr(gateway_app.state.cards, "_ask_postgres", dead)
    monkeypatch.setattr(cards_module, "REMEMBER_S", 0)
    assert (await crowd(gateway, api_key))[0].status_code == 200
    r = (await crowd(gateway, stranger))[0]  # whoever we don't know has to wait
    assert (
        r.status_code == 503 and r.json()["error"]["code"] == "database_unavailable" and r.headers["retry-after"] == "5"
    )


async def test_a_postgres_that_hangs_costs_one_customer_three_seconds_not_all(gateway, api_key, monkeypatch):
    await crowd(gateway, api_key)
    asked = []

    async def hangs(key):
        asked.append(key)
        await asyncio.sleep(0.05)
        raise TimeoutError  # what asyncpg says after `patience_s` (db.py)

    cards = gateway_app.state.cards
    monkeypatch.setattr(cards, "_ask_postgres", hangs)
    ((key, (edition, _, team)),) = cards._known.items()
    cards._known[key] = (edition, -1e9, team)  # we have known this team for too long: ask again
    for _ in range(3):
        assert (await crowd(gateway, api_key))[0].status_code == 200
    assert len(asked) == 1


async def test_a_postgres_that_says_nothing_does_not_stop_a_team_we_know(gateway, api_key, monkeypatch):
    await crowd(gateway, api_key)

    async def silent(_):
        await asyncio.sleep(30)

    cards = gateway_app.state.cards
    monkeypatch.setattr(cards, "_ask_postgres", silent)
    monkeypatch.setattr(cards_module, "SHORT_PATIENCE_S", 0.1)
    monkeypatch.setattr(cards_module, "REMEMBER_S", 0)
    started = time.monotonic()
    assert {r.status_code for r in await crowd(gateway, *[api_key] * 20)} == {200}
    assert time.monotonic() - started < 1


async def test_every_key_gets_its_own_team(gateway, control, asked):
    keys = [(await control.post("/api/eval/team", json={"rpm": n})).json()["api_key"] for n in (11, 22)]
    for _ in range(2):
        replies = await crowd(gateway, *keys * 3)
        assert [r.headers["x-ratelimit-limit-requests"] for r in replies] == ["11", "22"] * 3
    assert len(asked) == 2


async def test_a_customer_who_hangs_up_does_not_lock_out_the_others(gateway, api_key):
    first = asyncio.create_task(crowd(gateway, api_key))
    while not gateway_app.state.cards._on_the_way:
        await asyncio.sleep(0)
    others = asyncio.create_task(crowd(gateway, *[api_key] * 3))
    await asyncio.sleep(0)
    first.cancel()
    assert [r.status_code for r in await others] == [200] * 3


async def test_a_failed_question_is_not_remembered(gateway, api_key, monkeypatch):
    cards = gateway_app.state.cards
    real, calls = cards._ask_postgres, []

    async def broken_once(key):
        calls.append(key)
        await asyncio.sleep(0.01)
        if len(calls) == 1:
            raise ConnectionRefusedError("Postgres is restarting")
        return await real(key)

    monkeypatch.setattr(cards, "_ask_postgres", broken_once)
    assert [(await crowd(gateway, api_key))[0].status_code for _ in range(2)] == [503, 200]


async def test_two_trips_before_the_first_word(gateway, api_key, monkeypatch):
    """Counting, budget, edition, resting models and circuits: everything travels together. Then the promise to the
    budget, which must know what the request looks like."""
    await crowd(gateway, api_key)  # now the key is known
    await all_done(gateway_app.state.background)
    trips, walk = [], type(gateway_app.state.redis)._walk

    async def counting(self, orders):
        trips.append([o.command[0] for o in orders])
        await walk(self, orders)

    monkeypatch.setattr(type(gateway_app.state.redis), "_walk", counting)
    provider = next(iter(gateway_app.state.providers.values()))
    real, before = provider.chat, []

    async def noting(body):
        before.append(len(trips))
        return await real(body)

    monkeypatch.setattr(provider, "chat", noting)
    assert (await crowd(gateway, api_key))[0].status_code == 200
    assert (
        before == [2]
        and trips[1] == ["EVALSHA"]
        and sorted(trips[0])
        == [
            "GET",
            "HMGET",
            "HMGET",
            "HMGET",
            "MGET",
        ]
    )  # this key has no rate limit
