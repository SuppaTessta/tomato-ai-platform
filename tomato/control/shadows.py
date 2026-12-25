"""Shadow tests: the admin side. Start one, stop it, read its report.

"What if this team used the other model?" Before anybody switches, a candidate model answers copies of the
team's real requests (workers/shadows.py). The report says what would change: price, speed, quality.
"""

from __future__ import annotations

from typing import Any, Literal, get_args
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import Field

from tomato.control.access import check_access, may_change, may_read, must_own, not_too_often, visible_team
from tomato.control.registry import Form, list_models
from tomato.teams import announce_change
from tomato.workers.shadows import TEAM

router = APIRouter(prefix="/api/admin/shadows", dependencies=[Depends(check_access)])

Verdict = Literal["same", "candidate", "live", "unclear", "no_answer"]  # "candidate" and "live": who was better
VERDICTS: tuple[Verdict, ...] = get_args(Verdict)
ENOUGH = 20  # judged pairs. With fewer, two or three lucky answers change the whole picture


class TestIn(Form):
    team_id: UUID
    model: str
    percent: int = Field(default=100, ge=1, le=100)  # of the team's fresh answers
    pairs: int = Field(default=50, ge=1, le=500)  # then the test ends by itself


# ---------- the report ----------

# Both sides are measured with the same questions: those that the candidate has answered.
_REPORT = f"""
    SELECT s.*, t.name AS team, t.owner AS team_owner, count(r.verdict) AS pairs,
           {", ".join(f"count(*) FILTER (WHERE r.verdict = '{v}') AS {v}" for v in VERDICTS)},
           array_agg(DISTINCT r.live_model) FILTER (WHERE r.live_model IS NOT NULL) AS live_models,
           percentile_cont(0.5) WITHIN GROUP (ORDER BY r.live_latency_ms) FILTER (WHERE r.candidate_latency_ms IS NOT NULL) AS live_p50_ms,
           percentile_cont(0.95) WITHIN GROUP (ORDER BY r.live_latency_ms) FILTER (WHERE r.candidate_latency_ms IS NOT NULL) AS live_p95_ms,
           avg(r.live_cost_inr) FILTER (WHERE r.candidate_cost_inr IS NOT NULL)::float8 * 1000 AS live_cost_of_1000,
           percentile_cont(0.5) WITHIN GROUP (ORDER BY r.candidate_latency_ms) AS candidate_p50_ms,
           percentile_cont(0.95) WITHIN GROUP (ORDER BY r.candidate_latency_ms) AS candidate_p95_ms,
           avg(r.candidate_cost_inr)::float8 * 1000 AS candidate_cost_of_1000
    FROM shadow_tests s JOIN teams t ON t.id = s.team_id LEFT JOIN shadow_results r ON r.test_id = s.id
    WHERE ($1::uuid IS NULL OR s.id = $1) AND ($2::uuid IS NULL OR s.team_id = $2) AND ($3::text IS NULL OR t.name ILIKE $3)
    GROUP BY s.id, t.id ORDER BY s.created_at DESC LIMIT 50"""


async def reports(
    pool: asyncpg.Pool, test_id: UUID | None = None, team_id: UUID | None = None, team_name: str | None = None
) -> list[dict[str, Any]]:
    """The newest tests, each with its numbers and a conclusion."""
    return [_view(row) for row in await pool.fetch(_REPORT, test_id, team_id, team_name)]


def _view(r: asyncpg.Record) -> dict[str, Any]:
    def side(name: str) -> dict[str, Any]:
        numbers = {
            "p50_ms": r[f"{name}_p50_ms"],
            "p95_ms": r[f"{name}_p95_ms"],
            "cost_of_1000_inr": r[f"{name}_cost_of_1000"],
        }
        return {what: None if number is None else round(number, 2) for what, number in numbers.items()}

    test = {
        name: r[name]
        for name in (
            "id",
            "team_id",
            "team",
            "team_owner",
            "owner",
            "model",
            "percent",
            "wanted",
            "status",
            "why",
            "created_at",
            "ended_at",
            "pairs",
        )
    }
    # Only answered requests are copied. So today's share of missing answers is not 0, it is unknown.
    live = {"models": r["live_models"] or [], **side("live"), "no_answer_share": None}
    candidate = {
        "models": [r["model"]],
        **side("candidate"),
        "no_answer_share": r["no_answer"] / r["pairs"] if r["pairs"] else None,
    }
    verdicts: dict[str, int] = {v: r[v] for v in VERDICTS}
    return {
        **test,
        "live": live,
        "candidate": candidate,
        "verdicts": verdicts,
        "conclusion": conclusion(r["model"], live, candidate, verdicts),
    }


def conclusion(model: str, live: dict[str, Any], candidate: dict[str, Any], verdicts: dict[str, int]) -> str:
    """The report in two sentences. Plain rules write them, not a model, so they can't flatter anybody."""
    good = verdicts["same"] + verdicts["candidate"]
    judged = good + verdicts["live"]
    silent = (
        f" It gave no answer to {verdicts['no_answer']} of {sum(verdicts.values())} requests."
        if verdicts["no_answer"]
        else ""
    )
    if judged < ENOUGH:
        return f"Judged pairs so far: {judged}. That is too little to decide, {ENOUGH} are the minimum.{silent}"
    quality = f"In {good} of {judged} pairs its answer was as good or better.{silent}"
    if candidate["cost_of_1000_inr"] is None:  # nothing but broken JSON: there is no price
        return quality
    return f"{model.split('/', 1)[1]} would {_price(live, candidate)} and {_speed(live, candidate)}. {quality}"


