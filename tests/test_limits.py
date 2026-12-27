"""Rate limits and budgets (milestone M3).

Prices of the mock models (tomato/catalog.py) at 100 rupees per dollar, per 1M tokens:
  mock-a-model: 10 in / 40 out        mock-b-model: 20 in / 80 out
"""

import asyncio
import os

import pytest
import redis.asyncio as aioredis

from tomato import budgets as budgets_module
from tomato.budgets import BudgetTracker, rupees
from tomato.gateway.app import app as gateway_app
from tomato.gateway.background import all_done
from tomato.gateway.limits import RateLimiter
from tomato.security import hash_key
from tomato.teams import announce_change

from .test_gateway_basic import auth, parse_sse
from .test_resilience import chat


async def make_team(control, **limits) -> str:
    r = await control.post("/api/eval/team", json=limits)
    assert r.status_code == 200
    return r.json()["api_key"]


async def ask(gateway, key: str, body: dict | None = None, **headers):
    return await gateway.post(
        "/v1/chat/completions", json=body or chat("hello there"), headers={**auth(key), **headers}
    )


async def usage_of(gateway, key: str) -> dict:
    return (await gateway.get("/v1/usage", headers=auth(key))).json()


# ---------- requests per minute ----------


async def test_rpm_blocks_the_request_over_the_limit(gateway, control):
    key = await make_team(control, rpm=2)
    first, second, third = [await ask(gateway, key) for _ in range(3)]
    assert [first.status_code, second.status_code, third.status_code] == [200, 200, 429]
    assert first.headers["x-ratelimit-limit-requests"] == "2"
    assert first.headers["x-ratelimit-remaining-requests"] == "1"
    assert second.headers["x-ratelimit-remaining-requests"] == "0"

    err = third.json()["error"]
    assert err["code"] == "rate_limit_exceeded" and err["type"] == "rate_limit_error"
    assert "2 requests per minute" in err["message"]
    assert 1 <= int(third.headers["retry-after"]) <= 60


async def test_rpm_also_applies_to_streams(gateway, control):
    key = await make_team(control, rpm=1)
    assert (await ask(gateway, key, chat("hi", stream=True))).status_code == 200
    assert (await ask(gateway, key, chat("hi", stream=True))).status_code == 429


async def test_burst_cannot_sneak_past_the_limit(gateway, control):
    # 20 requests at the same instant, limit 5: exactly 5 may pass. A naive
    # "read the count, then add one" would let several through together.
    key = await make_team(control, rpm=5)
    replies = await asyncio.gather(*[ask(gateway, key) for _ in range(20)])
    assert [r.status_code for r in replies].count(200) == 5
    assert [r.status_code for r in replies].count(429) == 15


async def test_one_teams_limit_does_not_affect_another(gateway, control):
    busy, quiet = await make_team(control, rpm=1), await make_team(control, rpm=1)
    await ask(gateway, busy)
    assert (await ask(gateway, busy)).status_code == 429
    assert (await ask(gateway, quiet)).status_code == 200


async def test_rpm_zero_means_nothing_allowed(gateway, control):
    key = await make_team(control, rpm=0)
    assert (await ask(gateway, key)).status_code == 429


async def test_no_rpm_means_no_limit(gateway, api_key):
    replies = [await ask(gateway, api_key) for _ in range(10)]
    assert all(r.status_code == 200 for r in replies)
    assert "x-ratelimit-limit-requests" not in replies[0].headers


@pytest.fixture
async def redis():
    r = aioredis.from_url(os.environ["REDIS_URL"], decode_responses=True)
    await r.flushdb()
    yield r
    await r.aclose()


async def test_window_slides(redis):
    limiter = RateLimiter(redis, window_ms=300)  # a 0.3 s "minute"
    assert (await limiter.hit("k", 2)).allowed
    await asyncio.sleep(0.2)
    assert (await limiter.hit("k", 2)).allowed
    assert not (await limiter.hit("k", 2)).allowed  # 2 in the last 0.3 s
    await asyncio.sleep(0.15)  # the FIRST one is now too old
    assert (await limiter.hit("k", 2)).allowed  # so one slot opened...
    assert not (await limiter.hit("k", 2)).allowed  # ...and only one


