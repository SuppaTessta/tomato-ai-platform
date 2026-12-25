"""The short answers: is everything healthy, where will the month end, what did the platform do for the teams?

For the top of the overview, and for the public start page. The start page only gets totals: no names
of teams, no texts, nothing that one couldn't tell a stranger.
"""

from __future__ import annotations

import calendar
import math
import time
from datetime import datetime, timedelta
from typing import Any, NamedTuple, cast
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request

from tomato.budgets import IST, TeamUsage
from tomato.config import ProviderConfig
from tomato.control.access import ADMINS, PLATFORM, check_access, visible_team
from tomato.gateway.breaker import CircuitBreaker
from tomato.gateway.latency import LatencyTracker
from tomato.gateway.lookout import Lookout
from tomato.providers import Provider

router = APIRouter(prefix="/api/admin", dependencies=[Depends(check_access)])
public = APIRouter()

SLOT = timedelta(minutes=30)
NEAR = 0.7  # from this share of a limit on, a team is "close to its limit"
PACE_DAYS = 7
PROTECTED_DAYS = 30


# ---------- is everything healthy? ----------


class _Company(NamedTuple):
    """The lookout only wants to know which companies and models there are. It needs no phone line to them."""

    config: ProviderConfig


async def providers_now(state: Any) -> list[dict[str, Any]]:
    """The circuit of each provider, and how quick and how awake its models are. From Redis, so always fresh."""
    companies = state.settings.providers()
    look = await Lookout(state.redis, cast("dict[str, Provider]", {p.name: _Company(p) for p in companies})).look()
    medians = await LatencyTracker(state.redis).medians([f"{p.name}/{m.name}" for p in companies for m in p.models])

    def retry_s(company: str) -> int:  # an open circuit: in how many seconds may somebody try again?
        return max(0, math.ceil(look.open_until.get(company, 0) / 1000 - time.time()))

    return [
        {
            "name": p.name,
            "circuit": CircuitBreaker.state(look.open_until.get(p.name)),
            "retry_s": retry_s(p.name),
            "models": [
                {
                    "name": m.name,
                    "spare": m.spare,
                    "median_ms": medians.get(f"{p.name}/{m.name}"),
                    "resting_s": math.ceil(look.seconds_to_rest(f"{p.name}/{m.name}")),
                }
                for m in p.models
            ],
        }
        for p in companies
    ]


@router.get("/health")
async def health(request: Request):
    """Each provider now, and its calls in the last 24 hours in steps of half an hour. Calls that a chaos
    test or an open circuit prevented are not counted: they say nothing about the provider."""
    state = request.app.state

    async def work() -> dict[str, Any]:
        rows = await state.pool.fetch(
            """SELECT a->>'provider' AS provider, date_bin($1::interval, x.created_at, 'epoch') AS slot, count(*) AS calls,
                      count(*) FILTER (WHERE NOT (a->>'ok')::boolean) AS failed
               FROM traces x, jsonb_array_elements(x.attempts) a
               WHERE x.created_at > now() - interval '24 hours' AND a->>'reason' IS NULL GROUP BY 1, 2""",
            SLOT,
        )
        typical = dict(
            await state.pool.fetch(
                """SELECT a->>'provider', percentile_cont(0.5) WITHIN GROUP (ORDER BY (a->>'latency_ms')::float8)
               FROM traces x, jsonb_array_elements(x.attempts) a
               WHERE x.created_at > now() - interval '24 hours' AND (a->>'ok')::boolean GROUP BY 1"""
            )
        )
        found = {(r["provider"], r["slot"]): (r["calls"], r["failed"]) for r in rows}
        newest = await state.pool.fetchval("SELECT date_bin($1::interval, now(), 'epoch')", SLOT)
        providers = await providers_now(state)
        for p in providers:
            p["slots"] = []
            for i in reversed(range(48)):
                calls, failed = found.get((p["name"], newest - SLOT * i), (0, 0))
                p["slots"].append({"t": (newest - SLOT * i).isoformat(), "calls": calls, "failed": failed})
            p["calls"], p["failed"] = (sum(s[name] for s in p["slots"]) for name in ("calls", "failed"))
            p["p50_ms"] = typical.get(p["name"])
        return {"providers": providers}

    return await state.reports.get("health", work)


# ---------- where will the month end? ----------


def _month(now: datetime) -> tuple[datetime, datetime]:
    first = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return first, first + timedelta(days=calendar.monthrange(now.year, now.month)[1])


