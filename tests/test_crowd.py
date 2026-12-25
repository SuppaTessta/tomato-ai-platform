"""Companies that answer only so many questions at the same moment.

Found on the live server on 24 Dec 2026: our Claude account allows 25 at once. With 50 customers at
the same time, 35 of 300 got an error, although Claude was healthy.
"""

import asyncio
import dataclasses

import httpx
import pytest

from tomato.gateway.app import app as gateway_app
from tomato.gateway.executor import Executor
from tomato.gateway.routing import Target
from tomato.providers import base
from tomato.providers.slots import Slots

from .test_adapters import (  # noqa: F401  (a fixture)
    claude_reply,
    openai_reply,
    real_adapters,
    sse,
)
from .test_gateway_basic import auth
from .test_resilience import chat

GEMINI_OK = openai_reply("Hello from Gemini", {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8})


class Restaurant:
    """A pretend Claude with a few tables. Who finds none is sent away, in Claude's own words."""

    def __init__(self, tables: int, meal_s: float = 0.05):
        self.tables, self.meal_s = tables, meal_s
        self.eating = self.refused = self.most = 0

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.005)  # the way there
        if self.eating >= self.tables:
            self.refused += 1
            return httpx.Response(
                429,
                headers={"x-should-retry": "true"},
                json={
                    "type": "error",
                    "error": {
                        "type": "rate_limit_error",
                        "message": "Number of concurrent requests across all models has "
                        "exceeded your organization's limit. Wait for in-flight requests to complete and retry.",
                    },
                },
            )
        self.eating += 1
        self.most = max(self.most, self.eating)
        try:
            await asyncio.sleep(self.meal_s)
            return claude_reply(request)
        finally:
            self.eating -= 1


@pytest.mark.parametrize("stream", [False, True])
async def test_the_wait_at_our_door_is_not_the_companys_silence(gateway, api_key, real_adapters, stream):  # noqa: F811
    """One table, and a meal takes 0.15 seconds. Guest number 4 waits for 0.45 seconds, but Claude isn't slow."""
    real_adapters(anthropic=Restaurant(tables=1, meal_s=0.15), gemini=GEMINI_OK)
    s = gateway_app.state
    s.settings = dataclasses.replace(s.settings, first_chunk_timeout_s=0.3)
    replies = await asyncio.gather(
        *(
            gateway.post("/v1/chat/completions", json=chat(f"hi {i}", stream=stream), headers=auth(api_key))
            for i in range(4)
        )
    )
    assert [r.headers["x-tomato-provider"] for r in replies] == ["anthropic"] * 4


async def crowd(gateway, key, size: int) -> list[httpx.Response]:
    return await asyncio.gather(
        *(gateway.post("/v1/chat/completions", json=chat(f"hi {i}"), headers=auth(key)) for i in range(size))
    )


async def test_a_crowd_waits_at_the_door_instead_of_being_sent_away(gateway, api_key, real_adapters):  # noqa: F811
    place = Restaurant(tables=5)
    p = real_adapters(anthropic=place, gemini=GEMINI_OK)
    replies = await crowd(gateway, api_key, 20)
    assert [r.status_code for r in replies] == [200] * 20
    assert {r.headers["x-tomato-provider"] for r in replies} == {"anthropic"} and place.most == 5
    # Now it knows how many tables there are, and the next crowd isn't refused at all.
    place.refused = 0
    assert {r.headers["x-tomato-provider"] for r in await crowd(gateway, api_key, 20)} == {"anthropic"}
    assert place.refused == 0 and p["anthropic"].slots.taken == 0
    # Nobody thinks that Claude is broken or needs a rest.
    health = {x["name"]: x for x in (await gateway.get("/v1/providers/health")).json()["providers"]}
    assert health["anthropic"]["circuit"] == "closed" and not any(m["resting_s"] for m in health["anthropic"]["models"])


async def test_the_wait_is_part_of_the_request_s_story(gateway, real_adapters):  # noqa: F811
    p, state = real_adapters(anthropic=Restaurant(tables=1, meal_s=0.1)), gateway_app.state

    async def one():
        executor = Executor(state)
        body = {"messages": [{"role": "user", "content": "hi"}]}
        _, _, attempts = await executor.chat([Target(p["anthropic"], "claude-haiku-5-5")], set(), body)
        return attempts[-1].queued_ms or 0

    waits = sorted(await asyncio.gather(one(), one(), one()))
    assert waits[0] < 20 and 80 <= waits[1] < 180 and 180 <= waits[2] < 300


async def test_who_waits_too_long_goes_to_the_next_company(gateway, api_key, real_adapters, monkeypatch):  # noqa: F811
    monkeypatch.setattr(base, "QUEUE_S", 0.15)
    real_adapters(anthropic=Restaurant(tables=2, meal_s=0.1), gemini=GEMINI_OK)
    replies = await crowd(gateway, api_key, 12)
    served = [r.headers["x-tomato-provider"] for r in replies]
    assert [r.status_code for r in replies] == [200] * 12 and set(served) == {"anthropic", "gemini"}


