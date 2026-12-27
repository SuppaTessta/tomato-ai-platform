"""The semantic cache. Most of these tests are about NOT using it: a missed shortcut costs a
paisa, a wrong answer costs trust.

The mock embedder puts texts with many common words close together. The mock provider answers
whatever stands between [mock-a:reply] and [/reply], which lets a test play the judge."""

import asyncio
import dataclasses
import json
import time

import pytest

from tomato.control.app import app as control_app
from tomato.gateway.app import app as gateway_app
from tomato.gateway.background import all_done
from tomato.gateway.cache import Question, may_mean_the_same, read_question
from tomato.providers.mock import MockProvider

ADMIN = {"Authorization": "Bearer test-admin-token"}
YES, NO = "[mock-a:reply]YES[/reply]", "[mock-a:reply]NO[/reply]"


class Team:
    def __init__(self, gateway, control):
        self.gateway, self.control = gateway, control

    async def setup(self, **settings):
        made = (
            await self.control.post(
                "/api/admin/teams",
                headers=ADMIN,
                json={"name": f"Cache {id(self)} {asyncio.get_running_loop().time()}"},
            )
        ).json()
        self.id, self.key = made["team"]["id"], {"Authorization": f"Bearer {made['api_key']}"}
        await self.set(cache_threshold=0.5, **settings)  # the mock's idea of similarity is rough
        return self

    async def set(self, **settings):
        r = await self.control.patch(f"/api/admin/teams/{self.id}", headers=ADMIN, json=settings)
        assert r.status_code == 200, r.text

    async def ask(self, text, headers=None, before=(), **more):
        r = await self.gateway.post(
            "/v1/chat/completions",
            headers={**self.key, **(headers or {})},
            json={"model": "auto", "messages": [*before, {"role": "user", "content": text}], **more},
        )
        assert r.status_code == 200, r.text
        await all_done(gateway_app.state.background)  # saving happens after the answer
        return r

    async def cache(self, text, **more):
        return (await self.ask(text, **more)).headers["x-tomato-cache"]

    async def saved(self):
        return await control_app.state.pool.fetchval(
            "SELECT count(*) FROM cache_entries WHERE team_id = $1::uuid", self.id
        )

    async def usage(self):
        return (await self.gateway.get("/v1/usage", headers=self.key)).json()


@pytest.fixture
async def team(gateway, control):
    gateway_app.state.settings = dataclasses.replace(gateway_app.state.settings, cache_enabled=True)
    return await Team(gateway, control).setup()


# ---------- hits ----------


async def test_the_same_words_again_are_free(team):
    first = await team.ask("Where is my order?")
    before = await team.usage()
    again = await team.ask("  Where is my order? ")
    assert first.headers["x-tomato-cache"] == "miss" and again.headers["x-tomato-cache"] == "hit"
    assert again.json()["choices"] == first.json()["choices"] and again.json()["id"] != first.json()["id"]
    assert again.headers["x-tomato-provider"] == "cache" and float(again.headers["x-tomato-cost-inr"]) == 0
    assert again.json()["usage"]["total_tokens"] == 0
    after = await team.usage()
    assert after["spent_inr"] == before["spent_inr"] and after["requests"] == before["requests"] + 1
    assert after["cache"] == {"lookups": 2, "hits": 1, "hit_rate": 0.5}


async def test_the_same_words_are_found_before_the_embedding_is_ready(team, monkeypatch):
    """People press "send" twice. The place on the map takes a third of a second, this can't wait for it."""
    ready, embed = asyncio.Event(), gateway_app.state.embedder.embed

    async def slow(text):
        await ready.wait()
        return await embed(text)

    monkeypatch.setattr(gateway_app.state.embedder, "embed", slow)
    question = {"model": "auto", "messages": [{"role": "user", "content": "Do you deliver at night?"}]}
    first = await team.gateway.post("/v1/chat/completions", headers=team.key, json=question)
    while not await team.saved():
        await asyncio.sleep(0.005)
    again = await team.gateway.post("/v1/chat/completions", headers=team.key, json=question)
    assert [r.headers["x-tomato-cache"] for r in (first, again)] == ["miss", "hit"]
    ready.set()
    await all_done(gateway_app.state.background)
    assert (
        await control_app.state.pool.fetchval(
            "SELECT count(embedding) FROM cache_entries WHERE team_id = $1::uuid", team.id
        )
        == 1
    )


