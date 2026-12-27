"""Routing and resilience (milestone M2): fallback, retries, chaos, circuit breaker.

The mock providers misbehave on command (see tomato/providers/mock.py):
  [mock-a:fail=503]  [mock-a:timeout]  [mock-a:slow=300]
With the default "cheapest" policy, mock-a is tried first and mock-b second.
"""

import dataclasses
import json

import pytest
from fastapi import Request
from starlette.requests import ClientDisconnect

from tomato.gateway.app import app as gateway_app
from tomato.gateway.background import all_done
from tomato.gateway.chat import ChatCall
from tomato.gateway.executor import backoff_seconds, parse_chaos
from tomato.providers.base import error_from_status
from tomato.providers.mock import MockProvider
from tomato.teams import announce_change

from .test_gateway_basic import auth, parse_sse


def chat(text: str, **extra) -> dict:
    return {"model": "auto", "messages": [{"role": "user", "content": text}], **extra}


# ---------- chaos header (the hackathon's automated tests use this) ----------


def test_parse_chaos_header():
    assert parse_chaos("fail-provider=gemini") == {"gemini"}
    assert parse_chaos("fail-provider=gemini,anthropic") == {"gemini", "anthropic"}
    assert parse_chaos("fail-provider=a; fail-provider=b") == {"a", "b"}
    assert parse_chaos('Fail-Provider = "Gemini", ANTHROPIC,') == {"gemini", "anthropic"}
    assert parse_chaos(None) == set()
    assert parse_chaos("something-else=1") == set()


async def test_chaos_on_first_choice_falls_back(gateway, api_key):
    r = await gateway.post(
        "/v1/chat/completions", json=chat("hi"), headers={**auth(api_key), "X-Tomato-Chaos": "fail-provider=mock-a"}
    )
    assert r.status_code == 200
    assert r.headers["x-tomato-provider"] == "mock-b"
    assert r.headers["x-tomato-fallback"] == "true"


async def test_chaos_streaming_still_succeeds(gateway, api_key):
    r = await gateway.post(
        "/v1/chat/completions",
        json=chat("hi", stream=True),
        headers={**auth(api_key), "X-Tomato-Chaos": "fail-provider=mock-a"},
    )
    assert r.status_code == 200 and r.headers["x-tomato-provider"] == "mock-b"
    assert parse_sse(r.text)[-1] == "[DONE]"


async def test_chaos_on_every_provider_gives_503(gateway, api_key):
    r = await gateway.post(
        "/v1/chat/completions",
        json=chat("hi"),
        headers={**auth(api_key), "X-Tomato-Chaos": "fail-provider=mock-a,mock-b"},
    )
    assert r.status_code == 503
    err = r.json()["error"]
    assert err["code"] == "all_providers_failed"
    assert [a["reason"] for a in err["attempts"]] == ["chaos", "chaos"]


async def test_chaos_does_not_trip_shared_breaker(gateway, api_key):
    for _ in range(5):
        await gateway.post(
            "/v1/chat/completions", json=chat("hi"), headers={**auth(api_key), "X-Tomato-Chaos": "fail-provider=mock-a"}
        )
    # A normal request afterwards still goes to mock-a.
    r = await gateway.post("/v1/chat/completions", json=chat("hi"), headers=auth(api_key))
    assert r.headers["x-tomato-provider"] == "mock-a"


# ---------- real failures: retry, fallback, client errors ----------


async def test_503_is_retried_then_falls_back(gateway, api_key):
    r = await gateway.post("/v1/chat/completions", json=chat("[mock-a:fail=503] hi"), headers=auth(api_key))
    assert r.status_code == 200
    assert r.headers["x-tomato-provider"] == "mock-b"
    # mock-a tried twice (1 retry), then mock-b once.
    assert r.headers["x-tomato-attempts"] == "3" and r.headers["x-tomato-fallback"] == "true"


