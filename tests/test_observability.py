"""The dashboard's numbers. We file traces whose totals we know, and compare."""

import json
import uuid
from datetime import UTC, datetime, timedelta
from itertools import pairwise

import pytest

from tomato.control.app import app as control_app
from tomato.workers.traces import _INSERT, _row

ADMIN = {"Authorization": "Bearer test-admin-token"}
VIEWER = {"Authorization": "Bearer test-viewer-token"}


@pytest.fixture
async def shop(control):
    """Two teams with a day whose numbers we can add up by hand."""
    pool = control_app.state.pool
    await pool.execute("DELETE FROM teams WHERE name IN ('Pizza', 'Dosa')")
    pizza, dosa = [
        await pool.fetchval("INSERT INTO teams (name) VALUES ($1) RETURNING id", name) for name in ("Pizza", "Dosa")
    ]

    async def file(team, name, minutes_ago=5, **facts):
        t = {
            "id": str(uuid.uuid4()),
            "team_id": str(team),
            "team_name": name,
            "key_id": None,
            "session_id": None,
            "created_at": (datetime.now(UTC) - timedelta(minutes=minutes_ago)).isoformat(),
            "route": "default",
            "policy": "cheapest",
            "requested_model": "auto",
            "prompt": None,
            "prompt_version": None,
            "stream": False,
            "provider": "mock-a",
            "model": "m1",
            "status": 200,
            "error_code": None,
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "cost_inr": 1.0,
            "latency_ms": 100,
            "first_words_ms": None,
            "overhead_ms": 2,
            "cache": "off",
            "cache_info": None,
            "saved_inr": 0,
            "fallback": False,
            "attempts": [],
            "guardrails": {},
            "request": None,
            "response": None,
            **facts,
        }
        await pool.execute(_INSERT, *_row({"trace": json.dumps(t)}))
        return t["id"]

    for i in range(1, 21):  # 100, 200, ... 2000 ms
        await file(pizza, "Pizza", latency_ms=i * 100, overhead_ms=i)
    await file(
        pizza,
        "Pizza",
        status=503,
        cost_inr=0,
        latency_ms=99_999,
        provider=None,
        model=None,
        attempts=[
            {"provider": "mock-a", "ok": False, "status": 503},
            {"provider": "mock-b", "ok": False, "error": "no answer"},
            {"provider": "mock-c", "ok": False, "reason": "circuit_open"},
        ],
    )
    await file(pizza, "Pizza", status=429, cost_inr=0, provider=None, model=None)
    await file(pizza, "Pizza", minutes_ago=60 * 30, cost_inr=500)  # yesterday: outside the 24 hours
    for cache in ("hit", "miss", "miss", "miss"):
        await file(dosa, "Dosa", cost_inr=10, cache=cache, model="m2", fallback=cache == "hit", session_id="run-1")
    yield {"pizza": str(pizza), "dosa": str(dosa), "file": file}
    await pool.execute("DELETE FROM traces WHERE team_id = ANY($1::uuid[])", [pizza, dosa])


async def numbers(control, **query):
    r = await control.get("/api/admin/metrics", params=query, headers=VIEWER)
    assert r.status_code == 200, r.text
    return r.json()


async def test_latency_errors_and_spend_of_one_team(control, shop):
    t = (await numbers(control, team=shop["pizza"]))["totals"]
    assert (t["requests"], t["errors"], t["refused"]) == (22, 1, 1)
    assert t["error_rate"] == 1 / 22  # refusals are not errors
    assert t["cost_inr"] == 20.0 and t["tokens"] == 22 * 15
    assert t["p50_ms"] == 1050 and t["p95_ms"] == 1905  # the failed request doesn't count here
    assert t["overhead_p95_ms"] == 19.0 or abs(t["overhead_p95_ms"] - 19.05) < 0.1


async def test_teams_are_ordered_by_spend(control, shop):
    mine = [t for t in (await numbers(control))["teams"] if t["team_id"] in (shop["pizza"], shop["dosa"])]
    assert [(t["name"], t["cost_inr"]) for t in mine] == [("Dosa", 40.0), ("Pizza", 20.0)]