async def test_a_tiny_budget_is_there_to_be_used_up(team):
    """Somebody tests the limit by asking the same thing again and again. Cached answers are free, so without
    this rule the limit would never be reached."""
    await team.set(budget_inr=0.01)
    seen = []
    for _ in range(40):
        r = await team.gateway.post(
            "/v1/chat/completions", headers=team.key, json={"messages": [{"role": "user", "content": "Hello " * 50}]}
        )
        seen.append(r.status_code)
    assert seen[0] == 200 and seen[-1] == 429 and set(seen) == {200, 429}


@pytest.mark.parametrize("model, saved", [("mock-a/mock-a-model", 0), ("auto", 1)])
async def test_a_substitute_is_only_remembered_if_the_app_left_the_choice_to_us(team, model, saved):
    """Whoever asks for a model by name wants THAT one again when it is back."""
    r = await team.ask("Where is my order? [mock-a:fail=503]", model=model)
    assert r.headers["x-tomato-provider"] == "mock-b" and await team.saved() == saved


async def test_the_same_meaning_needs_the_judge_only_once(team):
    await team.ask("How do I cancel my big pizza order? [mock-a:reply]Press the red button.[/reply]")
    reworded = f"Please, how can I cancel the big pizza order? {YES}"
    r = await team.ask(reworded)
    assert r.headers["x-tomato-cache"] == "hit" and 0.5 < float(r.headers["x-tomato-cache-similarity"]) < 1
    assert r.json()["choices"][0]["message"]["content"] == "Press the red button."
    paid = float(r.headers["x-tomato-cost-inr"])
    assert paid > 0  # the embedding and the judge
    r = await team.ask(reworded)
    assert r.headers["x-tomato-cache"] == "hit" and float(r.headers["x-tomato-cost-inr"]) == 0


@pytest.mark.parametrize("first, second", [(False, True), (True, False), (True, True)])
async def test_streams_fill_the_cache_and_come_out_of_it(team, first, second):
    await team.ask("Is the kitchen open? [mock-a:reply]Yes, until ten.[/reply]", stream=first)
    r = await team.ask(
        "Is the kitchen open? [mock-a:reply]Yes, until ten.[/reply]",
        stream=second,
        **({"stream_options": {"include_usage": True}} if second else {}),
    )
    assert r.headers["x-tomato-cache"] == "hit"
    if second:
        chunks = [json.loads(line[6:]) for line in r.text.splitlines() if line.startswith("data: {")]
        assert (
            "".join(c["choices"][0]["delta"].get("content") or "" for c in chunks if c["choices"]).strip()
            == "Yes, until ten."
        )
        assert chunks[-1]["usage"]["total_tokens"] == 0 and r.text.endswith("data: [DONE]\n\n")
    else:
        assert r.json()["choices"][0]["message"]["content"].strip() == "Yes, until ten."


async def test_the_trace_tells_what_the_cache_did(team):
    await team.ask("Where is my order?")
    r = await team.ask("Where is my order?")
    notes = await gateway_app.state.redis.xrevrange("traces", count=2)
    hit, miss = (json.loads(fields["trace"]) for _, fields in notes)
    assert (
        hit["id"] == r.headers["x-tomato-trace-id"]
        and hit["cache"] == "hit"
        and hit["cache_info"]["how"] == "same words"
    )
    assert hit["saved_inr"] == pytest.approx(miss["cost_inr"], rel=0.2) and hit["cost_inr"] == 0


# ---------- the five locks ----------


async def test_lock_1_other_teams_find_nothing(team, gateway, control):
    await team.ask("What is our secret recipe?")
    other = await Team(gateway, control).setup()
    assert await other.cache("What is our secret recipe?") == "miss"


