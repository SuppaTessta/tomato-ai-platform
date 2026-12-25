"""The short answers on top of the overview, and the public start page."""

import asyncio
import json
import uuid
from datetime import UTC, datetime

import pytest

from tomato.budgets import IST
from tomato.control.app import app as control_app
from tomato.control.summary import outlook
from tomato.teams import service_key

from .test_observability import ADMIN, VIEWER, shop  # noqa: F401
from .test_roles import call, person, visitors  # noqa: F401

NOON = datetime(2026, 12, 21, 12, 0, tzinfo=IST)  # ten and a half days before the end of the month


@pytest.mark.parametrize(
    "used, per_day, limit, forecast, share, runs_out",
    [
        (100, 10, None, 205, None, None),
        (100, 10, 400, 205, 0.25, None),  # the money lasts
        (100, 10, 150, 205, 0.6667, "2026-12-26"),  # five more days
        (160, 10, 150, 265, 1.0667, "2026-12-21"),  # over the limit already
        (0, 0, 0, 0, 1.0, "2026-12-21"),  # nothing allowed
        (5, 0, 10, 5, 0.5, None),  # nobody asks any more
    ],
)
def test_where_the_month_ends(used, per_day, limit, forecast, share, runs_out):
    assert outlook(used, per_day, limit, NOON) == {"forecast": forecast, "share": share, "runs_out": runs_out}


async def test_the_month_and_who_is_close_to_a_limit(control, call, shop):  # noqa: F811
    await control_app.state.redis.flushdb()
    await call(ADMIN, "PATCH", f"/teams/{shop['pizza']}", budget_inr=100, token_budget=1000)
    key = (await call(ADMIN, "POST", f"/teams/{shop['pizza']}/keys", name="kitchen")).json()["api_key"]
    await control_app.state.budgets.record({"team_id": shop["pizza"]}, 20, 600, 350)
    everybody = (await call(ADMIN, "GET", "/month")).json()
    assert everybody["spent_inr"] == 20 and everybody["forecast_inr"] > 20 and everybody["days"]
    ours = (await call(person(key), "GET", "/month")).json()  # only this team, whatever other tests have left behind
    assert [(t["name"], t["spent_inr"], t["share"], t["limit"]) for t in ours["near"]] == [
        ("Pizza", 20, 0.95, "tokens")
    ]  # 20% of the money, 95% of the tokens


async def test_people_of_a_team_see_only_their_own_month(call, shop):  # noqa: F811
    key = (await call(ADMIN, "POST", f"/teams/{shop['dosa']}/keys", name="kitchen")).json()["api_key"]
    await control_app.state.budgets.record({"team_id": shop["pizza"]}, 20, 600, 350)
    month = (await call(person(key), "GET", "/month")).json()
    assert [t["name"] for t in month["teams"]] == ["Dosa"] and month["spent_inr"] == 0
    assert sum(d["cost_inr"] for d in month["days"]) == pytest.approx(40)


async def test_visitors_are_one_line_in_the_reports(call, visitors, shop):  # noqa: F811
    me = (await call(visitors[0], "GET", "/me")).json()
    await shop["file"](uuid.UUID(me["team_id"]), "a rude name", cost_inr=3)
    await shop["file"](uuid.uuid4(), "gone", cost_inr=2)
    names = [t["name"] for t in (await call(ADMIN, "GET", "/metrics?hours=24")).json()["teams"]]
    assert {"Pizza", "Dosa", "Visitors and tests", "Deleted teams"} <= set(names) and "a rude name" not in names
    alone = (await call(ADMIN, "GET", f"/metrics?hours=24&team={me['team_id']}")).json()["teams"]
    assert [(t["name"], t["cost_inr"]) for t in alone] == [("a rude name", 3)]  # if somebody asks for exactly this team


async def test_the_list_says_what_was_asked_only_to_those_it_concerns(call, visitors, shop):  # noqa: F811
    me = (await call(visitors[0], "GET", "/me")).json()
    asked = {
        "request": {
            "messages": [
                {"role": "user", "content": "old"},
                {"role": "assistant", "content": "?"},
                {
                    "role": "user",
                    "content": [{"type": "text", "text": "Where is"}, {"type": "text", "text": "my dosa?"}],
                },
            ]
        }
    }
    trace = await shop["file"](
        uuid.UUID(me["team_id"]),
        "a rude name",
        minutes_ago=-1,
        requested_model="rude",
        session_id="rude",
        **asked,
        guardrails={"topic": {"blocked": "rude", "checked_by": "words"}, "json_problems": ["rude"]},
    )

    async def seen(who, path="?source=strangers&limit=1"):
        return (await call(who, "GET", f"/traces{path}")).json()["traces"][0]

    assert (await seen(visitors[0]))["question"] == "Where is my dosa?" and (await seen(visitors[0]))["mine"]
    assert (await seen(ADMIN))["question"] == "Where is my dosa?"
    assert (await seen(visitors[0], "?source=mine"))["id"] == (await seen(visitors[0], "?source=main"))["id"] == trace
    theirs = await seen(visitors[1])
    assert (
        theirs["id"] == trace
        and theirs["texts_hidden"]
        and theirs["team_name"] == "A visitor"
        and "rude" not in json.dumps(theirs)
    )
    assert "rude" not in (await call(visitors[1], "GET", f"/traces/{trace}")).text
    assert trace not in {t["id"] for t in (await call(visitors[1], "GET", "/traces?source=main")).json()["traces"]}


