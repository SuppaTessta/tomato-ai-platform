"""A model that is busy ("429 too many requests").

Found on the live server on 24 Dec 2026: with Claude shut and 40 questions at once, Gemini's free
allowance for ONE model was used up. The circuit breaker then blocked the whole company, and 19 of
40 customers got an error, although Gemini's other model still had its own allowance.
"""

import asyncio
import json

import httpx
import pytest

from tomato.providers.base import error_from_status

from .test_adapters import (  # noqa: F401  (a fixture)
    claude_reply,
    openai_reply,
    real_adapters,
)
from .test_gateway_basic import auth
from .test_resilience import chat

OLD, NEW = "gemini-3.1-flash-lite", "gemini-3.5-flash-lite"
OK = openai_reply("Hello from Gemini", {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8})
CLAUDE_SHUT = {"X-Tomato-Chaos": "fail-provider=anthropic"}


def busy(wait: str = "34.07s") -> httpx.Response:
    """What Google really answers, shortened."""
    return httpx.Response(
        429,
        json=[
            {
                "error": {
                    "code": 429,
                    "status": "RESOURCE_EXHAUSTED",
                    "message": f"You exceeded your current quota.\n* Quota exceeded, limit: 15, model: {OLD}\nPlease retry in {wait}.",
                    "details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": wait}],
                }
            }
        ],
    )


def gemini(**models):
    """Answers for each model by name: gemini(old=..., new=...)."""
    by_name = {OLD: models.get("old", OK), NEW: models.get("new", OK)}

    def answer(request: httpx.Request) -> httpx.Response:
        reply = by_name[json.loads(request.content)["model"]]
        return reply(request) if callable(reply) else reply

    return answer


async def ask(gateway, key, **headers):
    return await gateway.post("/v1/chat/completions", json=chat("hi"), headers={**auth(key), **CLAUDE_SHUT, **headers})


@pytest.mark.parametrize(
    "body, header, wait",
    [
        ('{"retryDelay": "34s"}', None, 34),
        ("Please retry in 1m2.5s.", None, 62.5),
        ("Please retry in 2h1m.", None, 7260),
        ("Please retry in 250ms.", None, 0.25),
        ("slow down", None, None),
        ("Please retry in 34s.", "2", 2),
    ],
)
def test_how_long_should_we_wait(body, header, wait):
    assert error_from_status("gemini", 429, body, header).retry_after_s == wait


async def test_a_busy_model_makes_way_for_its_sister(gateway, api_key, real_adapters):  # noqa: F811
    p = real_adapters(anthropic=claude_reply, gemini=gemini(old=busy()))
    r = await ask(gateway, api_key)
    assert r.status_code == 200 and r.headers["x-tomato-model"] == NEW
    # It said "34 seconds", so asking again at once would be useless.
    assert [s["model"] for s in p["gemini"].sent] == [OLD, NEW]
    # The next customers don't even knock at the busy door.
    r = await ask(gateway, api_key)
    assert r.headers["x-tomato-model"] == NEW and [s["model"] for s in p["gemini"].sent] == [OLD, NEW, NEW]


async def test_after_its_rest_the_model_is_asked_again(gateway, api_key, real_adapters):  # noqa: F811
    busy_now = True
    real_adapters(anthropic=claude_reply, gemini=gemini(old=lambda r: busy("2.3s") if busy_now else OK(r)))
    assert (await ask(gateway, api_key)).headers["x-tomato-model"] == NEW
    busy_now = False
    assert (await ask(gateway, api_key)).headers["x-tomato-model"] == NEW  # still resting
    await asyncio.sleep(2.4)
    assert (await ask(gateway, api_key)).headers["x-tomato-model"] == OLD


async def test_busy_is_not_broken(gateway, api_key, real_adapters):  # noqa: F811
    real_adapters(anthropic=claude_reply, gemini=gemini(old=busy()))
    await asyncio.gather(*(ask(gateway, api_key) for _ in range(12)))
    health = {p["name"]: p for p in (await gateway.get("/v1/providers/health")).json()["providers"]}
    assert health["gemini"]["circuit"] == "closed"
    rests = {m["name"]: m["resting_s"] for m in health["gemini"]["models"]}
    assert 30 <= rests[OLD] <= 35 and rests[NEW] == 0


async def test_everybody_busy_tells_the_app_when_to_come_back(gateway, api_key, real_adapters):  # noqa: F811
    real_adapters(anthropic=claude_reply, gemini=gemini(old=busy("50s"), new=busy("20s")))
    r = await ask(gateway, api_key)
    assert r.status_code == 503 and r.json()["error"]["code"] == "all_providers_failed"
    assert 15 <= int(r.headers["retry-after"]) <= 20


async def test_a_company_that_is_down_is_not_asked_twice(gateway, api_key, real_adapters):  # noqa: F811
    p = real_adapters(anthropic=claude_reply, gemini=gemini(old=httpx.Response(500, text="oops")), openrouter=OK)
    r = await ask(gateway, api_key)
    assert r.status_code == 200 and r.headers["x-tomato-provider"] == "openrouter"
    assert {s["model"] for s in p["gemini"].sent} == {OLD}


async def test_the_spare_is_the_very_last(gateway, api_key, real_adapters):  # noqa: F811
    p = real_adapters(gemini=gemini(old=busy(), new=busy()), openrouter=OK, anthropic=claude_reply)
    r = await ask(gateway, api_key)
    assert r.headers["x-tomato-provider"] == "openrouter" and len(p["gemini"].sent) == 2