async def test_cache_and_fallback(control, shop):
    t = (await numbers(control, team=shop["dosa"]))["totals"]
    assert t["cache_hit_rate"] == 0.25 and t["saved_by_fallback"] == 1
    assert (await numbers(control, team=shop["pizza"]))["totals"]["cache_hit_rate"] is None  # never used: not "0 %"


async def test_provider_troubles_count_real_failures_only(control, shop):
    found = (await numbers(control, team=shop["pizza"]))["provider_troubles"]
    assert {(t["provider"], t["status"], t["n"]) for t in found} == {("mock-a", "503", 1), ("mock-b", "timeout", 1)}


@pytest.mark.parametrize("hours, yesterday_counts", [(1, False), (24, False), (168, True), (720, True)])
async def test_the_timeline_has_no_gaps_and_adds_up(control, shop, hours, yesterday_counts):
    m = await numbers(control, team=shop["pizza"], hours=hours)
    assert 40 <= len(m["timeline"]) <= 62
    times = [datetime.fromisoformat(x["t"]) for x in m["timeline"]]
    assert {(b - a).total_seconds() for a, b in pairwise(times)} == {m["step_seconds"]}
    assert sum(x["requests"] for x in m["timeline"]) == m["totals"]["requests"] == 22 + yesterday_counts


async def test_an_empty_dashboard_has_no_invented_numbers(control):
    m = await numbers(control, team=str(uuid.uuid4()))
    assert m["totals"]["requests"] == 0 and m["totals"]["p95_ms"] is None and m["totals"]["error_rate"] is None
    assert m["teams"] == []


async def test_finding_traces(control, shop):
    async def find(**q):
        return (await control.get("/api/admin/traces", params=q, headers=VIEWER)).json()["traces"]

    assert [t["status"] for t in await find(team=shop["pizza"], outcome="failed")] == [503]
    assert [t["status"] for t in await find(team=shop["pizza"], outcome="refused")] == [429]
    assert len(await find(team=shop["dosa"], session="run-1")) == 4
    first = await find(team=shop["pizza"], limit=10)
    second = await find(team=shop["pizza"], limit=200, before=first[-1]["created_at"])
    assert len(first) == 10 and len(second) == 13 and not {t["id"] for t in first} & {t["id"] for t in second}


async def test_one_trace_in_full(control, shop):
    trace_id = await shop["file"](shop["pizza"], "Pizza", request={"messages": [{"role": "user", "content": "hi"}]})
    t = (await control.get(f"/api/admin/traces/{trace_id}", headers=VIEWER)).json()
    assert t["request"]["messages"][0]["content"] == "hi" and t["attempts"] == []
    assert (await control.get(f"/api/admin/traces/{uuid.uuid4()}", headers=VIEWER)).status_code == 404


async def test_a_viewer_may_look_but_not_touch(control, shop):
    assert (await control.get("/api/admin/me", headers=VIEWER)).json()["role"] == "viewer"
    assert (await control.get("/api/admin/me", headers=ADMIN)).json()["role"] == "admin"
    assert (await control.get("/api/admin/teams", headers=VIEWER)).status_code == 200
    for method, path in (
        ("POST", "/api/admin/teams"),
        ("PATCH", f"/api/admin/teams/{uuid.uuid4()}"),
        ("DELETE", f"/api/admin/keys/{uuid.uuid4()}"),
    ):
        assert (await control.request(method, path, headers=VIEWER, json={"name": "x"})).status_code == 403
    for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": "Bearer "}):
        assert (await control.get("/api/admin/metrics", headers=headers)).status_code == 401


async def test_bad_questions(control):
    assert (await control.get("/api/admin/metrics?hours=5", headers=VIEWER)).status_code == 422
    assert (await control.get("/api/admin/traces?outcome=' OR 1=1", headers=VIEWER)).status_code == 422
