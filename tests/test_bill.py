"""Protecting the bill: the site is public, and real money stands behind it."""

import dataclasses

import pytest

from tomato.control.app import app as control_app
from tomato.gateway.app import app as gateway_app
from tomato.providers.mock import MockProvider


def ask(text="Hi", **more):
    return {"model": "auto", "messages": [{"role": "user", "content": text}], **more}


@pytest.fixture
def seen(monkeypatch):
    """What the provider was really asked for."""
    bodies, real = [], MockProvider.chat

    async def chat(self, body):
        bodies.append(body)
        return await real(self, body)
    monkeypatch.setattr(MockProvider, "chat", chat)
    return bodies


@pytest.mark.parametrize("asked, sent", [
    ({}, {"max_tokens": 4096}), ({"max_tokens": 50}, {"max_tokens": 50}), ({"max_tokens": 1_000_000}, {"max_tokens": 4096}),
    ({"max_completion_tokens": 1_000_000}, {"max_completion_tokens": 4096}),
])
async def test_no_answer_can_be_endless(gateway, api_key, seen, asked, sent):
    r = await gateway.post("/v1/chat/completions", headers={"Authorization": f"Bearer {api_key}"}, json=ask(**asked))
    assert r.status_code == 200 and {k: v for k, v in seen[0].items() if k.startswith("max_")} == sent


async def test_no_question_can_be_a_whole_library(gateway, api_key):
    me = {"Authorization": f"Bearer {api_key}"}
    assert (await gateway.post("/v1/chat/completions", headers=me, json=ask("a" * 200_000))).status_code == 200
    r = await gateway.post("/v1/chat/completions", headers=me, json=ask([{"type": "text", "text": "a" * 200_001}]))
    assert r.status_code == 413 and r.json()["error"]["code"] == "request_too_large"


@pytest.mark.parametrize("model", ["mock-b/the-most-expensive-one", "claude-opus-99", "mock-b/", ""])
async def test_models_without_a_known_price_can_not_be_ordered(gateway, api_key, seen, model):
    r = await gateway.post("/v1/chat/completions", headers={"Authorization": f"Bearer {api_key}"}, json=ask(model=model))
    assert r.status_code == 200 and seen[0]["model"] == "mock-a-model"          # the team's policy decides: cheapest


async def test_the_platform_has_a_budget_above_all_teams(gateway, control, api_key):
    me = {"Authorization": f"Bearer {api_key}"}
    assert (await gateway.post("/v1/chat/completions", headers=me, json=ask())).status_code == 200
    gateway_app.state.budgets.platform_budget_inr = 0.000001
    other = {"Authorization": f"Bearer {(await control.post('/api/eval/team', json={'budget_inr': 1000})).json()['api_key']}"}
    for team in (me, other):
        r = await gateway.post("/v1/chat/completions", headers=team, json=ask())
        assert r.status_code == 429 and r.json()["error"]["code"] == "budget_exceeded" and "platform" in r.json()["error"]["message"]


async def test_test_teams_get_a_small_budget_unless_they_ask_for_one(control, gateway):
    async def budget_of(**wish):
        key = (await control.post("/api/eval/team", json=wish)).json()["api_key"]
        return (await gateway.get("/v1/usage", headers={"Authorization": f"Bearer {key}"})).json()["budget_inr"]
    assert await budget_of() == 25 and await budget_of(budget_inr=3) == 3 and await budget_of(budget_inr=0) == 0


async def test_nobody_can_create_thousands_of_teams(gateway, control):
    statuses = [(await control.post("/api/eval/team", json={})).status_code for _ in range(62)]
    assert statuses == [200] * 60 + [429] * 2


async def test_the_control_room_shows_the_platform_budget(gateway, control, api_key):
    await gateway.post("/v1/chat/completions", headers={"Authorization": f"Bearer {api_key}"}, json=ask())
    m = (await control.get("/api/admin/metrics", headers={"Authorization": "Bearer test-viewer-token"})).json()
    assert m["platform"]["budget_inr"] == dataclasses.replace(control_app.state.settings).platform_budget_inr
    assert m["platform"]["spent_inr"] > 0