async def test_filters_by_what_the_platform_did(call, shop):  # noqa: F811
    async def found(did):
        return {t["id"] for t in (await call(VIEWER, "GET", f"/traces?limit=200&did={did}")).json()["traces"]}

    phone = await shop["file"](shop["pizza"], "Pizza", guardrails={"hidden": {"PHONE": 2}, "json": "repaired"})
    saved = await shop["file"](
        shop["pizza"], "Pizza", fallback=True, cache="hit", attempts=[{"ok": False, "status": 503}]
    )
    drill = await shop["file"](shop["pizza"], "Pizza", fallback=True, attempts=[{"ok": False, "reason": "chaos"}])
    assert phone in await found("hidden") & await found("repaired") and saved in await found("fallback") & await found(
        "cache"
    )
    await call(ADMIN, "PATCH", f"/teams/{shop['pizza']}", budget_inr=5)
    ours = person((await call(ADMIN, "POST", f"/teams/{shop['pizza']}/keys", name="ours")).json()["api_key"])
    done = (await call(ours, "GET", "/protected")).json()  # people of a team: their own team only
    assert done["hidden"] == {"PHONE": 2} and done["json_repaired"] == 1 and done["from_cache"] == 1
    assert done["rescued"] == 1 and drill in await found("fallback")  # a fire drill is not a rescue
    everybody = (await call(VIEWER, "GET", "/protected")).json()
    assert everybody["days"] == 30 and everybody["from_cache"] > done["from_cache"]  # Dosa has one, too


async def test_our_own_tests_do_not_bury_the_real_requests(call, shop):  # noqa: F811
    await service_key(control_app.state.pool, "Evals", budget_inr=5)
    evals = await control_app.state.pool.fetchval("SELECT id FROM teams WHERE name = 'Evals'")
    trace = await shop["file"](evals, "Evals", minutes_ago=-1)

    async def newest(source):
        return (await call(VIEWER, "GET", f"/traces?limit=1&source={source}")).json()["traces"][0]["id"]

    assert await newest("evals") == trace != await newest("main")


async def test_the_server_waits_for_a_fresh_record(call, visitors, shop):  # noqa: F811
    trace = str(uuid.uuid4())
    asked = asyncio.create_task(call(VIEWER, "GET", f"/traces/{trace}?wait=3"))
    await asyncio.sleep(0.15)
    await shop["file"](shop["pizza"], "Pizza", id=trace)
    assert (await asked).json()["id"] == trace
    assert (await call(VIEWER, "GET", f"/traces/{uuid.uuid4()}?wait=0.2")).status_code == 404
    assert (await call(VIEWER, "GET", f"/traces/{trace}?wait=60")).status_code == 422


async def test_health_counts_real_calls(call, shop):  # noqa: F811
    async def providers():
        return {p["name"]: p for p in (await call(VIEWER, "GET", "/health")).json()["providers"]}

    await control_app.state.pool.execute("DELETE FROM traces")
    quiet = (await providers())["mock-a"]
    assert (quiet["circuit"], quiet["retry_s"], quiet["calls"], quiet["p50_ms"], len(quiet["slots"])) == (
        "closed",
        0,
        0,
        None,
        48,
    )
    await control_app.state.redis.set("cb:mock-b:open_until", datetime.now(UTC).timestamp() * 1000 + 60_000)
    await shop["file"](
        shop["pizza"],
        "Pizza",
        attempts=[
            {"provider": "mock-a", "ok": False, "status": 503, "latency_ms": 30},
            {"provider": "mock-a", "ok": False, "reason": "chaos"},
            *({"provider": "mock-b", "ok": True, "latency_ms": ms} for ms in (100, 700, 900)),
        ],
    )
    now = await providers()
    await control_app.state.redis.delete("cb:mock-b:open_until")
    assert (now["mock-a"]["calls"], now["mock-a"]["failed"], now["mock-a"]["p50_ms"]) == (1, 1, None)
    assert (now["mock-b"]["calls"], now["mock-b"]["failed"], now["mock-b"]["p50_ms"]) == (3, 0, 700)
    assert now["mock-b"]["circuit"] == "open" and 55 <= now["mock-b"]["retry_s"] <= 60


async def test_the_start_page_tells_strangers_only_totals(control, shop):  # noqa: F811
    live = await control.get("/api/live")  # without any key
    assert live.status_code == 200 and live.json()["day"]["requests"] >= 26
    assert "Pizza" not in live.text and "team_name" not in live.text
    assert (await control.get("/docs")).headers["location"] == "/#connect"


async def test_a_visitor_gets_what_the_playground_needs(control, call):  # noqa: F811
    made = (await control.post("/api/guest")).json()
    team = (await call(person(made["key"]), "GET", f"/teams/{made['team_id']}")).json()
    assert team["name"] == made["team"] and team["blocked_topics"] == ["politics"]
    assert {(r["name"], r["policy"]) for r in team["routes"]} == {
        ("fastest", "fastest"),
        ("best-quality", "best_quality"),
    }
