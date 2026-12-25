"""The numbers and stories behind the dashboard, read from the filed traces.

Everything here runs in the control plane, away from the hot path. A heavy report can't slow
down a single LLM call.

What the numbers mean:
  errors     status 5xx: we or a provider failed. That's what the error rate counts.
  refused    status 4xx: limits, banned topics, malformed requests. The platform did its job.
  p50 / p95  half / 95 of 100 answered requests were at least this quick.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Request

from tomato.control.access import Caller, check_access, may_read, visible_team
from tomato.gateway.trace import STREAM

router = APIRouter(prefix="/api/admin", dependencies=[Depends(check_access)])

# Window in hours -> width of one column in the chart. Always about 50 to 60 columns.
WINDOWS = {1: timedelta(minutes=1), 24: timedelta(minutes=30), 168: timedelta(hours=3), 720: timedelta(hours=12)}

_ANSWERED = "FILTER (WHERE x.status < 400)"
_STATS = f"""
    count(x.id) AS requests,
    count(x.id) FILTER (WHERE x.status >= 500) AS errors,
    count(x.id) FILTER (WHERE x.status BETWEEN 400 AND 498) AS refused,
    coalesce(sum(x.cost_inr), 0) AS cost_inr,
    coalesce(sum(x.prompt_tokens + x.completion_tokens), 0) AS tokens,
    count(x.id) FILTER (WHERE x.cache = 'hit') AS cache_hits,
    count(x.id) FILTER (WHERE x.cache IN ('hit', 'miss')) AS cache_lookups,
    coalesce(sum(x.saved_inr), 0) AS cache_saved_inr,
    count(x.id) FILTER (WHERE x.fallback AND x.status < 400) AS saved_by_fallback,
    percentile_cont(0.5) WITHIN GROUP (ORDER BY x.latency_ms) {_ANSWERED} AS p50_ms,
    percentile_cont(0.95) WITHIN GROUP (ORDER BY x.latency_ms) {_ANSWERED} AS p95_ms,
    percentile_cont(0.5) WITHIN GROUP (ORDER BY x.overhead_ms) {_ANSWERED} AS overhead_p50_ms,
    percentile_cont(0.95) WITHIN GROUP (ORDER BY x.overhead_ms) {_ANSWERED} AS overhead_p95_ms"""
_WHERE = "x.created_at > now() - $1::interval AND ($2::uuid IS NULL OR x.team_id = $2)"


def _numbers(row: asyncpg.Record) -> dict[str, Any]:
    out = dict(row)
    out["cost_inr"], out["cache_saved_inr"] = float(out["cost_inr"]), float(out["cache_saved_inr"])
    out["tokens"] = int(out["tokens"])
    for name in ("p50_ms", "p95_ms", "overhead_p50_ms", "overhead_p95_ms"):
        out[name] = None if out[name] is None else round(out[name], 1)
    out["error_rate"] = out["errors"] / out["requests"] if out["requests"] else None
    out["cache_hit_rate"] = out["cache_hits"] / out["cache_lookups"] if out["cache_lookups"] else None
    return out


class SharedAnswers:
    """Ten people with the same page open should cost one heavy report, not ten.

    Whoever asks first starts the work. Everybody who asks for the same thing within the next
    few seconds gets the same answer.
    """

    def __init__(self, seconds: float):
        self.seconds = seconds
        self._answers: dict[Any, tuple[float, asyncio.Task]] = {}

    async def get(self, question: Any, work: Callable[[], Awaitable[Any]]) -> Any:
        now = time.monotonic()
        self._answers = {q: (asked, task) for q, (asked, task) in self._answers.items()
                         if not task.done() or now - asked < self.seconds}
        if question not in self._answers:
            self._answers[question] = (now, asyncio.ensure_future(work()))
        # shield: when one visitor closes the page, the others still get their answer.
        return await asyncio.shield(self._answers[question][1])


@router.get("/me")
async def me(request: Request, caller: Annotated[Caller, Depends(check_access)]):
    team = caller.team_id and await request.app.state.pool.fetchval("SELECT name FROM teams WHERE id = $1", caller.team_id)
    return {"role": caller.role, "team": team, "team_id": caller.team_id}


@router.get("/metrics")
async def metrics(request: Request, hours: int = 24, team: UUID | None = None):
    if hours not in WINDOWS:
        raise HTTPException(422, f"hours must be one of {sorted(WINDOWS)}")
    team = visible_team(request, team)
    try:
        return await request.app.state.reports.get((hours, team), lambda: _report(request.app.state, hours, team))
    except asyncpg.QueryCanceledError:
        raise HTTPException(503, "This report took too long. Try a shorter period.") from None


async def _report(state: Any, hours: int, team: UUID | None) -> dict[str, Any]:
    window, step = timedelta(hours=hours), WINDOWS[hours]
    async with state.pool.acquire() as conn:
        # One transaction with one point in time, so that all parts of the page fit together.
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            await conn.execute("SET LOCAL statement_timeout = '15s'")      # no report may block the database
            totals = await conn.fetchrow(f"SELECT {_STATS} FROM traces x WHERE {_WHERE}", window, team)
            teams = await conn.fetch(
                f"SELECT x.team_id, max(x.team_name) AS name, {_STATS} FROM traces x WHERE {_WHERE} "
                "GROUP BY x.team_id ORDER BY cost_inr DESC, requests DESC LIMIT 100", window, team)
            models = await conn.fetch(
                f"SELECT x.provider, x.model, {_STATS} FROM traces x WHERE {_WHERE} AND x.model IS NOT NULL "
                "GROUP BY x.provider, x.model ORDER BY requests DESC", window, team)
            # Empty columns matter in a chart ("nothing happened"), so we start from a list of
            # all points in time and join the traces to it.
            timeline = await conn.fetch(
                f"""SELECT slot AS t, {_STATS}
                    FROM generate_series(date_bin($3::interval, now() - $1::interval, 'epoch'),
                                         date_bin($3::interval, now(), 'epoch'), $3::interval) AS slot
                    LEFT JOIN traces x ON x.created_at >= slot AND x.created_at < slot + $3::interval AND {_WHERE}
                    GROUP BY slot ORDER BY slot""", window, team, step)
            troubles = await conn.fetch(
                f"""SELECT a->>'provider' AS provider, coalesce(a->>'status', 'timeout') AS status, count(*) AS n
                    FROM traces x, jsonb_array_elements(x.attempts) a
                    WHERE {_WHERE} AND NOT (a->>'ok')::boolean AND a->>'reason' IS NULL
                    GROUP BY 1, 2 ORDER BY n DESC""", window, team)
    try:
        waiting = await state.redis.xlen(STREAM)
        month = (await state.budgets.usage("all")).spent_inr
    except Exception:  # noqa: BLE001
        waiting = month = None
    return {
        "hours": hours, "step_seconds": int(step.total_seconds()), "totals": _numbers(totals),
        "teams": [{**_numbers(r), "team_id": str(r["team_id"])} for r in teams],
        "models": [_numbers(r) for r in models],
        "timeline": [{**_numbers(r), "t": r["t"].isoformat()} for r in timeline],
        "provider_troubles": [dict(r) for r in troubles],
        "traces_waiting": waiting,               # notes in the paper tray that nobody has filed yet
        # This month, everybody together. For a single team that is none of its business.
        "platform": None if team else {"spent_inr": month, "budget_inr": state.settings.platform_budget_inr or None},
    }


_SUMMARY = ("id, created_at, team_id, team_name, session_id, route, policy, requested_model, prompt, prompt_version, stream, "
            "provider, model, "
            "status, error_code, prompt_tokens, completion_tokens, cost_inr, latency_ms, first_words_ms, overhead_ms, "
            "cache, saved_inr, fallback, guardrails")
_OUTCOMES = {"ok": "status < 400", "refused": "status BETWEEN 400 AND 498", "failed": "status >= 500"}


def _story(row: asyncpg.Record) -> dict[str, Any]:
    out = dict(row)
    for name in ("attempts", "cache_info", "guardrails", "request", "response"):
        if name in out:
            out[name] = None if out[name] is None else json.loads(out[name])
    out.update(id=str(out["id"]), team_id=str(out["team_id"]), created_at=out["created_at"].isoformat(),
               cost_inr=float(out["cost_inr"]), saved_inr=float(out["saved_inr"]))
    if "key_id" in out:
        out["key_id"] = str(out["key_id"])
    return out


@router.get("/traces")
async def list_traces(request: Request, team: UUID | None = None, outcome: Literal["ok", "refused", "failed"] | None = None,
                      session: str | None = None, before: datetime | None = None, limit: int = 50):
    """The newest first. For the next page, pass the created_at of the last one as `before`."""
    condition = _OUTCOMES[outcome] if outcome else "true"     # one of our own texts, never the client's
    rows = await request.app.state.pool.fetch(
        f"""SELECT {_SUMMARY} FROM traces
            WHERE ($1::uuid IS NULL OR team_id = $1) AND ($2::text IS NULL OR session_id = $2)
              AND ($3::timestamptz IS NULL OR created_at < $3) AND {condition}
            ORDER BY created_at DESC LIMIT $4""", visible_team(request, team), session, before, max(1, min(limit, 200)))
    return {"traces": [_story(r) for r in rows]}


@router.get("/traces/{trace_id}")
async def get_trace(request: Request, trace_id: UUID):
    # The team "Shadow tests" repeats what other teams' customers said. These texts still belong to the team
    # that is being tested. (If it was deleted, nobody owns them any more, and visitors can't read them.)
    row = await request.app.state.pool.fetchrow(
        """SELECT x.*, CASE WHEN t.name = 'Shadow tests' THEN tested.owner ELSE t.owner END AS owner
           FROM traces x LEFT JOIN teams t ON t.id = x.team_id
                LEFT JOIN shadow_tests s ON x.session_id = 'shadow-' || s.id LEFT JOIN teams tested ON tested.id = s.team_id
           WHERE x.id = $1""", trace_id)
    if row is None or visible_team(request, row["team_id"]) != row["team_id"]:
        raise HTTPException(404, "No such trace. (A new one takes a moment to arrive.)")
    return _without_secrets(request.state.caller, _story(row))


def _without_secrets(caller: Caller, story: dict[str, Any]) -> dict[str, Any]:
    story["texts_hidden"] = not may_read(caller, story.pop("owner"))
    if story["texts_hidden"]:
        story["request"] = story["response"] = None
    if caller.role in ("visitor", "team"):        # a company's error message can contain details of our account
        for attempt in story["attempts"]:
            attempt.pop("error", None)
    return story