async def test_lock_2_everything_around_the_question_must_be_the_same(team):
    def rules(text):
        return [{"role": "system", "content": text}]

    question = f"What can I get back? {YES}"
    await team.ask(question, before=rules("Refunds up to 500 rupees."))
    assert await team.cache(question, before=rules("Refunds up to 100 rupees.")) == "miss"
    assert await team.cache(question) == "miss"
    assert await team.cache(question, before=rules("Refunds up to 500 rupees."), temperature=0) == "miss"
    assert await team.cache(question, before=rules("Refunds up to 500 rupees."), model="mock-b/mock-b-pro") == "miss"
    await team.set(routing_policy="best_quality")  # better models now: no more answers of the cheap one
    assert await team.cache(question, before=rules("Refunds up to 500 rupees.")) == "miss"
    await team.set(routing_policy="cheapest")
    assert await team.cache(question, before=rules("Refunds up to 500 rupees.")) == "hit"


@pytest.mark.parametrize(
    "text, more, reason",
    [
        ("Call me on 98765 43210", {}, "personal details"),
        (
            "Where is my order?",
            {"tools": [{"type": "function", "function": {"name": "find", "parameters": {}}}]},
            "uses tools",
        ),
        ("Where is my order?", {"headers": {"X-Tomato-Cache": "off"}}, "the app asked for a fresh answer"),
        ("Where is my order?", {"headers": {"X-Tomato-Chaos": "fail-provider=mock-a"}}, "chaos test"),
        ("word " * 500, {}, "too long"),
    ],
)
async def test_lock_3_some_requests_never_touch_the_cache(team, text, more, reason):
    for _ in range(2):
        r = await team.ask(text, **more)
        assert r.headers["x-tomato-cache"] == "off"
    assert await team.saved() == 0
    trace = json.loads((await gateway_app.state.redis.xrevrange("traces", count=1))[0][1]["trace"])
    assert trace["cache_info"] == {"skipped": reason}


async def test_lock_3_pictures_and_tool_results(team):
    picture = [{"type": "text", "text": "What is this?"}, {"type": "image_url", "image_url": {"url": "data:,"}}]
    assert read_question({"messages": [{"role": "user", "content": picture}]}) == "not a plain text question"
    assert (
        read_question({"messages": [{"role": "tool", "content": "{}"}, {"role": "user", "content": "ok?"}]})
        == "uses tools"
    )
    assert read_question({"messages": [{"role": "assistant", "content": "Hi"}]}) == "not a plain text question"


@pytest.mark.parametrize(
    "a, b, same",
    [
        ("Refund for order 123?", "Refund order 123 please", True),
        ("Refund for order 123?", "Refund for order 456?", False),
        ("A pizza under ₹200", "A pizza under ₹500", False),
        ("Two pizzas", "2 pizzas", True),
        ("One pizza", "Two pizzas", False),
        ("Is it with nuts?", "Is it without nuts?", False),
        ("Can I cancel?", "Why can't I cancel?", False),
        ("Can I cancel?", "Why can’t I cancel?", False),
        ("Veg biryani?", "Non-veg biryani?", False),
        ("No onions please", "I do not want onions", True),
        ("Order नहीं आया", "Order आया", False),
        # The question means the same, but whoever asks in Hindi can't use the English answer.
        ("Can I change the address?", "क्या मैं पता बदल सकता हूँ?", False),
        ("मेरा ऑर्डर कहाँ है?", "মেরা অর্ডার কোথায়?", False),
        ("मेरा order कहाँ है?", "मेरा ऑर्डर कहाँ है?", True),
        ("Café open?", "Cafe open?", True),
    ],
)
def test_lock_4_numbers_and_the_word_not(a, b, same):
    assert may_mean_the_same(a, b) is may_mean_the_same(b, a) is same


@pytest.mark.parametrize(
    "a, b",
    [
        ("How many homes can 5 MW supply", "How many homes can 5 mW supply"),
        ("What is 5!", "What is 5?"),
        ("Hash of Password", "Hash of password"),
        ("What does this print: if a:\n  b()\nc()", "What does this print: if a:\n  b()\n  c()"),
    ],
)
async def test_almost_the_same_letters_are_not_the_same_words(team, a, b):
    """They were, until a strict reader tried these. Now the judge has to say yes (here it says nothing)."""
    await team.ask(a)
    assert await team.cache(a) == "hit" and await team.cache(b) == "miss"


