"""The control plane: where teams, keys, budgets, policies and prompts are managed.

It is NOT on the hot path. If it is slow or briefly down, LLM calls through the
gateway keep working, because the gateway reads what it needs from the
database directly.

Endpoints:
  /api/admin/...             teams, keys, budgets, routes     (needs ADMIN_TOKEN)
  POST /api/eval/team        test hook: create a team + key   (needs EVAL_HOOKS_ENABLED)
  GET  /api/eval/providers   test hook: provider names        (needs EVAL_HOOKS_ENABLED)
  GET  /healthz
"""

from __future__ import annotations

from contextlib import asynccontextmanager

import redis.asyncio as aioredis
from fastapi import Body, FastAPI, HTTPException, Request

from tomato.budgets import BudgetTracker
from tomato.config import get_settings
from tomato.control import admin
from tomato.db import apply_schema, create_pool
from tomato.teams import create_team_with_key, eval_team_name


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    app.state.settings = settings
    app.state.pool = await create_pool(settings.database_url)
    await apply_schema(app.state.pool)
    app.state.redis = aioredis.from_url(settings.redis_url, decode_responses=True,
                                        socket_timeout=0.5, socket_connect_timeout=0.5)
    app.state.budgets = BudgetTracker(app.state.redis)
    yield
    await app.state.redis.aclose()
    await app.state.pool.close()


app = FastAPI(title="Tomato Control Plane", lifespan=lifespan)
app.include_router(admin.router)


def require_eval_hooks(request: Request) -> None:
    # When the flag is off we answer 404, as if the route did not exist.
    if not request.app.state.settings.eval_hooks_enabled:
        raise HTTPException(status_code=404, detail="Not Found")


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}


@app.post("/api/eval/team")
async def eval_create_team(request: Request, payload: dict | None = Body(default=None)):
    require_eval_hooks(request)
    payload = payload or {}
    rpm = payload.get("rpm")
    budget = payload.get("budget_inr")
    topics = payload.get("blocked_topics") or []
    if isinstance(rpm, float) and rpm.is_integer():
        rpm = int(rpm)                    # accept 5.0 as 5
    if rpm is not None and (not isinstance(rpm, int) or rpm < 0):
        raise HTTPException(400, "rpm must be a whole number, 0 or more")
    if budget is not None and (not isinstance(budget, (int, float)) or budget < 0):
        raise HTTPException(400, "budget_inr must be a non-negative number")
    if not isinstance(topics, list) or not all(isinstance(t, str) for t in topics):
        raise HTTPException(400, "blocked_topics must be a list of strings")

    created = await create_team_with_key(
        request.app.state.pool, eval_team_name(), rpm=rpm,
        budget_inr=float(budget) if budget is not None else None, blocked_topics=topics,
    )
    return {"api_key": created["api_key"]}


@app.get("/api/eval/providers")
async def eval_providers(request: Request):
    require_eval_hooks(request)
    # Only real providers, i.e. the names the chaos header can target.
    names = [p.name for p in request.app.state.settings.providers() if p.kind != "mock"]
    if request.app.state.settings.mock_provider_enabled and not names:
        names = [p.name for p in request.app.state.settings.providers()]
    return {"providers": names}
