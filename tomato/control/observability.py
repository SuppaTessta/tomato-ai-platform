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
from fastapi import APIRouter, Depends, HTTPException, Query, Request

from tomato.control.access import ADMINS, PLATFORM, Caller, check_access, may_read, visible_team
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
# Visitors and automatic tests get teams of their own, hundreds of them. In a report all of them are one line,
# unless somebody asks for one of these teams. The same goes for teams that have been deleted.
_KNOWN = f"$2::uuid IS NOT NULL OR t.owner IN ('{ADMINS}', '{PLATFORM}')"
_TEAM = f"""CASE WHEN {_KNOWN} THEN x.team_id END AS team_id,
            CASE WHEN {_KNOWN} THEN x.team_name WHEN t.owner IS NULL THEN 'Deleted teams' ELSE 'Visitors and tests' END AS name"""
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
        self._answers = {
            q: (asked, task)
            for q, (asked, task) in self._answers.items()
            if not task.done() or now - asked < self.seconds
        }
        if question not in self._answers:
            self._answers[question] = (now, asyncio.ensure_future(work()))
        # shield: when one visitor closes the page, the others still get their answer.
        return await asyncio.shield(self._answers[question][1])


@router.get("/me")
async def me(request: Request, caller: Annotated[Caller, Depends(check_access)]):
    team = caller.team_id and await request.app.state.pool.fetchval(
        "SELECT name FROM teams WHERE id = $1", caller.team_id
    )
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
            await conn.execute("SET LOCAL statement_timeout = '15s'")  # no report may block the database
            totals = await conn.fetchrow(f"SELECT {_STATS} FROM traces x WHERE {_WHERE}", window, team)
            teams = await conn.fetch(
                f"SELECT {_TEAM}, {_STATS} FROM traces x LEFT JOIN teams t ON t.id = x.team_id WHERE {_WHERE} "
                "GROUP BY 1, 2 ORDER BY cost_inr DESC, requests DESC LIMIT 100",
                window,
                team,
            )
            models = await conn.fetch(
                f"SELECT x.provider, x.model, {_STATS} FROM traces x WHERE {_WHERE} AND x.model IS NOT NULL "
                "GROUP BY x.provider, x.model ORDER BY requests DESC",
                window,
                team,
            )
            # Empty columns matter in a chart ("nothing happened"), so we start from a list of
            # all points in time and join the traces to it.
            timeline = await conn.fetch(
                f"""SELECT slot AS t, {_STATS}
                    FROM generate_series(date_bin($3::interval, now() - $1::interval, 'epoch'),
                                         date_bin($3::interval, now(), 'epoch'), $3::interval) AS slot
                    LEFT JOIN traces x ON x.created_at >= slot AND x.created_at < slot + $3::interval AND {_WHERE}
                    GROUP BY slot ORDER BY slot""",
                window,
                team,
                step,
            )
            troubles = await conn.fetch(
                f"""SELECT a->>'provider' AS provider, coalesce(a->>'status', 'timeout') AS status, count(*) AS n
                    FROM traces x, jsonb_array_elements(x.attempts) a
                    WHERE {_WHERE} AND NOT (a->>'ok')::boolean AND a->>'reason' IS NULL
                    GROUP BY 1, 2 ORDER BY n DESC""",
                window,
                team,
            )
    try:
        waiting = await state.redis.xlen(STREAM)
        month = (await state.budgets.usage("all")).spent_inr
    except Exception:  # noqa: BLE001
        waiting = month = None
    return {
        "hours": hours,
        "step_seconds": int(step.total_seconds()),
        "totals": _numbers(totals),
        "teams": [{**_numbers(r), "team_id": r["team_id"] and str(r["team_id"])} for r in teams],
        "models": [_numbers(r) for r in models],
        "timeline": [{**_numbers(r), "t": r["t"].isoformat()} for r in timeline],
        "provider_troubles": [dict(r) for r in troubles],
        "traces_waiting": waiting,  # notes in the paper tray that nobody has filed yet
        # This month, everybody together. For a single team that is none of its business.
        "platform": None if team else {"spent_inr": month, "budget_inr": state.settings.platform_budget_inr or None},
    }


_SUMMARY = ", ".join(
    f"x.{name}"
    for name in (
        "id",
        "created_at",
        "team_id",
        "team_name",
        "session_id",
        "route",
        "policy",
        "requested_model",
        "prompt",
        "prompt_version",
        "stream",
        "provider",
        "model",
        "status",
        "error_code",
        "prompt_tokens",
        "completion_tokens",
        "cost_inr",
        "latency_ms",
        "first_words_ms",
        "overhead_ms",
        "cache",
        "saved_inr",
        "fallback",
        "guardrails",
    )
)
# What was asked: the newest message of the user, shortened. A message is a text, or a list of texts and pictures.
_QUESTION = """(SELECT left(CASE jsonb_typeof(m->'content') WHEN 'string' THEN m->>'content'
                            ELSE (SELECT string_agg(p->>'text', ' ') FROM jsonb_path_query(m, '$.content[*]') p) END, 200)
                FROM jsonb_path_query(x.request, '$.messages[*]') WITH ORDINALITY AS a(m, i)
                WHERE m->>'role' = 'user' ORDER BY i DESC LIMIT 1) AS question"""

