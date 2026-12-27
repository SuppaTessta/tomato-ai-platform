"""Who may see what, and who may change what. The demo is open for everybody, so this has to be right."""

import dataclasses
import json
import uuid

import httpx
import pytest

from tomato.control.admin import router as admin_router
from tomato.control.app import app as control_app
from tomato.control.registry import router as registry_router
from tomato.control.shadows import router as shadows_router
from tomato.teams import service_key
from tomato.workers.traces import _INSERT, _row

from .test_agent import agent  # noqa: F401
from .test_observability import shop  # noqa: F401


def person(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


ADMIN, VIEWER = person("test-admin-token"), person("test-viewer-token")


@pytest.fixture
async def visitors(control):
    """Two people who have clicked "Try it without a key"."""
    return [person((await control.post("/api/guest")).json()["key"]) for _ in range(2)]


@pytest.fixture
def call(control):
    async def call(who, method, path, **body) -> httpx.Response:
        return await control.request(method, f"/api/admin{path}", headers=who, json=body or None)

    return call


async def belongings(call, who) -> tuple[str, dict]:
    """Creates one of everything. Returns the name of the prompt and dataset, and the team."""
    name = f"mine-{uuid.uuid4().hex[:8]}"
    made = await call(who, "POST", "/teams", name=name, budget_inr=5)
    assert made.status_code == 201, made.text
    assert (
        await call(who, "PUT", f"/teams/{made.json()['team']['id']}/routes/chat", policy="fastest")
    ).status_code == 200
    assert (await call(who, "POST", "/prompts", name=name, template="One")).status_code == 201
    assert (await call(who, "POST", f"/prompts/{name}/versions", template="Two")).status_code == 201
    assert (await call(who, "PUT", f"/datasets/{name}", examples=[{"input": "x", "expected": "y"}])).status_code == 200
    return name, made.json()["team"]


def every_change(name: str, team: dict, run: str, shadow: str) -> list[tuple[str, str, dict]]:
    """Every request that changes or deletes something that exists already, the big broom last."""
    t, key = f"/teams/{team['id']}", f"/keys/{team['keys'][0]['id']}"
    return [
        ("PATCH", t, {"budget_inr": 6}),
        ("POST", f"{t}/keys", {"name": "second"}),
        ("PATCH", key, {"rpm": 5}),
        ("DELETE", key, {}),
        ("PUT", f"{t}/routes/chat", {"policy": "cheapest"}),
        ("DELETE", f"{t}/routes/chat", {}),
        ("DELETE", f"{t}/cache", {}),
        ("POST", f"/prompts/{name}/versions", {"template": "Three"}),
        ("POST", f"/prompts/{name}/test", {"version": 2, "percent": 10}),
        ("POST", f"/prompts/{name}/live", {"version": 2}),
        ("PUT", f"/datasets/{name}", {"examples": [{"input": "a", "expected": "b"}]}),
        ("POST", f"/evals/{run}/stop", {}),
        ("DELETE", f"/evals/{run}", {}),
        ("POST", f"/shadows/{shadow}/stop", {}),
        ("DELETE", f"/shadows/{shadow}", {}),
        ("DELETE", f"/datasets/{name}", {}),
        ("DELETE", f"/prompts/{name}", {}),
        ("DELETE", t, {}),
    ]


async def test_everybody_may_change_what_is_theirs_and_nothing_else(call, visitors):
    me, somebody_else = visitors
    name, team = await belongings(call, me)
    run = (
        await call(me, "POST", "/evals", prompt=name, dataset=name, versions=[1, 2], models=["mock-a/mock-a-model"])
    ).json()["id"]
    shadow = (await call(me, "POST", "/shadows", team_id=team["id"], model="mock-b/mock-b-model")).json()["id"]
    assert team["locked"] is False
    assert (await call(somebody_else, "GET", f"/teams/{team['id']}")).json()["locked"] is True  # looking is fine
    changes = every_change(name, team, run, shadow)
    for method, path, body in changes:
        for stranger in (somebody_else, VIEWER, person("tmt_made-up"), {}):
            assert (await call(stranger, method, path, **body)).status_code in (401, 403), (method, path)
    for method, path, body in changes:
        reply = await call(me, method, path, **body)
        assert reply.status_code in (200, 201), (method, path, reply.text)

    # If somebody adds a new way to change something, it has to join the list above.
    new_things = {
        "/api/admin/teams",
        "/api/admin/prompts",
        "/api/admin/prompts/{name}/copy",
        "/api/admin/evals",
        "/api/admin/shadows",
    }
    known = {
        (m, r.path)
        for router in (admin_router, registry_router, shadows_router)
        for r in router.routes
        for m in r.methods
        if m != "GET"
    }
    assert len([1 for _, path in known if path not in new_things]) == len(changes)


async def test_visitors_can_not_touch_the_platforms_own_things(call, visitors, agent):  # noqa: F811
    await service_key(control_app.state.pool, "Evals", budget_inr=5)
    for team in await control_app.state.pool.fetch("SELECT id FROM teams WHERE name IN ('Refund agent', 'Evals')"):
        assert (await call(visitors[0], "GET", f"/teams/{team['id']}")).json()["locked"]
        assert (await call(visitors[0], "PATCH", f"/teams/{team['id']}", budget_inr=0)).status_code == 403
    for method, path, body in (
        ("POST", "/prompts/refund-agent/live", {"version": 1}),
        ("DELETE", "/prompts/refund-agent", {}),
        ("PUT", "/datasets/refund-decisions", {"examples": [{"input": "x", "expected": "y"}]}),
    ):
        assert (await call(visitors[0], method, path, **body)).status_code == 403


async def test_a_visitor_can_copy_a_prompt_and_change_the_copy(call, visitors, agent):  # noqa: F811
    name = f"copy-{uuid.uuid4().hex[:8]}"
    copy = await call(visitors[0], "POST", "/prompts/refund-agent/copy", name=name)
    original = (await call(ADMIN, "GET", "/prompts/refund-agent")).json()
    assert copy.status_code == 201 and copy.json()["copied_from"] == "refund-agent" and not copy.json()["locked"]
    assert [v["template"] for v in copy.json()["versions"]] == [v["template"] for v in original["versions"]]
    assert (await call(visitors[0], "POST", f"/prompts/{name}/live", version=1)).json()["live_version"] == 1
    assert (await call(ADMIN, "GET", "/prompts/refund-agent")).json()["live_version"] == original["live_version"]
    assert (await call(visitors[1], "POST", "/prompts/refund-agent/copy", name=name)).status_code == 409
    assert (await call(visitors[1], "POST", "/prompts/not-there/copy", name="x")).status_code == 404


async def test_the_history_says_who_made_a_version_live(call, visitors, agent):  # noqa: F811
    me = (await call(visitors[0], "GET", "/me")).json()["team"]
    name = f"copy-{uuid.uuid4().hex[:8]}"
    await call(visitors[0], "POST", "/prompts/refund-agent/copy", name=name)
    await call(visitors[0], "POST", f"/prompts/{name}/live", version=1)
    after = (await call(ADMIN, "POST", f"/prompts/{name}/live", version=2)).json()
    assert [(h["version"], h["who"]) for h in after["history"]] == [(2, "admin"), (1, me), (2, me)]


async def test_things_of_other_visitors_are_not_in_the_lists(call, visitors, agent):  # noqa: F811
    me, somebody_else = visitors
    name, _ = await belongings(call, me)
    run = (
        await call(me, "POST", "/evals", prompt=name, dataset=name, versions=[1, 2], models=["mock-a/mock-a-model"])
    ).json()
    for path, field, key, wanted in (
        ("/prompts", "prompts", "name", name),
        ("/datasets", "datasets", "name", name),
        ("/evals", "runs", "id", run["id"]),
    ):

        async def found(who, more="", path=path, field=field, key=key, wanted=wanted):
            return next((x for x in (await call(who, "GET", path + more)).json()[field] if x[key] == wanted), None)

        assert (await found(me))["locked"] is False
        assert await found(somebody_else) is None and await found(ADMIN) is None  # they would bury the real ones
        assert (await found(somebody_else, "?strangers=true"))["locked"] is True  # but it is no secret
        assert (await found(ADMIN, "?strangers=true"))["locked"] is False
    assert "refund-agent" in {p["name"] for p in (await call(somebody_else, "GET", "/prompts")).json()["prompts"]}
    assert [r["id"] for r in (await call(me, "GET", f"/evals?prompt={name}")).json()["runs"]] == [run["id"]]


async def test_one_key_opens_both_doors(control, gateway, call):
    """The gateway and the control room, for visitors and for teams made by the test hook."""
    for path, field in (("/api/guest", "key"), ("/api/eval/team", "api_key")):
        key = person((await control.post(path)).json()[field])
        me = (await call(key, "GET", "/me")).json()
        assert me["role"] == "visitor" and me["team"].startswith(("visitor-", "eval-"))
        own = (await call(key, "GET", f"/teams/{me['team_id']}")).json()
        assert not own["locked"] and 0 < own["budget_inr"] <= 25
        assert me["team"] in {t["name"] for t in (await call(key, "GET", "/teams")).json()["teams"]}
        asked = await gateway.post(
            "/v1/chat/completions", headers=key, json={"messages": [{"role": "user", "content": "hi"}]}
        )
        assert asked.status_code == 200
        # A second team belongs to the same visitor, and so does its key.
        second = (await call(key, "POST", "/teams", name=f"second-{uuid.uuid4()}", budget_inr=1)).json()
        assert (
            await call(person(second["api_key"]), "PATCH", f"/teams/{me['team_id']}", budget_inr=2)
        ).status_code == 200
    control_app.state.settings = dataclasses.replace(control_app.state.settings, guest_login=False)
    assert (await control.post("/api/guest")).status_code == 404  # no visitors wanted


async def test_a_visitors_team_can_not_become_expensive(call, visitors, monkeypatch):
    for budget in ({}, {"budget_inr": 5_000}):
        assert (await call(visitors[0], "POST", "/teams", name=f"rich-{uuid.uuid4()}", **budget)).status_code == 422
    team = (await call(visitors[0], "POST", "/teams", name=f"poor-{uuid.uuid4()}", budget_inr=5)).json()["team"]
    for budget in (None, 5_000):
        reply = await control_app_patch(call, visitors[0], team["id"], budget)
        assert reply.status_code == 422
    assert (await call(ADMIN, "PATCH", f"/teams/{team['id']}", budget_inr=5_000)).status_code == 200


async def control_app_patch(call, who, team_id, budget):
    return await call(who, "PATCH", f"/teams/{team_id}", budget_inr=budget, routing_policy="cheapest")


async def test_visitors_can_not_do_expensive_things_a_thousand_times(gateway, call, visitors, monkeypatch):
    monkeypatch.setattr("tomato.control.admin.VISITORS_TEAMS_PER_HOUR", 2)
    replies = [
        await call(who, "POST", "/teams", name=f"t-{uuid.uuid4()}", budget_inr=1) for who in (*visitors, *visitors)
    ]
    assert [r.status_code for r in replies] == [201, 201, 429, 429]  # being a new visitor doesn't help
    assert (await call(ADMIN, "POST", "/teams", name=f"t-{uuid.uuid4()}")).status_code == 201


async def test_people_of_a_team_see_only_their_team(control, call, visitors, shop):  # noqa: F811
    made = (await call(ADMIN, "POST", "/teams", name=f"Desserts {uuid.uuid4()}")).json()
    us, team_id = person(made["api_key"]), made["team"]["id"]
    await control_app.state.pool.execute(
        "UPDATE traces SET team_id = $1 WHERE id = (SELECT id FROM traces ORDER BY created_at DESC LIMIT 1)",
        uuid.UUID(team_id),
    )
    assert (await call(us, "GET", "/me")).json() == {"role": "team", "team": made["team"]["name"], "team_id": team_id}
    assert [t["id"] for t in (await call(us, "GET", "/teams?strangers=true")).json()["teams"]] == [team_id]
    everybody = (await call(ADMIN, "GET", "/traces?limit=200")).json()["traces"]
    ours = (await call(us, "GET", f"/traces?team={shop['pizza']}")).json()[
        "traces"
    ]  # asking for another team doesn't help
    assert len(ours) == 1 < len(everybody) and ours[0]["team_id"] == team_id
    other = next(t for t in everybody if t["team_id"] != team_id)
    assert (await call(us, "GET", f"/traces/{ours[0]['id']}")).status_code == 200
    assert (await call(us, "GET", f"/traces/{other['id']}")).status_code == 404
    assert (await call(us, "GET", f"/teams/{other['team_id']}")).status_code == 404
    numbers = (await call(us, "GET", "/metrics?hours=24")).json()
    assert numbers["totals"]["requests"] == 1 and numbers["platform"] is None
    assert (await call(us, "PATCH", f"/teams/{team_id}", budget_inr=1)).status_code == 403
    assert (await control.post("/mcp", headers=us, json={})).status_code == 403
    await call(ADMIN, "DELETE", f"/keys/{made['team']['keys'][0]['id']}")
    assert (await call(us, "GET", "/me")).status_code == 401  # a revoked key opens nothing


async def test_what_was_said_is_only_for_those_it_concerns(call, visitors):
    pool = control_app.state.pool

    async def trace_of(team_id) -> str:
        t = {
            "id": str(uuid.uuid4()),
            "team_id": str(team_id),
            "team_name": "x",
            "key_id": None,
            "session_id": None,
            "created_at": "2026-12-25T10:00:00+00:00",
            "route": "default",
            "policy": "cheapest",
            "requested_model": "auto",
            "prompt": None,
            "prompt_version": None,
            "stream": False,
            "provider": "p",
            "model": "m",
            "status": 200,
            "error_code": None,
            "prompt_tokens": 1,
            "completion_tokens": 1,
            "cost_inr": 1,
            "latency_ms": 1,
            "first_words_ms": None,
            "overhead_ms": 1,
            "cache": "off",
            "cache_info": None,
            "saved_inr": 0,
            "fallback": True,
            "guardrails": {},
            "attempts": [{"provider": "p", "ok": False, "status": 429, "error": "account 4711 has no money"}],
            "request": {"messages": [{"role": "user", "content": "our secret recipe"}]},
            "response": {"content": "yes"},
        }
        await pool.execute(_INSERT, *_row({"trace": json.dumps(t)}))
        return t["id"]

    me, somebody_else = visitors
    mine = (await call(me, "POST", "/teams", name=f"t-{uuid.uuid4()}", budget_inr=1)).json()
    admins = (await call(ADMIN, "POST", "/teams", name=f"t-{uuid.uuid4()}")).json()
    await service_key(pool, "Evals", budget_inr=5)
    ours = await trace_of(await pool.fetchval("SELECT id FROM teams WHERE name = 'Evals'"))
    for trace, readers, others in (
        (await trace_of(mine["team"]["id"]), (me, ADMIN, VIEWER, person(mine["api_key"])), (somebody_else,)),
        (await trace_of(admins["team"]["id"]), (ADMIN, VIEWER, person(admins["api_key"])), visitors),
        (ours, (*visitors, ADMIN), ()),
    ):  # our demo programs: everybody may read
        for who in readers:
            assert "secret recipe" in (await call(who, "GET", f"/traces/{trace}")).text
        for who in others:
            seen = (await call(who, "GET", f"/traces/{trace}")).json()
            assert seen["texts_hidden"] and seen["request"] is None and seen["cost_inr"] == 1
        for who in visitors:
            assert "4711" not in (await call(who, "GET", f"/traces/{trace}")).text  # details of our account
    assert "4711" in (await call(ADMIN, "GET", f"/traces/{ours}")).text


@pytest.mark.parametrize("field, role", [("admin_token", "admin"), ("viewer_token", "viewer")])
async def test_a_short_key_opens_nothing(control, field, role):
    """Everybody's first guess is "admin"."""

    async def answer_to(key):
        control_app.state.settings = dataclasses.replace(control_app.state.settings, **{field: key})
        return await control.get("/api/admin/me", headers=person(key))

    for key in ("", "change-me", "admin", "only-15-letters"):
        r = await answer_to(key)
        assert r.status_code == 401 and ("shorter than 16" in r.text) is bool(key)  # the owner has to know why
    assert (await answer_to("these-are-16-now")).json()["role"] == role


async def test_a_visitor_can_not_fill_the_disk(call, visitors, monkeypatch):
    """A test set had no limit. 330 MB were full in eight seconds, and Postgres did not start again."""
    me, _ = visitors
    name = f"big-{uuid.uuid4().hex[:8]}"
    big = [{"input": "x" * 250_000, "expected": "y"}]
    assert (await call(me, "PUT", f"/datasets/{name}", examples=big)).status_code == 413
    assert (await call(me, "POST", "/prompts", name=name, template="One")).status_code == 201
    monkeypatch.setattr("tomato.control.registry.VISITORS_ROOM", 1)  # all visitors together
    small = {"examples": [{"input": "x", "expected": "y"}]}
    for method, path, body in (
        ("PUT", f"/datasets/{name}", small),
        ("POST", f"/prompts/{name}/versions", {"template": "Two"}),
        ("POST", f"/prompts/{name}/copy", {"name": f"{name}-2"}),
    ):
        assert (await call(me, method, path, **body)).status_code == 507
        assert (await call(ADMIN, method, path, **body)).status_code < 300  # it is only about visitors