async def test_a_retry_is_not_a_fallback(gateway, api_key, monkeypatch):
    """The first choice stumbled and then answered itself. Nobody had to stand in."""
    provider, calls = gateway_app.state.providers["mock-a"], []
    real = provider.chat

    async def stumbles_once(body):
        calls.append(body)
        if len(calls) == 1:
            raise error_from_status("mock-a", 503, "one moment")
        return await real(body)

    monkeypatch.setattr(provider, "chat", stumbles_once)
    r = await gateway.post("/v1/chat/completions", json=chat("hi"), headers=auth(api_key))
    assert (r.headers["x-tomato-provider"], r.headers["x-tomato-attempts"], r.headers["x-tomato-fallback"]) == (
        "mock-a",
        "2",
        "false",
    )


async def test_401_skips_retry_and_falls_back(gateway, api_key):
    # A wrong provider key won't fix itself on retry: go straight to the next provider.
    r = await gateway.post("/v1/chat/completions", json=chat("[mock-a:fail=401] hi"), headers=auth(api_key))
    assert r.status_code == 200 and r.headers["x-tomato-attempts"] == "2"


async def test_one_400_gets_a_second_opinion(gateway, api_key):
    # Maybe only mock-a is picky (like Claude refusing "temperature"): ask one more.
    r = await gateway.post("/v1/chat/completions", json=chat("[mock-a:fail=400] hi"), headers=auth(api_key))
    assert r.status_code == 200 and r.headers["x-tomato-provider"] == "mock-b"
    assert r.headers["x-tomato-attempts"] == "2"  # and no pointless retry


async def test_two_400s_mean_the_request_is_bad(gateway, api_key):
    r = await gateway.post(
        "/v1/chat/completions", json=chat("[mock-a:fail=400] [mock-b:fail=422] hi"), headers=auth(api_key)
    )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "provider_rejected_request"


async def test_bad_requests_never_open_the_breaker(gateway, api_key):
    # One team's buggy app must not take a healthy provider away from everyone.
    for status in (400, 404, 413, 422) * 3:
        await gateway.post("/v1/chat/completions", json=chat(f"[mock-a:fail={status}] hi"), headers=auth(api_key))
    r = await gateway.post("/v1/chat/completions", json=chat("hi"), headers=auth(api_key))
    assert r.headers["x-tomato-provider"] == "mock-a"


async def test_timeout_falls_back(gateway, api_key):
    r = await gateway.post("/v1/chat/completions", json=chat("[mock-a:timeout] hi"), headers=auth(api_key))
    assert r.status_code == 200 and r.headers["x-tomato-provider"] == "mock-b"
    assert r.headers["x-tomato-attempts"] == "2"  # we don't wait for a timeout twice


async def test_slow_first_chunk_falls_back(gateway, api_key):
    settings = gateway_app.state.settings
    gateway_app.state.settings = dataclasses.replace(settings, first_chunk_timeout_s=0.1, max_attempts_per_provider=1)
    try:
        r = await gateway.post(
            "/v1/chat/completions", json=chat("[mock-a:slow=1000] hi", stream=True), headers=auth(api_key)
        )
    finally:
        gateway_app.state.settings = settings
    assert r.status_code == 200 and r.headers["x-tomato-provider"] == "mock-b"


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("question", "shut", "who"),
    [
        ("[mock-a:slow=200] hi", "", "mock-b"),  # somebody else can help at once
        ("[mock-a:slow=200] [mock-b:slow=200] hi", "", "mock-b"),  # nobody is left after mock-b, so it gets more time
        ("[mock-a:slow=200] hi", "mock-b", "mock-a"),  # nobody else is there from the beginning
        ("[mock-a:slow=200] " + "rice and dal " * 700, "", "mock-a"),  # a long question takes time to read
    ],
    ids=["leaves", "last hope", "only hope", "long question"],
)
async def test_we_are_only_impatient_if_somebody_else_can_help(gateway, api_key, question, shut, who, stream):
    settings = gateway_app.state.settings
    gateway_app.state.settings = dataclasses.replace(settings, first_chunk_timeout_s=0.1)
    headers = {**auth(api_key), **({"X-Tomato-Chaos": f"fail-provider={shut}"} if shut else {})}
    try:
        r = await gateway.post("/v1/chat/completions", json=chat(question, stream=stream), headers=headers)
    finally:
        gateway_app.state.settings = settings
    assert r.status_code == 200 and r.headers["x-tomato-provider"] == who


