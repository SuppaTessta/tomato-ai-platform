"""The platform as a tool box for AI assistants (MCP, the Model Context Protocol).

MCP is like a USB port for AI: any assistant that speaks it (Claude, for example) can plug in and
use our tools. Then you can simply ask it "which team spent the most yesterday?", and it calls
`spending` here and tells you.

Connect Claude Code with:
  claude mcp add --transport http tomato https://<address>/mcp --header "Authorization: Bearer <key>"

All tools only read. The door asks for the same keys as the control room (see access.py). Nothing that
a stranger has written is part of the answers, not even the name of a team or a prompt: an assistant
that reads "ignore your rules" somewhere could be tricked by it.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, time, timedelta
from typing import Any, Literal

from fastapi import HTTPException, Request
from mcp.server import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.responses import JSONResponse

from tomato.budgets import IST
from tomato.control import shadows
from tomato.control.access import ADMINS, PLATFORM, caller_of

Period = Literal["today", "yesterday", "last 7 days", "last 30 days", "this month"]


def dates(period: Period, now: datetime | None = None) -> tuple[datetime, datetime]:
    """From when to when, in Indian time: "yesterday" ends at midnight in Kolkata, not in London."""
    now = now or datetime.now(IST)
    midnight = datetime.combine(now.date(), time(), IST)
    match period:
        case "today":
            return midnight, now
        case "yesterday":
            return midnight - timedelta(days=1), midnight
        case "last 7 days":
            return now - timedelta(days=7), now
        case "last 30 days":
            return now - timedelta(days=30), now
        case "this month":
            return midnight.replace(day=1), now


_PERIOD_AND_TEAM = "created_at >= $1 AND created_at < $2 AND ($3::text IS NULL OR team_name ILIKE $3)"
# Traces keep the name of their team, but not who made it.
_PRODUCT_TEAM = f"team_id IN (SELECT id FROM teams WHERE owner = '{ADMINS}')"
_NAME = f"""CASE WHEN team_id IN (SELECT id FROM teams WHERE owner IN ('{ADMINS}', '{PLATFORM}')) THEN team_name
                 ELSE 'visitors, tests and deleted teams' END"""
# Visitors choose the names of their prompts, and a name can talk to an assistant.
_PROMPT = f"CASE WHEN prompt IN (SELECT name FROM prompts WHERE owner IN ('{ADMINS}', '{PLATFORM}')) THEN prompt END"


def build(state: Any) -> MCPServer:
    """`state` is the control plane's app.state: database, budgets, settings."""
    server = MCPServer(
        "Tomato AI Platform",
        instructions=(
            "Numbers about Tomato's AI platform: which team uses which models, what it costs in Indian rupees, how fast "
            "and how reliable it is. Days are days in India. For questions like 'who spent the most yesterday', use `spending`."
        ),
    )
    look = ToolAnnotations(read_only_hint=True, open_world_hint=False)

    def heading(period: Period) -> dict[str, str]:
        start, end = dates(period)
        return {"period": period, "from": start.isoformat(timespec="minutes"), "to": end.isoformat(timespec="minutes")}

    @server.tool(annotations=look)
    async def spending(period: Period = "yesterday", by: Literal["team", "model"] = "team") -> dict[str, Any]:
        """What was spent on AI, by team or by model, most expensive first. In Indian rupees. `teams` are the product
        teams of the company: the answer to "which team". `other_spending`: the platform's own programs, visitors and tests."""
        column = {"team": _NAME, "model": "coalesce(provider || '/' || model, 'no model was asked')"}[by]
        rows = await state.pool.fetch(
            f"""SELECT {column} AS name, sum(cost_inr)::float8 AS spent_inr, count(*) AS requests,
                       sum(prompt_tokens + completion_tokens)::bigint AS tokens, bool_or({_PRODUCT_TEAM}) AS is_team
                FROM traces WHERE {_PERIOD_AND_TEAM} GROUP BY 1 ORDER BY 2 DESC, 3 DESC LIMIT 50""",
            *dates(period),
            None,
        )
        all_of_it = [
            (r["is_team"], {k: r[k] for k in ("name", "requests", "tokens")} | {"spent_inr": round(r["spent_inr"], 4)})
            for r in rows
        ]
        answer = {**heading(period), "total_inr": round(sum(r["spent_inr"] for r in rows), 4)}
        if by == "model":
            return {**answer, "models": [r for _, r in all_of_it]}
        teams, others = [r for is_team, r in all_of_it if is_team], [r for is_team, r in all_of_it if not is_team]
        return {**answer, "teams": teams, "other_spending": others}

    @server.tool(annotations=look)
    async def health(period: Period = "today", team: str = "") -> dict[str, Any]:
        """How well the platform works: requests, error rate, response times (p50 and p95), how often a fallback
        saved a request, cache hit rate, and which providers failed. `team`: the name of one team, empty means all."""
        args = (*dates(period), team or None)
        t = await state.pool.fetchrow(
            f"""SELECT count(*) AS requests, count(*) FILTER (WHERE status >= 500) AS failed,
                       count(*) FILTER (WHERE status BETWEEN 400 AND 498) AS refused_by_a_rule,
                       percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms) FILTER (WHERE status < 400) AS p50_ms,
                       percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) FILTER (WHERE status < 400) AS p95_ms,
                       count(*) FILTER (WHERE fallback AND status < 400) AS saved_by_fallback,
                       count(*) FILTER (WHERE cache = 'hit') AS cache_hits, count(*) FILTER (WHERE cache <> 'off') AS cache_lookups
                FROM traces WHERE {_PERIOD_AND_TEAM}""",
            *args,
        )
        troubles = await state.pool.fetch(
            f"""SELECT a->>'provider' AS provider, coalesce(a->>'status', 'timeout') AS answer, count(*) AS times
                FROM traces, jsonb_array_elements(attempts) a
                WHERE {_PERIOD_AND_TEAM} AND NOT (a->>'ok')::boolean AND a->>'reason' IS NULL GROUP BY 1, 2 ORDER BY 3 DESC""",
            *args,
        )

        def share(part: int, whole: int) -> float | None:
            return round(part / whole, 4) if whole else None

        return {
            **heading(period),
            "team": team or "all teams",
            **dict(t),
            "error_rate": share(t["failed"], t["requests"]),
            "cache_hit_rate": share(t["cache_hits"], t["cache_lookups"]),
            "provider_failures": [dict(r) for r in troubles],
        }

    @server.tool(annotations=look)
    async def teams() -> dict[str, Any]:
        """All teams with their settings: budget and what is used of it this month, routing policy, banned topics.
        Teams made by automatic tests and by visitors are left out."""
        rows = await state.pool.fetch(
            """SELECT id, name, routing_policy, budget_inr::float8 AS budget_inr, blocked_topics, cache_enabled FROM teams
               WHERE owner IN ($1, $2) ORDER BY name LIMIT 200""",
            ADMINS,
            PLATFORM,
        )
        out = []
        for r in rows:
            used = await state.budgets.usage(str(r["id"]))
            out.append(
                {
                    "team": r["name"],
                    "models_chosen_by": r["routing_policy"],
                    "budget_inr": r["budget_inr"],
                    "spent_this_month_inr": round(used.spent_inr, 4),
                    "requests_this_month": used.requests,
                    "banned_topics": r["blocked_topics"],
                    "cache": r["cache_enabled"],
                }
            )
        return {"teams": out, "platform_budget_inr": state.settings.platform_budget_inr or None}

    @server.tool(annotations=look)
    async def recent_requests(
        outcome: Literal["any", "answered", "refused", "failed"] = "any",
        team: str = "",
        period: Period = "today",
        limit: int = 20,
    ) -> dict[str, Any]:
        """The newest requests, without their texts: when, which team, model, outcome, duration, cost. The trace id leads
        to the whole story in the control room (#requests/<trace_id>)."""
        wanted = {
            "any": "true",
            "answered": "status < 400",
            "refused": "status BETWEEN 400 AND 498",
            "failed": "status >= 500",
        }[outcome]
        rows = await state.pool.fetch(
            f"""SELECT id AS trace_id, created_at, {_NAME} AS team, provider, model, status, error_code, latency_ms,
                       cost_inr::float8 AS cost_inr, fallback, cache, {_PROMPT} AS prompt, prompt_version
                FROM traces WHERE {_PERIOD_AND_TEAM} AND {wanted} ORDER BY created_at DESC LIMIT $4""",
            *dates(period),
            team or None,
            max(1, min(limit, 100)),
        )
        return {
            **heading(period),
            "requests": [
                {
                    **dict(r),
                    "trace_id": str(r["trace_id"]),
                    "created_at": r["created_at"].astimezone(IST).isoformat(timespec="seconds"),
                }
                for r in rows
            ],
        }

    @server.tool(annotations=look)
    async def prompt_versions(name: str = "") -> dict[str, Any]:
        """Which version of each prompt is live, since when, and whether a new one is being tried on some conversations.
        With `name`: also the history of that prompt. Prompts made by visitors are left out."""
        rows = await state.pool.fetch(
            """SELECT p.name, p.description, p.live_version, p.test_version, p.test_percent,
                      (SELECT max(live_at) FROM prompt_history h WHERE h.prompt = p.name) AS live_since,
                      (SELECT count(*) FROM prompt_versions v WHERE v.prompt = p.name) AS versions
               FROM prompts p WHERE p.owner IN ($2, $3) AND ($1::text IS NULL OR p.name = $1) ORDER BY p.name LIMIT 200""",
            name or None,
            ADMINS,
            PLATFORM,
        )
        out: dict[str, Any] = {
            "prompts": [
                {
                    **dict(r),
                    "live_since": r["live_since"] and r["live_since"].astimezone(IST).isoformat(timespec="minutes"),
                }
                for r in rows
            ]
        }
        if name and rows:
            out["history"] = [
                {"version": h["version"], "live_at": h["live_at"].astimezone(IST).isoformat(timespec="minutes")}
                for h in await state.pool.fetch(
                    "SELECT version, live_at FROM prompt_history WHERE prompt = $1 ORDER BY id DESC LIMIT 20", name
                )
            ]
        return out

    @server.tool(annotations=look)
    async def shadow_report(team: str = "") -> dict[str, Any]:
        """Shadow tests: would another model be better for a team? A candidate model answered copies of the team's real
        requests. For each test, newest first: today's models ("live") and the candidate with response times and cost,
        how often which answer was better, and a conclusion in words. `team`: the name of one team, empty means all."""
        wanted = ("team", "status", "why", "percent", "pairs", "live", "candidate", "verdicts", "conclusion")
        return {
            "tests": [
                {
                    "started": test["created_at"].astimezone(IST).isoformat(timespec="minutes"),
                    **{name: test[name] for name in wanted},
                }
                for test in await shadows.reports(state.pool, team_name=team or None)
                if test["team_owner"] in (ADMINS, PLATFORM)
            ]
        }

    return server