def _price(live: dict[str, Any], candidate: dict[str, Any]) -> str:
    today, then = live["cost_of_1000_inr"], candidate["cost_of_1000_inr"]
    if not today:
        return "cost more, because today's answers are free," if then else "be free, like today"
    ratio = then / today
    if 0.95 <= ratio <= 1.05:
        return "cost about the same"
    if ratio >= 2:
        return f"cost {ratio:.2g} times as much"
    return f"cost {abs(1 - ratio):.0%} {'less' if ratio < 1 else 'more'}"


def _speed(live: dict[str, Any], candidate: dict[str, Any]) -> str:
    seconds = (live["p50_ms"] - candidate["p50_ms"]) / 1000
    if abs(seconds) < 0.1:
        return "be about as fast"
    return f"answer {abs(seconds):.1f} s {'sooner' if seconds > 0 else 'later'}"


# ---------- the endpoints ----------


async def _find(request: Request, test_id: UUID) -> dict[str, Any]:
    found = await reports(request.app.state.pool, test_id=test_id)
    if not found or visible_team(request, found[0]["team_id"]) != found[0]["team_id"]:
        raise HTTPException(404, "No such shadow test.")
    return {**found[0], "locked": not may_change(request, found[0]["owner"])}


@router.get("")
async def list_tests(request: Request):
    return {"tests": await reports(request.app.state.pool, team_id=visible_team(request, None))}


@router.post("", status_code=201)
async def start_test(request: Request, body: TestIn):
    pool = request.app.state.pool
    team = await pool.fetchrow("SELECT name, owner FROM teams WHERE id = $1", body.team_id)
    if team is None:
        raise HTTPException(404, "No such team.")
    must_own(request, team["owner"], team["name"])
    if team["name"] == TEAM:  # it asks the candidates. Copies of its requests would be copied again, without end
        raise HTTPException(422, f"The team '{TEAM}' does the testing, so it can't be tested itself.")
    models = (await list_models(request))["models"]
    if body.model not in models:
        raise HTTPException(422, f"Unknown model: {body.model}. Choose one of these: {', '.join(models)}")
    await not_too_often(request, "shadow tests", 10)
    try:
        test_id = await pool.fetchval(
            "INSERT INTO shadow_tests (team_id, model, percent, wanted, owner) VALUES ($1, $2, $3, $4, $5) RETURNING id",
            body.team_id,
            body.model,
            body.percent,
            body.pairs,
            request.state.caller.name,
        )
    except asyncpg.UniqueViolationError:
        raise HTTPException(
            409, f"'{team['name']}' already has a running shadow test. Stop it first, or wait for its end."
        ) from None
    await announce_change(request.app.state.redis)  # the gateway starts copying at the next request
    return await _find(request, test_id)


@router.get("/{test_id}")
async def get_test(request: Request, test_id: UUID, verdict: Verdict | None = None):
    """The numbers, and every single pair, so that nobody has to believe a percentage."""
    test = await _find(request, test_id)
    pairs = [
        dict(r)
        for r in await request.app.state.pool.fetch(
            """SELECT trace_id, created_at, question, live_model, live_answer, live_latency_ms, live_cost_inr::float8 AS live_cost_inr,
                  candidate_answer, candidate_latency_ms, candidate_cost_inr::float8 AS candidate_cost_inr, candidate_trace_id, verdict, why
           FROM shadow_results WHERE test_id = $1 AND ($2::text IS NULL OR verdict = $2) ORDER BY created_at DESC""",
            test_id,
            verdict,
        )
    ]
    texts_hidden = not may_read(request.state.caller, test["team_owner"])
    if texts_hidden:
        pairs = [{**p, "question": None, "live_answer": None, "candidate_answer": None, "why": None} for p in pairs]
    return {**test, "texts_hidden": texts_hidden, "results": pairs}


@router.post("/{test_id}/stop")
async def stop_test(request: Request, test_id: UUID):
    test = await _find(request, test_id)
    must_own(request, test["owner"], f"shadow test of {test['team']}")
    await request.app.state.pool.execute(
        "UPDATE shadow_tests SET status = 'stopped', ended_at = now() WHERE id = $1 AND status = 'running'", test_id
    )
    await announce_change(request.app.state.redis)
    return await _find(request, test_id)


@router.delete("/{test_id}")
async def delete_test(request: Request, test_id: UUID):
    test = await _find(request, test_id)
    must_own(request, test["owner"], f"shadow test of {test['team']}")
    if test["status"] == "running":
        raise HTTPException(409, "This test is still running. Stop it first.")
    await request.app.state.pool.execute("DELETE FROM shadow_tests WHERE id = $1", test_id)  # its pairs go with it
    return {"deleted": test_id}