# ---------- budgets ----------


async def test_rupee_budget_blocks_once_spent(gateway, control):
    key = await make_team(control, budget_inr=0.0001)  # less than one request costs
    assert (await ask(gateway, key)).status_code == 200
    blocked = await ask(gateway, key)
    assert blocked.status_code == 429
    err = blocked.json()["error"]
    assert err["code"] == "budget_exceeded" and err["type"] == "insufficient_quota"
    assert "₹0.0001 is used up" in err["message"]  # not a puzzling "₹0.00"


async def test_requests_of_the_same_moment_see_each_other(gateway, control):
    """Twenty big requests at once all saw the same free budget. They spent 46 times what the team had."""
    key = await make_team(control, budget_inr=0.05)
    replies = await asyncio.gather(*[ask(gateway, key, chat("slow [mock-a:slow=200]")) for _ in range(20)])
    passed = [r for r in replies if r.status_code == 200]
    assert 1 <= len(passed) <= 3  # each promises 0.04 rupees (1,000 tokens), and costs much less in the end
    refused = next(r for r in replies if r.status_code == 429)
    assert refused.json()["error"]["code"] == "budget_exceeded" and refused.headers["retry-after"] == "5"
    assert (await ask(gateway, key)).status_code == 200  # the bills have taken the place of the promises


async def test_a_token_budget_sees_promises_too(gateway, control):
    key = await make_team(control)
    await gateway_app.state.pool.execute(
        "UPDATE teams SET token_budget = 1500 WHERE id = (SELECT team_id FROM api_keys WHERE key_hash = $1)",
        hash_key(key),
    )
    await announce_change(gateway_app.state.redis)
    replies = await asyncio.gather(*[ask(gateway, key, chat("slow [mock-a:slow=200]")) for _ in range(10)])
    assert [r.status_code for r in replies].count(200) == 2


@pytest.mark.parametrize("text", ["ok", "[mock-a:fail=500][mock-b:fail=500]"])
async def test_no_promise_stays_behind(gateway, control, text):
    key = await make_team(control, budget_inr=5)
    await ask(gateway, key, chat(text))
    await all_done(gateway_app.state.background)
    assert await gateway_app.state.redis.keys("promises:*") == []


async def test_a_promise_of_a_gateway_that_crashed_is_forgotten(redis, monkeypatch):
    monkeypatch.setattr("tomato.budgets._PROMISE", budgets_module._PROMISE.replace("now + 300", "now + 1"))
    tracker, team = budgets_module.BudgetTracker(redis), {"team_id": "t", "budget_inr": 1}
    assert await tracker.promise(team, "a", 1.5, 10) and await tracker.promise(team, "b", 0.1, 10) is None
    await asyncio.sleep(2.1)
    assert await tracker.promise(team, "b", 0.1, 10)


async def test_zero_budget_blocks_immediately(gateway, control):
    key = await make_team(control, budget_inr=0)
    assert (await ask(gateway, key)).status_code == 429


async def test_token_budget_blocks_once_used(gateway, control):
    key = await make_team(control)
    await gateway_app.state.pool.execute(
        "UPDATE teams SET token_budget = 1 WHERE id = (SELECT team_id FROM api_keys WHERE key_hash = $1)", hash_key(key)
    )
    await announce_change(gateway_app.state.redis)
    assert (await ask(gateway, key)).status_code == 200
    blocked = await ask(gateway, key)
    assert blocked.status_code == 429 and "token budget" in blocked.json()["error"]["message"]


async def test_refused_requests_cost_nothing(gateway, control):
    key = await make_team(control, rpm=1)
    await ask(gateway, key)
    before = await usage_of(gateway, key)
    await ask(gateway, key)  # 429
    assert await usage_of(gateway, key) == before


# ---------- accounting must match the provider's own token counts ----------