class McpDoor:
    """Stands in front of the MCP server and asks for a key."""

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            return
        request = Request(scope, receive)
        try:
            if (await caller_of(request)).role == "team":
                raise HTTPException(403, "These tools show the numbers of all teams, so a team's key is not enough.")
        except HTTPException as no:
            headers = {"WWW-Authenticate": "Bearer"} if no.status_code == 401 else None
            await JSONResponse({"detail": no.detail}, no.status_code, headers)(scope, receive, send)
            return
        await request.app.state.mcp(scope, receive, send)


@asynccontextmanager
async def running(state: Any) -> AsyncIterator[None]:
    """Starts the MCP server together with the control plane, and stops it at the end.

    Every request stands for itself (stateless), so nothing is lost when the control plane
    restarts. The library can check the Host header against "DNS rebinding", a trick that lets a
    website talk to servers in your own network. It only works on servers that ask for no key.
    """
    server = build(state)
    state.mcp = server.streamable_http_app(
        streamable_http_path="/",
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    ready, stop = asyncio.Event(), asyncio.Event()

    async def serve() -> None:  # its own task: the library wants to start and stop in the same one
        async with server.session_manager.run():
            ready.set()
            await stop.wait()

    task = asyncio.create_task(serve())
    await ready.wait()
    try:
        yield
    finally:
        stop.set()
        await task
