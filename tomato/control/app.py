"""The control plane: where teams, keys, budgets, policies and prompts are managed.

It is NOT on the hot path. If it is slow or briefly down, LLM calls through the
gateway keep working, because the gateway reads what it needs from the
database directly.

Endpoints:
  /                          the control room: the web page in tomato/control/static
  /api/admin/...             everything that needs a key. Who may do what: access.py
  /mcp                       the dashboard's numbers for AI assistants
  GET  /api/live             a few totals for the start page, for everybody
  POST /api/guest            a small team for a visitor       (needs GUEST_LOGIN)
  POST /api/eval/team        test hook: create a team + key   (needs EVAL_HOOKS_ENABLED)
  GET  /api/eval/providers   test hook: provider names        (needs EVAL_HOOKS_ENABLED)
  GET  /healthz
"""

from __future__ import annotations

import json
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import UUID

import redis.asyncio as aioredis
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from tomato.budgets import BudgetTracker
from tomato.config import get_settings
from tomato.control import admin, mcp_server, observability, registry, shadows, summary
from tomato.control.access import address_of
from tomato.db import apply_schema, create_pool
from tomato.gateway.limits import RateLimiter
from tomato.logs import hide_personal_details_in_logs
from tomato.teams import create_team_with_key

STRANGERS_PER_MINUTE = 300  # new teams from one address
VISITORS_RPM = 30
VISITORS_TOPICS = ["politics"]  # banned for their team, and
VISITORS_ROUTES = {
    "fastest": "fastest",
    "best-quality": "best_quality",
}  # its routes: the playground shows both at work


@asynccontextmanager
async def lifespan(app: FastAPI):
    hide_personal_details_in_logs()
    settings = get_settings()
    app.state.settings = settings
    app.state.pool = await create_pool(settings.database_url)
    await apply_schema(app.state.pool)
    app.state.redis = aioredis.from_url(
        settings.redis_url, decode_responses=True, socket_timeout=0.5, socket_connect_timeout=0.5
    )
    app.state.budgets = BudgetTracker(app.state.redis, settings.platform_budget_inr, settings.strangers_day_inr)
    app.state.limiter = RateLimiter(app.state.redis)
    app.state.visits = RateLimiter(app.state.redis, window_ms=3_600_000)  # visitors: per hour
    app.state.reports = observability.SharedAnswers(settings.report_seconds)
    app.state.slow_reports = observability.SharedAnswers(6 * settings.report_seconds)  # start page, month
    async with mcp_server.running(app.state):
        yield
    await app.state.redis.aclose()
    await app.state.pool.close()


app = FastAPI(title="Tomato Control Plane", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.include_router(admin.router)
app.include_router(observability.router)
app.include_router(registry.router)
app.include_router(shadows.router)
app.include_router(summary.router)
app.include_router(summary.public)


@app.middleware("http")
async def protect_the_page(request: Request, call_next):
    """Rules for the browser. The first one matters most: only scripts from our own files may run.

    Traces show text that strangers typed. The page never treats it as HTML, and if we ever
    slipped up there, the browser itself would still refuse to run a script hidden in it.
    """
    if request.url.path == "/mcp":
        request.scope["path"] = "/mcp/"  # app.mount() below only knows the address with a slash
    response = await call_next(request)
    response.headers.setdefault(
        "Content-Security-Policy",
        ("default-src 'self'; object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"),
    )
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    # Pages: "ask me if it changed", so a new version shows at once. Data: never keep a copy.
    api = request.url.path.startswith("/api/")
    response.headers.setdefault("Cache-Control", "no-store" if api else "no-cache")
    return response


def require_eval_hooks(request: Request) -> None:
    # When the flag is off we answer 404, as if the route did not exist.
    if not request.app.state.settings.eval_hooks_enabled:
        raise HTTPException(status_code=404, detail="Not Found")


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}


@app.get("/redoc")
@app.get("/docs")
async def docs():
    """Where people look for the documentation of an API. Ours is on the start page."""
    return RedirectResponse("/#connect")


async def _one_more_stranger(request: Request, name: str, **limits: Any) -> dict[str, Any]:
    """Anybody on the internet may call this. So there is a speed limit for every address. The new team
    belongs to itself: whoever has its key may change it (see access.py)."""
    decision = await request.app.state.limiter.hit(f"strangers:{address_of(request)}", STRANGERS_PER_MINUTE)
    if not decision.allowed:
        raise HTTPException(
            429,
            "Too many new teams from your address. Try again in a minute.",
            {"Retry-After": str(decision.retry_after_s)},
        )
    return await create_team_with_key(request.app.state.pool, name, owner=name, **limits)


@app.post("/api/guest")
async def guest(request: Request):
    """Lets visitors in with one click. Everybody gets a small team of their own."""
    settings = request.app.state.settings
    if not settings.guest_login:
        raise HTTPException(status_code=404, detail="Not Found")
    name, limits = f"visitor-{secrets.token_hex(4)}", {"budget_inr": settings.visitor_budget_inr, "rpm": VISITORS_RPM}
    made = await _one_more_stranger(request, name, **limits, blocked_topics=VISITORS_TOPICS)
    await request.app.state.pool.executemany(
        "INSERT INTO routes (team_id, name, policy) VALUES ($1, $2, $3)",
        [(UUID(made["team_id"]), route, policy) for route, policy in VISITORS_ROUTES.items()],
    )
    return {"key": made["api_key"], "team": name, "team_id": made["team_id"], **limits}


@app.post("/api/eval/team")
async def eval_create_team(request: Request):
    require_eval_hooks(request)
    try:
        wish = json.loads(await request.body() or b"{}") or {}  # whatever the content type says
        rpm, budget, topics = wish.get("rpm"), wish.get("budget_inr"), wish.get("blocked_topics") or []
    except (ValueError, AttributeError):
        raise HTTPException(400, "The body must be a JSON object, or empty.") from None
    if isinstance(rpm, float) and rpm.is_integer():
        rpm = int(rpm)  # accept 5.0 as 5
    if rpm is not None and (type(rpm) is not int or rpm < 0):
        raise HTTPException(400, "rpm must be a whole number, 0 or more")
    if budget is not None and (type(budget) not in (int, float) or not budget >= 0):  # "not >=" also catches NaN
        raise HTTPException(400, "budget_inr must be a number, 0 or more")
    if (
        not isinstance(topics, list)
        or len(topics) > 20
        or not all(isinstance(t, str) and len(t) <= 100 for t in topics)
    ):
        raise HTTPException(400, "blocked_topics must be a list of at most 20 short texts")

    settings = request.app.state.settings
    if budget is None:
        budget = settings.eval_team_budget_inr
    made = await _one_more_stranger(
        request,
        f"eval-{secrets.token_hex(5)}",
        rpm=rpm and min(rpm, 1_000_000),
        blocked_topics=topics,
        budget_inr=min(budget, settings.strangers_team_max_inr),
    )  # enough for thousands of questions, not enough to hurt
    return {"api_key": made["api_key"]}


@app.get("/api/eval/providers")
async def eval_providers(request: Request):
    require_eval_hooks(request)
    # Only real providers, i.e. the names the chaos header can target.
    names = [p.name for p in request.app.state.settings.providers() if p.kind != "mock"]
    if request.app.state.settings.mock_provider_enabled and not names:
        names = [p.name for p in request.app.state.settings.providers()]
    return {"providers": names}


app.mount("/mcp", mcp_server.McpDoor())

# Last, because "/" matches every path: whatever isn't an endpoint above is looked up as a file.
app.mount("/", StaticFiles(directory=Path(__file__).parent / "static", html=True), name="control room")