# Whose request is it? What a visitor may read depends on the answer, so the list and the single request
# must ask in exactly the same way. The team "Shadow tests" repeats what other teams' customers said. These texts
# still belong to the team that is being tested. (If it was deleted, nobody owns them any more.)
_OWNED_TRACES = """traces x LEFT JOIN teams t ON t.id = x.team_id
    LEFT JOIN shadow_tests s ON x.session_id = 'shadow-' || s.id LEFT JOIN teams tested ON tested.id = s.team_id"""
_OWNER = "CASE WHEN t.name = 'Shadow tests' THEN tested.owner ELSE t.owner END"

# The filters of the list. The keys are what a client may send, the conditions are our own texts.
Outcome = Literal["ok", "refused", "failed"]
_OUTCOMES = {
    None: "true",
    "ok": "x.status < 400",
    "refused": "x.status BETWEEN 400 AND 498",
    "failed": "x.status >= 500",
}
Did = Literal["fallback", "cache", "hidden", "repaired"]
_DID = {
    None: "true",
    "fallback": "x.fallback AND x.status < 400",
    "cache": "x.cache = 'hit'",
    "hidden": "x.guardrails ? 'hidden'",
    "repaired": "x.guardrails->>'json' = 'repaired'",
}
Source = Literal["main", "mine", "strangers", "evals"]
_TESTERS = "('Evals', 'Shadow tests', 'Load test')"  # our own programs that only try things out: too many, and not real
_SOURCES = {
    None: "true",
    "main": f"t.owner IN ('{ADMINS}', '{PLATFORM}', $4) AND x.team_name NOT IN {_TESTERS}",
    "mine": "t.owner = $4",
    "strangers": f"t.owner NOT IN ('{ADMINS}', '{PLATFORM}')",
    "evals": "x.team_name = 'Evals'",
}


def _story(row: asyncpg.Record) -> dict[str, Any]:
    out = dict(row)
    for name in ("attempts", "cache_info", "guardrails", "request", "response"):
        if name in out:
            out[name] = None if out[name] is None else json.loads(out[name])
    out.update(
        id=str(out["id"]),
        team_id=str(out["team_id"]),
        created_at=out["created_at"].isoformat(),
        cost_inr=float(out["cost_inr"]),
        saved_inr=float(out["saved_inr"]),
    )
    if "key_id" in out:
        out["key_id"] = str(out["key_id"])
    return out


@router.get("/traces")
async def list_traces(
    request: Request,
    team: UUID | None = None,
    outcome: Outcome | None = None,
    did: Did | None = None,
    source: Source | None = None,
    session: str | None = None,
    before: datetime | None = None,
    limit: int = 50,
):
    """The newest first. For the next page, pass the created_at of the last one as `before`.
    `did`: what the platform did for the app. `source`: whose requests ("main": of the teams and of the caller)."""
    caller: Caller = request.state.caller
    rows = await request.app.state.pool.fetch(
        f"""SELECT {_SUMMARY}, {_QUESTION}, {_OWNER} AS owner, $4::text AS caller FROM {_OWNED_TRACES}
            WHERE ($1::uuid IS NULL OR x.team_id = $1) AND ($2::text IS NULL OR x.session_id = $2)
              AND ($3::timestamptz IS NULL OR x.created_at < $3) AND {_OUTCOMES[outcome]} AND {_DID[did]} AND {_SOURCES[source]}
            ORDER BY x.created_at DESC LIMIT $5""",
        visible_team(request, team),
        session,
        before,
        caller.name,
        max(1, min(limit, 200)),
    )
    return {"traces": [_without_secrets(caller, _story(r)) for r in rows]}


@router.get("/traces/{trace_id}")
async def get_trace(request: Request, trace_id: UUID, wait: Annotated[float, Query(ge=0, le=5)] = 0):
    """One request in full. A new record travels through the queue first. `wait`: if it isn't there yet, keep
    looking for so many seconds. That is quicker, and kinder to the network, than asking again and again."""
    for look in range(int(wait * 10) + 1):
        if look:
            await asyncio.sleep(0.1)
        row = await request.app.state.pool.fetchrow(
            f"SELECT x.*, {_OWNER} AS owner FROM {_OWNED_TRACES} WHERE x.id = $1", trace_id
        )
        if row and visible_team(request, row["team_id"]) == row["team_id"]:
            return _without_secrets(request.state.caller, _story(row))
    raise HTTPException(404, "No such request. (A new one takes a moment to arrive.)")


# What the asking app has written itself. A stranger could write anything there.
_WRITTEN_BY_THE_APP = (
    "request",
    "response",
    "question",
    "session_id",
    "requested_model",
    "route",
    "prompt",
    "prompt_version",
)


def _without_secrets(caller: Caller, story: dict[str, Any]) -> dict[str, Any]:
    """Everybody may see THAT something was asked, how long it took and what it cost. What was said is
    for the team itself and for people who may see everything. Visitors can also read what our demo
    programs said (the pages of these programs tell them so)."""
    owner = story.pop("owner")
    story.pop("caller", None)
    story["mine"] = caller.role == "visitor" and owner == caller.name
    story["texts_hidden"] = not may_read(caller, owner)
    if story["texts_hidden"]:
        story.update({name: None for name in _WRITTEN_BY_THE_APP if name in story})
        story["guardrails"].pop("json_problems", None)  # they quote the answer
        if topic := story["guardrails"].get("topic"):
            topic["blocked"] = bool(topic["blocked"])  # that it was banned, but not its name
        if owner != ADMINS:
            story["team_name"] = "A visitor" if owner else "A deleted team"
    if caller.role in ("visitor", "team"):  # a company's error message can contain details of our account
        for attempt in story.get("attempts") or []:
            attempt.pop("error", None)
    return story
