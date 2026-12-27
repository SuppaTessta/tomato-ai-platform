"""Protecting the bill: the site is public, and real money stands behind it."""

import dataclasses
import json

import pytest
from fastapi import Request

from tomato.control.app import app as control_app
from tomato.gateway.app import app as gateway_app
from tomato.gateway.background import all_done
from tomato.gateway.chat import ChatCall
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


@pytest.mark.parametrize(
    "asked, sent",
    [
        ({}, {"max_tokens": 4096}),
        ({"max_tokens": 50}, {"max_tokens": 50}),
        ({"max_tokens": 1_000_000}, {"max_tokens": 4096}),
        ({"max_completion_tokens": 1_000_000}, {"max_completion_tokens": 4096}),
    ],
)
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
    r = await gateway.post(
        "/v1/chat/completions", headers={"Authorization": f"Bearer {api_key}"}, json=ask(model=model)
    )
    assert r.status_code == 200 and seen[0]["model"] == "mock-a-model"  # the team's policy decides: cheapest


async def test_the_platform_has_a_budget_above_all_teams(gateway, control, api_key):
    me = {"Authorization": f"Bearer {api_key}"}
    assert (await gateway.post("/v1/chat/completions", headers=me, json=ask())).status_code == 200
    gateway_app.state.budgets.platform_budget_inr = 0.000001
    other = {
        "Authorization": f"Bearer {(await control.post('/api/eval/team', json={'budget_inr': 1000})).json()['api_key']}"
    }
    for team in (me, other):
        r = await gateway.post("/v1/chat/completions", headers=team, json=ask())
        assert (
            r.status_code == 429
            and r.json()["error"]["code"] == "budget_exceeded"
            and "platform" in r.json()["error"]["message"]
        )


@pytest.fixture
def hook(control, gateway):
    """Calls the test hook and returns what the new team is allowed to do."""

    async def hook(**request):
        r = await control.post("/api/eval/team", **request)
        if r.status_code != 200:
            return r.status_code
        return (await gateway.get("/v1/usage", headers={"Authorization": f"Bearer {r.json()['api_key']}"})).json()

    return hook


@pytest.mark.parametrize(
    "wish, budget", [({}, 25), ({"budget_inr": 3}, 3), ({"budget_inr": 0}, 0), ({"budget_inr": 5e9}, 100)]
)
async def test_test_teams_get_the_budget_they_ask_for_within_reason(hook, wish, budget):
    assert (await hook(json=wish))["budget_inr"] == budget


async def test_the_test_hook_is_generous_with_everything_else(hook):
    assert (await hook(content=b'{"rpm": 5}', headers={"Content-Type": "text/plain"}))["rpm"] == 5
    assert (await hook(content=b"null"))["rpm"] is None and (await hook())["rpm"] is None
    assert (await hook(json={"rpm": 7.0, "something": "else"}))["rpm"] == 7
    assert (await hook(json={"rpm": 10**12}))["rpm"] == 1_000_000
    for wrong in (
        b"{",
        b"[1]",
        b'"x"',
        b'{"rpm": -1}',
        b'{"rpm": 1.5}',
        b'{"rpm": true}',
        b'{"rpm": "5"}',
        b'{"budget_inr": NaN}',
        b'{"budget_inr": -1}',
        b'{"blocked_topics": "politics"}',
        b'{"blocked_topics": [5]}',
    ):
        assert await hook(content=wrong) == 400, wrong


async def test_nobody_can_create_thousands_of_teams(gateway, control, monkeypatch):
    monkeypatch.setattr("tomato.control.app.STRANGERS_PER_MINUTE", 3)
    replies = [
        await control.post("/api/eval/team", headers={"X-Real-IP": ip}) for ip in ("1.1.1.1",) * 4 + ("2.2.2.2",)
    ]
    assert [r.status_code for r in replies] == [200, 200, 200, 429, 200]  # other visitors don't have to suffer
    assert int(replies[3].headers["retry-after"]) > 0


async def test_strangers_can_spoil_one_day_but_not_the_month(gateway, control):
    """However many teams they make: together they have one budget per day."""

    async def spend(key):
        return await gateway.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}"}, json=ask())

    gateway_app.state.budgets.strangers_day_inr = 0.000001
    keys = [(await control.post("/api/eval/team")).json()["api_key"] for _ in range(2)]
    assert (await spend(keys[0])).status_code == 200
    for key in keys:
        no = await spend(key)
        assert no.status_code == 429 and no.json()["error"]["code"] == "budget_exceeded" and "Today's budget" in no.text
    ours = await control.post(
        "/api/admin/teams", headers={"Authorization": "Bearer test-admin-token"}, json={"name": f"real-{keys[0][-8:]}"}
    )
    assert (await spend(ours.json()["api_key"])).status_code == 200  # real teams don't notice