async def test_lock_4_another_order_number_is_another_question(team):
    await team.ask("Please explain the refund for order 123 to the customer")
    assert await team.cache(f"Please explain the refund for order 456 to the customer {YES}") == "miss"


async def test_lock_4_the_threshold_belongs_to_the_team(team):
    await team.ask("How do I cancel my big pizza order?")
    await team.set(cache_threshold=0.999)
    assert await team.cache(f"Please, how can I cancel the big pizza order? {YES}") == "miss"


@pytest.mark.parametrize(
    "judge", [NO, "[mock-a:reply]Yes, but only partly[/reply]", "[mock-a:reply][/reply]", "", "[mock-a:slow=400]" + YES]
)
async def test_lock_5_only_a_clear_yes_counts(team, monkeypatch, judge):
    monkeypatch.setattr("tomato.gateway.cache.JUDGE_TIMEOUT_S", 0.2)
    await team.ask("How do I cancel my big pizza order?")
    assert await team.cache(f"Please, how can I cancel the big pizza order? {judge}") == "miss"


async def test_answers_do_not_travel_from_wording_to_wording(team):
    """A resembles B, B resembles C. C must be compared with A, whose answer it is, not with B."""
    a, b, c = "apple banana cherry", "apple banana cherry date elder fig", "date elder fig grape"
    await team.ask(f"{a} {YES}")
    assert await team.cache(f"{b} {YES}") == "hit"  # b has a's answer now
    await team.set(cache_threshold=0.75)  # c is that close to b, but not to a
    assert await team.cache(f"{c} {YES}") == "miss"


# ---------- old, broken and unwanted answers ----------


async def test_answers_get_old_and_a_shorter_limit_counts_at_once(team):
    await team.ask("What is today's special?")
    await control_app.state.pool.execute(
        "UPDATE cache_entries SET created_at = now() - interval '30 minutes' WHERE team_id = $1::uuid", team.id
    )
    assert await team.cache("What is today's special?") == "hit"  # one hour is the default
    await team.set(cache_ttl_s=600)
    assert await team.cache("What is today's special?") == "miss"
    assert await team.cache("What is today's special?") == "hit"  # the fresh answer has replaced the old one


async def test_a_new_wording_does_not_make_an_answer_younger(team):
    await team.ask("How do I cancel my big pizza order?")
    await control_app.state.pool.execute(
        "UPDATE cache_entries SET created_at = now() - interval '50 minutes' WHERE team_id = $1::uuid", team.id
    )
    reworded = f"Please, how can I cancel the big pizza order? {YES}"
    assert await team.cache(reworded) == "hit"
    await team.set(cache_ttl_s=45 * 60)
    assert await team.cache(reworded) == "miss"


async def test_unfinished_answers_and_personal_answers_are_not_kept(team, monkeypatch):
    await team.ask("Who runs the shop? [mock-a:reply]Asha, call 98765 43210[/reply]", headers={"X-Tomato-Cache": "off"})
    real = MockProvider.chat

    async def cut_off(self, body):
        result = await real(self, body)
        result["choices"][0]["finish_reason"] = "length"
        return result

    monkeypatch.setattr(MockProvider, "chat", cut_off)
    await team.ask("Tell me a long story")
    monkeypatch.setattr(MockProvider, "chat", real)

    async def personal(self, body):
        result = await real(self, body)
        result["choices"][0]["message"]["content"] = "Call the manager on 98765 43210."
        return result

    monkeypatch.setattr(MockProvider, "chat", personal)
    await team.ask("Who runs the shop?")
    assert await team.saved() == 0


async def test_a_team_can_switch_it_off_and_an_admin_can_clear_it(team, control):
    await team.ask("Where is my order?")
    assert (await control.delete(f"/api/admin/teams/{team.id}/cache", headers=ADMIN)).json() == {"removed": 1}
    assert await team.cache("Where is my order?") == "miss"
    await team.set(cache_enabled=False)
    assert await team.cache("Where is my order?") == "off"