async def test_accounting_matches_provider_non_streaming(gateway, api_key):
    prompt = completion = 0
    for text in ("one", "two words", "now three words"):
        u = (await ask(gateway, api_key, chat(text))).json()["usage"]
        prompt, completion = prompt + u["prompt_tokens"], completion + u["completion_tokens"]
    used = await usage_of(gateway, api_key)
    assert (used["prompt_tokens"], used["completion_tokens"]) == (prompt, completion)
    assert used["total_tokens"] == prompt + completion and used["requests"] == 3
    assert used["spent_inr"] == pytest.approx((prompt * 10 + completion * 40) / 1e6)


async def test_accounting_matches_provider_streaming(gateway, api_key):
    body = chat("stream and count", stream=True, stream_options={"include_usage": True})
    told = parse_sse((await ask(gateway, api_key, body)).text)[-2]["usage"]
    used = await usage_of(gateway, api_key)
    assert used["prompt_tokens"] == told["prompt_tokens"]
    assert used["completion_tokens"] == told["completion_tokens"]


async def test_streams_are_billed_even_if_client_does_not_ask_for_usage(gateway, api_key):
    await ask(gateway, api_key, chat("quiet stream", stream=True))
    used = await usage_of(gateway, api_key)
    assert used["requests"] == 1 and used["total_tokens"] > 0


async def test_fallback_is_billed_at_the_price_of_who_answered(gateway, api_key):
    cheap = await ask(gateway, api_key)
    fallback = await ask(gateway, api_key, **{"X-Tomato-Chaos": "fail-provider=mock-a"})
    assert fallback.headers["x-tomato-provider"] == "mock-b"
    assert float(fallback.headers["x-tomato-cost-inr"]) == pytest.approx(
        2 * float(cheap.headers["x-tomato-cost-inr"]), rel=0.01
    )  # mock-b costs double


async def test_pinned_model_is_billed_at_its_own_price(gateway, api_key):
    # Same company, very different price: mock-b-pro costs 10 times mock-b-model.
    normal = await ask(gateway, api_key, {**chat("hi"), "model": "mock-b/mock-b-model"})
    pro = await ask(gateway, api_key, {**chat("hi"), "model": "mock-b/mock-b-pro"})
    assert float(pro.headers["x-tomato-cost-inr"]) == pytest.approx(
        10 * float(normal.headers["x-tomato-cost-inr"]), rel=0.01
    )


def test_rupees_are_readable():
    assert [rupees(x) for x in (0, 0.004, 0.5, 1, 1250)] == ["₹0", "₹0.004", "₹0.5", "₹1.00", "₹1,250.00"]


async def test_money_does_not_drift(redis):
    # With ordinary decimals, 0.1 added 1000 times gives 99.9999999999986.
    budgets = BudgetTracker(redis)
    for _ in range(1000):
        await budgets.record({"team_id": "t"}, 0.1, 1, 1)
    assert (await budgets.usage("t")).spent_inr == 100.0


# ---------- Redis down ----------


async def test_gateway_still_answers_when_redis_is_down(gateway, control):
    key = await make_team(control, rpm=1, budget_inr=0.0001)
    assert (await ask(gateway, key)).status_code == 200  # uses up both limits
    assert (await ask(gateway, key)).status_code == 429  # so this one is refused
    state = gateway_app.state
    dead = aioredis.from_url("redis://localhost:1/0", socket_connect_timeout=0.2)
    saved = (state.limiter, state.budgets, state.breaker.redis, state.latency.redis)
    state.limiter, state.budgets = RateLimiter(dead), BudgetTracker(dead)
    state.breaker.redis = state.latency.redis = dead
    try:
        r = await ask(gateway, key)
        s = await ask(gateway, key, chat("hi", stream=True))
        u = await gateway.get("/v1/usage", headers=auth(key))
    finally:
        state.limiter, state.budgets, state.breaker.redis, state.latency.redis = saved
    # Better to serve a team that is over its limit than to take everyone down.
    assert r.status_code == 200 and s.status_code == 200
    assert parse_sse(s.text)[-1] == "[DONE]"
    assert u.status_code == 503  # never "0 spent" by mistake