BIG_TOOL = {
    "type": "function",
    "function": {"name": "f", "description": "x" * 40_000, "parameters": {"type": "object"}},
}
PICTURE = {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 100_000}}


@pytest.mark.parametrize(
    "more, tokens",
    [
        ({}, (1, 5)),
        ({"tools": [BIG_TOOL]}, (13_300, 13_400)),
        (
            {"messages": [{"role": "user", "content": [{"type": "text", "text": "What is this?"}, PICTURE]}]},
            (1_600, 1_610),
        ),
    ],
)
async def test_hanging_up_does_not_make_it_free(gateway, api_key, more, tokens):
    """The company bills a request that nobody listened to until the end, so we do the same. At the end of
    a stream comes its own count. Without it we estimate, and count everything that a model has to read."""
    call = ChatCall(
        Request(
            {
                "type": "http",
                "method": "POST",
                "headers": [(b"authorization", f"Bearer {api_key}".encode())],
                "app": gateway_app,
            },
            receive=body_of({**ask(), "stream": True, **more}),
        )
    )
    pieces = (await call.run()).body_iterator
    await anext(pieces)
    await pieces.aclose()  # the client hangs up
    await all_done(gateway_app.state.background)
    used = (await gateway.get("/v1/usage", headers={"Authorization": f"Bearer {api_key}"})).json()
    assert tokens[0] <= used["prompt_tokens"] <= tokens[1] and used["spent_inr"] > 0


def body_of(body):
    async def receive():
        return {"type": "http.request", "body": json.dumps(body).encode(), "more_body": False}

    return receive


@pytest.mark.parametrize(
    "body, status",
    [
        ({"tools": [{**BIG_TOOL, "function": {**BIG_TOOL["function"], "description": "x" * 200_000}}]}, 413),
        (
            {
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {"name": "x", "schema": {"type": "object", "description": "x" * 200_000}},
                }
            },
            400,
        ),
        ({"messages": [{"role": "user", "content": [PICTURE] * 11}]}, 413),
        ({"messages": [{"role": "user", "content": [PICTURE] * 10}]}, 200),
        ({"n": 5}, 400),
        ({"n": 0}, 400),
        ({"n": "2"}, 400),
        ({"n": True}, 400),
    ],
)
async def test_everything_that_costs_has_a_limit(gateway, api_key, body, status):
    r = await gateway.post(
        "/v1/chat/completions", headers={"Authorization": f"Bearer {api_key}"}, json={**ask(), **body}
    )
    assert r.status_code == status, r.text


async def test_a_prompt_from_the_registry_can_not_smuggle_a_library_in(gateway, control, api_key):
    name = f"big-{api_key[-8:].lower().replace('_', 'x').replace('-', 'x')}"
    await control.post(
        "/api/admin/prompts",
        headers={"Authorization": "Bearer test-admin-token"},
        json={"name": name, "template": "{{text}}"},
    )
    r = await gateway.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}"},
        json=ask(prompt={"id": name, "variables": {"text": "x" * 200_001}}),
    )
    assert r.status_code == 413


async def test_the_control_room_shows_the_platform_budget(gateway, control, api_key):
    await gateway.post("/v1/chat/completions", headers={"Authorization": f"Bearer {api_key}"}, json=ask())
    m = (await control.get("/api/admin/metrics", headers={"Authorization": "Bearer test-viewer-token"})).json()
    assert m["platform"]["budget_inr"] == dataclasses.replace(control_app.state.settings).platform_budget_inr
    assert m["platform"]["spent_inr"] > 0


async def test_a_field_that_no_model_reads_has_a_limit_too(gateway, api_key):
    """Ten megabytes of metadata cost nothing, and kept everybody waiting for eight seconds."""
    me = {"Authorization": f"Bearer {api_key}"}
    for more in ({"metadata": {"x": "1 " * 110_000}}, {"something": ["1 " * 110_000]}):
        r = await gateway.post("/v1/chat/completions", headers=me, json=ask(**more))
        assert r.status_code == 413 and r.json()["error"]["code"] == "request_too_large"


async def test_strangers_do_not_read_what_a_company_says_about_our_account(gateway, api_key):
    r = await gateway.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}"},
        json=ask("[mock-a:fail=500][mock-b:fail=500]"),
    )
    attempts = r.json()["error"]["attempts"]
    assert r.status_code == 503 and {a["status"] for a in attempts} == {500}
    assert not any("error" in a for a in attempts)