async def test_patience_is_only_for_the_door_not_for_the_meal(gateway, api_key, real_adapters, monkeypatch):  # noqa: F811
    monkeypatch.setattr(base, "QUEUE_S", 0.05)
    real_adapters(anthropic=Restaurant(tables=2, meal_s=0.3), gemini=GEMINI_OK)
    assert (await crowd(gateway, api_key, 1))[0].headers["x-tomato-provider"] == "anthropic"


async def test_no_hammering_at_the_door_when_strangers_fill_the_place(gateway, api_key, real_adapters, monkeypatch):  # noqa: F811
    monkeypatch.setattr(base, "QUEUE_S", 1.0)
    full = Restaurant(tables=0)  # another program uses our whole account
    p = real_adapters(anthropic=full, gemini=GEMINI_OK)
    r = (await crowd(gateway, api_key, 1))[0]
    assert r.headers["x-tomato-provider"] == "gemini"
    assert full.refused <= 8 and p["anthropic"].slots.taken == 0


async def test_a_stream_keeps_its_table_until_the_end(gateway, api_key, real_adapters):  # noqa: F811
    class Slowly(httpx.AsyncByteStream):
        async def __aiter__(self):
            for event in (
                b'data: {"type":"message_start","message":{"usage":{"input_tokens":9}}}\n\n',
                b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"One"}}\n\n',
                b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":2}}\n\n',
            ):
                yield event
                await asyncio.sleep(0.05)

    p = real_adapters(anthropic=lambda _r: httpx.Response(200, stream=Slowly()))
    slots = p["anthropic"].slots
    slots.learned, slots.refused_at = 1, asyncio.get_running_loop().time()
    most = 0

    async def watch():
        nonlocal most
        while True:
            most = max(most, slots.taken)
            await asyncio.sleep(0.002)

    watcher = asyncio.create_task(watch())
    replies = await asyncio.gather(
        *(gateway.post("/v1/chat/completions", json=chat("hi", stream=True), headers=auth(api_key)) for _ in range(4))
    )
    watcher.cancel()
    assert all("One" in r.text and "[DONE]" in r.text for r in replies)
    assert most == 1 and slots.taken == 0


async def test_first_come_first_served_and_nobody_is_forgotten():
    slots, order = Slots(), []
    slots.learned, slots.refused_at = 1, asyncio.get_running_loop().time()

    async def guest(name, stay):
        await slots.take()
        order.append(name)
        await asyncio.sleep(stay)
        slots.give_back()

    first = asyncio.create_task(guest("a", 0.03))
    await asyncio.sleep(0)
    waiting = [asyncio.create_task(guest(n, 0)) for n in "bcd"]
    await asyncio.sleep(0.01)
    waiting[0].cancel()  # b loses patience and leaves the queue
    await asyncio.gather(first, *waiting[1:])
    assert order == ["a", "c", "d"] and slots.taken == 0 and not slots.queue


async def test_it_tries_one_more_table_from_time_to_time():
    slots = Slots()
    now = asyncio.get_running_loop().time()
    assert slots.places() == float("inf")  # unknown: let everybody in
    slots.taken = 26
    slots.sent_away()  # number 26 was refused ...
    assert slots.taken == 25 and slots.places() == 25  # ... so there are 25 tables
    slots.refused_at = now - 6.5  # a little later: maybe strangers had taken places
    assert slots.places() == 27


async def test_the_queue_does_not_stay_shut_when_strangers_have_left(gateway, api_key, real_adapters, monkeypatch):  # noqa: F811
    """For a while, strangers with the same account take all the tables. Our guests knock, are refused, lose
    patience and leave. Whoever leaves must let the next one try, or the queue stands still for ever."""
    monkeypatch.setattr(base, "QUEUE_S", 0.2)
    place = Restaurant(tables=0, meal_s=0.01)
    real_adapters(anthropic=place, gemini=GEMINI_OK)

    async def guest(i: int) -> str:
        await asyncio.sleep(i * 0.02)
        if i == 20:
            place.tables = 5  # the strangers go home
        return (await crowd(gateway, api_key, 1))[0].headers["x-tomato-provider"]

    served = await asyncio.gather(*(guest(i) for i in range(50)))
    assert served[:5] == ["gemini"] * 5 and served[-10:] == ["anthropic"] * 10


@pytest.mark.parametrize(
    "text, crowded",
    [
        ("Number of concurrent requests across all models has exceeded your organization's limit.", True),
        ("Too many concurrent requests", True),
        ("This request would exceed your rate limit of 50 requests per minute", False),
    ],
)
def test_two_kinds_of_too_many(text, crowded):
    error = base.error_from_status("anthropic", 429, text)
    assert error.is_crowded is crowded and error.is_busy is not crowded and not error.counts_against_provider