async def test_a_broken_company_is_nobody_who_can_help(gateway, api_key):
    """mock-b's circuit is open. Leaving a slow mock-a for it would end in an error."""
    settings = gateway_app.state.settings
    bad = chat("[mock-b:fail=500] hi", model="mock-b/mock-b-model")
    for _ in range(6):
        await gateway.post("/v1/chat/completions", json=bad, headers=auth(api_key))
    gateway_app.state.settings = dataclasses.replace(settings, first_chunk_timeout_s=0.1)
    try:
        r = await gateway.post("/v1/chat/completions", json=chat("[mock-a:slow=200] hi"), headers=auth(api_key))
    finally:
        gateway_app.state.settings = settings
    assert r.status_code == 200 and r.headers["x-tomato-provider"] == "mock-a"


async def test_pinned_provider_still_has_fallback(gateway, api_key):
    body = {"model": "mock-b/mock-b-model", "messages": [{"role": "user", "content": "[mock-b:fail=500] hi"}]}
    r = await gateway.post("/v1/chat/completions", json=body, headers=auth(api_key))
    assert r.status_code == 200 and r.headers["x-tomato-provider"] == "mock-a"


@pytest.mark.parametrize(
    ("breaks", "streams", "circuit"), [("never", 3, "closed"), ("always", 3, "open"), ("every second time", 6, "open")]
)
async def test_a_stream_must_have_an_end(gateway, api_key, monkeypatch, breaks, streams, circuit):
    """The connection closes in the middle of a sentence, without any error. Half an answer must not look like
    a whole one: not to the customer, not to the circuit breaker, and not to the cache."""
    broken: list[bool] = []

    async def stops_talking(self, body):
        broken.append(breaks == "always" or (breaks != "never" and len(broken) % 2 == 1))
        yield {
            "id": "x",
            "choices": [
                {"index": 0, "delta": {"role": "assistant", "content": "Your refund is"}, "finish_reason": None}
            ],
        }
        if not broken[-1]:
            yield {"id": "x", "choices": [{"index": 0, "delta": {"content": " here."}, "finish_reason": "stop"}]}

    monkeypatch.setattr(MockProvider, "stream", stops_talking)
    for _ in range(streams):
        r = await gateway.post("/v1/chat/completions", json=chat("hi", stream=True), headers=auth(api_key))
        assert ("stream_broken" in r.text) is broken[-1] and r.text.endswith("data: [DONE]\n\n")
    health = (await gateway.get("/v1/providers/health")).json()["providers"]
    assert {p["name"]: p["circuit"] for p in health}["mock-a"] == circuit


async def test_hanging_up_while_still_sending_is_nobodys_fault(gateway, api_key):
    """The customer's phone loses the network in the middle of the question."""

    async def half_a_question():
        yield b'{"messages": [{"role": "user", "con'
        raise ClientDisconnect

    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/",
            "query_string": b"",
            "app": gateway_app,
            "headers": [(b"authorization", f"Bearer {api_key}".encode())],
        }
    )
    request.stream = half_a_question
    call = ChatCall(request)
    assert (await call.run()).status_code == 499 and call.trace.error_code == "client_left"


# ---------- circuit breaker through the gateway ----------


async def test_breaker_opens_and_then_skips_provider(gateway, api_key):
    # Threshold is 3 in tests. Each request fails mock-a twice (retry), so
    # two requests are enough to open the circuit.
    for _ in range(2):
        await gateway.post("/v1/chat/completions", json=chat("[mock-a:fail=503] x"), headers=auth(api_key))
    health = (await gateway.get("/v1/providers/health")).json()["providers"]
    assert {p["name"]: p["circuit"] for p in health}["mock-a"] == "open"

    # Now a healthy request skips mock-a instantly (no call made).
    r = await gateway.post("/v1/chat/completions", json=chat("hi"), headers=auth(api_key))
    assert r.headers["x-tomato-provider"] == "mock-b"
    assert r.headers["x-tomato-attempts"] == "1"


# ---------- routes and policies ----------