def outlook(used: float, per_day: float, limit: float | None, now: datetime) -> dict[str, Any]:
    """If the coming days are like the last seven: where will the month end, and on which day is the limit
    reached? For rupees and for tokens."""
    _, end = _month(now)
    share = runs_out = None
    if limit is not None:
        share = round(used / limit, 4) if limit else 1.0
        days_left = 0.0 if used >= limit else (limit - used) / per_day if per_day > 0 else math.inf
        if days_left < (end - now) / timedelta(days=1):
            runs_out = (now + timedelta(days=days_left)).date().isoformat()
    return {
        "forecast": round(used + per_day * ((end - now) / timedelta(days=1)), 4),
        "share": share,
        "runs_out": runs_out,
    }


async def _spending(state: Any, team: UUID | None) -> tuple[list[dict[str, Any]], dict[UUID, tuple[float, float]]]:
    """The two heavier questions: what did each day of this month cost, and how many rupees and tokens does
    each team need per day?"""
    days = await state.pool.fetch(
        """SELECT (created_at AT TIME ZONE 'Asia/Kolkata')::date AS day, sum(cost_inr)::float8 AS cost_inr FROM traces
           WHERE created_at >= $1 AND ($2::uuid IS NULL OR team_id = $2) GROUP BY 1 ORDER BY 1""",
        _month(datetime.now(IST))[0],
        team,
    )
    # The average of the last seven days, or of fewer if the platform is younger than that.
    age = await state.pool.fetchval("SELECT extract(epoch FROM now() - min(created_at))::float8 / 86400 FROM traces")
    pace = await state.pool.fetch(
        """SELECT team_id, sum(cost_inr)::float8 AS inr, sum(prompt_tokens + completion_tokens)::float8 AS tokens FROM traces
           WHERE created_at > now() - make_interval(days => $1) AND ($2::uuid IS NULL OR team_id = $2) GROUP BY 1""",
        PACE_DAYS,
        team,
    )
    seen = min(PACE_DAYS, max(1.0, age or 1.0))
    return (
        [{"day": d["day"].isoformat(), "cost_inr": round(d["cost_inr"], 4)} for d in days],
        {p["team_id"]: (p["inr"] / seen, p["tokens"] / seen) for p in pace},
    )


def _team_outlook(t: Any, used: TeamUsage, pace: tuple[float, float], now: datetime) -> dict[str, Any]:
    """A team can have two limits. `share` and `runs_out` are about the one that it reaches first."""
    money = outlook(used.spent_inr, pace[0], t["budget_inr"], now)
    tokens = outlook(used.tokens, pace[1], t["token_budget"], now)
    first = min(money, tokens, key=lambda o: (o["runs_out"] or "9999", -(o["share"] or 0)))
    return {
        "id": str(t["id"]),
        "name": t["name"],
        "owner": t["owner"],
        "spent_inr": round(used.spent_inr, 4),
        "budget_inr": t["budget_inr"],
        "forecast_inr": money["forecast"],
        "tokens": used.tokens,
        "token_budget": t["token_budget"],
        "forecast_tokens": round(tokens["forecast"]),
        "share": first["share"],
        "runs_out": first["runs_out"],
        "limit": None if first["share"] is None else "money" if first is money else "tokens",
    }


@router.get("/month")
async def month(request: Request):
    """What this month has cost, what it will cost at the pace of the last seven days, and which teams come
    close to their limits. "Spent" is the gateway's own counter, the one that budgets are checked against.
    People of a team get the same about their own team only."""
    state, name = request.app.state, request.state.caller.name
    only, now = visible_team(request, None), datetime.now(IST)
    days, pace = await state.slow_reports.get(("spending", only), lambda: _spending(state, only))
    rows = await state.pool.fetch(
        """SELECT id, name, owner, budget_inr::float8 AS budget_inr, token_budget FROM teams
           WHERE id = $1 OR ($1::uuid IS NULL AND owner IN ($2, $3, $4)) ORDER BY name LIMIT 200""",
        only,
        ADMINS,
        PLATFORM,
        name,
    )
    try:
        everybody = await state.budgets.usage(str(only or "all"))
        teams = [
            _team_outlook(t, await state.budgets.usage(str(t["id"])), pace.get(t["id"], (0, 0)), now) for t in rows
        ]
    except Exception:  # noqa: BLE001              # Redis is away: say "unknown", never "0"
        raise HTTPException(503, "The counters of this month can't be reached right now.") from None
    budget = rows[0]["budget_inr"] if only else state.settings.platform_budget_inr or None
    per_day = sum(inr for inr, _ in pace.values())
    total = outlook(everybody.spent_inr, per_day, budget, now)
    near = [t for t in teams if (t["share"] or 0) >= NEAR or t["runs_out"]]
    return {
        "period": f"{now:%Y-%m}",
        "ends": (_month(now)[1] - timedelta(days=1)).date().isoformat(),
        "days": days,
        "spent_inr": round(everybody.spent_inr, 4),
        "budget_inr": budget,
        "per_day_inr": round(per_day, 4),
        "forecast_inr": total["forecast"],
        "share": total["share"],
        "runs_out": total["runs_out"],
        "teams": teams,
        "near": sorted(near, key=lambda t: -(t["share"] or 0))[:6],
    }