@pytest.mark.parametrize("what", ["embedding", "database"])
async def test_a_broken_cache_never_costs_an_answer(team, monkeypatch, what):
    await team.ask("How do I cancel my big pizza order?")
    cache = gateway_app.state.cache

    async def broken(*_, **__):
        raise RuntimeError("down")

    if what == "embedding":
        monkeypatch.setattr(cache.embedder, "embed", broken)
    else:

        class Pool:
            fetch = execute = staticmethod(broken)

        monkeypatch.setattr(cache, "pool", Pool())
    r = await team.ask(f"Please, how can I cancel the big pizza order? {YES}")
    assert r.headers["x-tomato-cache"] == "miss" and r.json()["choices"][0]["message"]["content"] == "YES"
    if what == "embedding":  # still saved, to be found by its words
        assert await team.cache(f"Please, how can I cancel the big pizza order? {YES}") == "hit"


async def test_checked_json_works_with_the_cache(team):
    form = {
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": "x",
                "schema": {"type": "object", "required": ["amount"], "properties": {"amount": {"type": "number"}}},
            },
        }
    }
    question = 'Refund? [mock-a:reply]{"amount": 5}[/reply]'
    assert (await team.ask(question, **form)).headers["x-tomato-cache"] == "miss"
    r = await team.ask(question, **form)
    assert r.headers["x-tomato-cache"] == "hit" and json.loads(r.json()["choices"][0]["message"]["content"]) == {
        "amount": 5
    }
    assert await team.cache(question) == "miss"  # without the format it is another question


def test_the_fingerprint_sees_small_differences():
    def q(**more):
        found = read_question(
            {"model": "auto", "messages": [{"role": "user", "content": "Hi"}], **more}, "default", "cheapest"
        )
        assert isinstance(found, Question)
        return found.context

    assert (
        q() == q(stream=True, user="u1") and len({q(), q(temperature=0), q(max_tokens=5), q(model="x"), q(seed=1)}) == 5
    )


async def test_a_silent_postgres_costs_one_customer_a_moment_and_the_others_nothing(team, monkeypatch):
    """Not refused, but silent: the worst way to be away. Customers stood in line for minutes, for a shortcut."""
    monkeypatch.setattr("tomato.gateway.cache.PATIENCE_S", 0.2)
    asked = []

    class Silent:
        async def fetch(self, *question):
            asked.append(question)
            await asyncio.sleep(30)

    monkeypatch.setattr(gateway_app.state.cache, "pool", Silent())
    started = time.monotonic()
    assert await team.cache("Is anybody there?") == "miss" and 0.2 <= time.monotonic() - started < 0.6
    started = time.monotonic()
    assert {await team.cache(f"Hello number {i}?") for i in range(5)} == {"miss"}
    assert time.monotonic() - started < 0.2 and len(asked) == 1


async def test_a_route_for_one_company_keeps_helpers_and_embeddings_to_it(team, monkeypatch):
    """The topic check and the cache's judge ask "any cheap model", and embeddings go to Google. Not from here."""
    seen, real = [], MockProvider.chat

    async def chat(self, body):
        seen.append(self.name)
        return await real(self, body)

    monkeypatch.setattr(MockProvider, "chat", chat)
    await team.set(blocked_topics=["politics"])
    r = await team.control.put(
        f"/api/admin/teams/{team.id}/routes/private",
        headers=ADMIN,
        json={"policy": "cheapest", "providers": ["mock-b"]},
    )
    assert r.status_code == 200
    for text in ("How do I cancel my big pizza order?", f"Please, how can I cancel the big pizza order? {YES}"):
        assert (await team.ask(text, headers={"X-Tomato-Route": "private"})).headers["x-tomato-provider"] == "mock-b"
    assert set(seen) == {"mock-b"}
    places = await control_app.state.pool.fetch(
        "SELECT embedding IS NULL AS missing FROM cache_entries WHERE team_id = $1::uuid", team.id
    )
    assert len(places) == 2 and all(p["missing"] for p in places)