async def test_named_route_policy_and_allowlist(gateway, api_key):
    pool = gateway_app.state.pool
    team_id = await pool.fetchval("SELECT team_id FROM api_keys ORDER BY created_at DESC LIMIT 1")
    await pool.execute(
        "INSERT INTO routes (team_id, name, policy, providers) VALUES ($1, 'quality', 'best_quality', NULL), "
        "($1, 'only-a', 'best_quality', ARRAY['mock-a'])",
        team_id,
    )
    await announce_change(gateway_app.state.redis)

    r = await gateway.post(
        "/v1/chat/completions", json=chat("hi"), headers={**auth(api_key), "X-Tomato-Route": "quality"}
    )
    assert r.headers["x-tomato-provider"] == "mock-b"  # higher quality
    assert r.headers["x-tomato-model"] == "mock-b-pro"  # its best model, not its cheapest
    assert r.headers["x-tomato-route"] == "quality"

    r = await gateway.post(
        "/v1/chat/completions", json=chat("hi"), headers={**auth(api_key), "X-Tomato-Route": "only-a"}
    )
    assert r.headers["x-tomato-provider"] == "mock-a"  # allowlist wins

    r = await gateway.post("/v1/chat/completions", json=chat("hi"), headers={**auth(api_key), "X-Tomato-Route": "nope"})
    assert r.status_code == 400


async def test_fastest_policy_uses_measured_latency(gateway, api_key):
    redis = gateway_app.state.redis
    await redis.lpush("lat:mock-a/mock-a-model", 900, 950, 1000)
    await redis.lpush("lat:mock-b/mock-b-model", 100, 120, 90)
    pool = gateway_app.state.pool
    await pool.execute(
        "UPDATE teams SET routing_policy = 'fastest' WHERE id = "
        "(SELECT team_id FROM api_keys ORDER BY created_at DESC LIMIT 1)"
    )
    await announce_change(redis)
    # mock-b-pro has never been measured, so it gets its chance first...
    r = await gateway.post("/v1/chat/completions", json=chat("hi"), headers=auth(api_key))
    assert r.headers["x-tomato-model"] == "mock-b-pro"
    # ...and once it turns out to be slow, the fastest measured model wins.
    await redis.delete("lat:mock-b/mock-b-pro")
    await redis.lpush("lat:mock-b/mock-b-pro", 2000)
    r = await gateway.post("/v1/chat/completions", json=chat("hi"), headers=auth(api_key))
    assert r.headers["x-tomato-model"] == "mock-b-model"


async def test_only_answers_to_apps_count_for_the_speed(gateway, control):
    """The cheapest model also does small jobs for the platform, one word long. On the live server, that made it look like
    the fastest one (27 Dec 2026)."""
    key = (await control.post("/api/eval/team", json={"blocked_topics": ["politics"]})).json()["api_key"]
    body = chat("Is the paneer pizza spicy? [mock-a:reply]0[/reply]")
    r = await gateway.post("/v1/chat/completions", json=body, headers=auth(key))
    assert r.status_code == 200 and r.headers["x-tomato-model"] == "mock-a-model"  # it also did the topic check
    await all_done(gateway_app.state.background)
    assert await gateway_app.state.redis.llen("lat:mock-a/mock-a-model") == 1


def test_backoff_grows_and_respects_cap_and_retry_after():
    from tomato.config import get_settings

    s = dataclasses.replace(get_settings(), backoff_base_ms=200, backoff_max_ms=2000)
    assert all(0 <= backoff_seconds(0, s, None) <= 0.2 for _ in range(50))
    assert all(0 <= backoff_seconds(5, s, None) <= 2.0 for _ in range(50))
    assert backoff_seconds(0, s, 1.5) == 1.5  # provider said "wait 1.5 s"
    assert backoff_seconds(0, s, 30) == 2.0  # but never longer than the cap


async def test_error_body_lists_attempts_as_json(gateway, api_key):
    r = await gateway.post(
        "/v1/chat/completions", json=chat("[mock-a:fail=503] [mock-b:fail=503] hi"), headers=auth(api_key)
    )
    assert r.status_code == 503
    attempts = r.json()["error"]["attempts"]
    assert [a["model"] for a in attempts] == ["mock-a-model"] * 2 + ["mock-b-model"] * 2 + ["mock-b-pro"]
    json.dumps(attempts)  # must be plain JSON for the trace store later