# ---------- what did the platform do for the teams? ----------


async def protected(conn: Any, window: timedelta, team: UUID | None = None) -> dict[str, Any]:
    """`rescued`: another model answered after a real failure. Tests with the chaos header don't count."""
    row = await conn.fetchrow(
        """SELECT count(*) FILTER (WHERE fallback AND status < 400 AND NOT attempts @> '[{"reason": "chaos"}]') AS rescued,
                  count(*) FILTER (WHERE cache = 'hit') AS from_cache, coalesce(sum(saved_inr), 0)::float8 AS cache_saved_inr,
                  count(*) FILTER (WHERE guardrails ? 'hidden') AS requests_with_details,
                  count(*) FILTER (WHERE error_code = 'blocked_topic') AS banned_topics,
                  count(*) FILTER (WHERE guardrails->>'json' = 'repaired') AS json_repaired,
                  count(*) FILTER (WHERE error_code = 'rate_limit_exceeded') AS too_fast,
                  count(*) FILTER (WHERE error_code = 'budget_exceeded') AS over_budget
           FROM traces WHERE created_at > now() - $1::interval AND ($2::uuid IS NULL OR team_id = $2)""",
        window,
        team,
    )
    hidden = await conn.fetch(
        """SELECT h.key AS kind, sum(h.value::int)::int AS n FROM traces, jsonb_each_text(guardrails->'hidden') h
           WHERE created_at > now() - $1::interval AND ($2::uuid IS NULL OR team_id = $2) GROUP BY 1 ORDER BY 2 DESC""",
        window,
        team,
    )
    return {**dict(row), "hidden": {r["kind"]: r["n"] for r in hidden}}


@router.get("/protected")
async def protected_lately(request: Request):
    """For the overview: the last 30 days, all teams together. People of a team see what was done for them."""
    state, only = request.app.state, visible_team(request, None)
    window = timedelta(days=PROTECTED_DAYS)
    return {
        "days": PROTECTED_DAYS,
        **await state.slow_reports.get(("protected", only), lambda: protected(state.pool, window, only)),
    }


# ---------- the public start page ----------


@public.get("/api/live")
async def live(request: Request):
    """Totals of this very server, for people who have no key. One report for everybody, a few times per minute."""
    state = request.app.state

    async def work() -> dict[str, Any]:
        async with state.pool.acquire() as conn, conn.transaction(readonly=True):
            await conn.execute("SET LOCAL statement_timeout = '5s'")
            day = await conn.fetchrow(
                """SELECT count(*) AS requests, count(DISTINCT team_id) AS teams,
                          percentile_cont(0.95) WITHIN GROUP (ORDER BY overhead_ms) FILTER (WHERE status < 400) AS overhead_p95_ms
                   FROM traces WHERE created_at > now() - interval '24 hours'"""
            )
            saved = await protected(conn, timedelta(days=PROTECTED_DAYS))
            prompt = await conn.fetchrow(
                """SELECT name, live_version, (SELECT max(live_at) FROM prompt_history h WHERE h.prompt = p.name) AS live_since
                   FROM prompts p WHERE name = 'refund-agent'"""
            )
        spent = (await state.budgets.usage("all")).spent_inr
        return {
            "at": datetime.now(IST).isoformat(timespec="seconds"),
            "providers": await providers_now(state),
            "day": dict(day),
            "last_30_days": {**saved, "hidden": sum(saved["hidden"].values())},
            "prompt": prompt and dict(prompt),
            "month": {"spent_inr": round(spent, 2), "budget_inr": state.settings.platform_budget_inr or None},
        }

    return await state.slow_reports.get("live", work)
