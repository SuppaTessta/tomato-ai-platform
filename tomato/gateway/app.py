"""The gateway: the "data plane" that every LLM call passes through.

Endpoints:
  POST /v1/chat/completions   OpenAI-compatible, with streaming and tool calls (see chat.py)
  GET  /v1/models             models a client can ask for (one of them: /v1/models/<name>)
  POST /v1/feedback           thumbs up or down for an earlier answer
  GET  /v1/usage              what the calling team has used this month
  GET  /v1/providers/health   circuit-breaker state of each provider
  GET  /healthz               "am I alive?" check for the load balancer

Request headers we understand (all optional):
  X-Tomato-Route: <name>                  use a named route's policy
  X-Tomato-Chaos: fail-provider=<name>    pretend that provider is down (testing)
  X-Tomato-Session: <id>                  groups several calls in the traces (e.g. one agent run)
  X-Tomato-Cache: off                     don't look in the cache, give a fresh answer

Response headers we add:
  X-Tomato-Trace-Id, X-Tomato-Route, X-Tomato-Provider, X-Tomato-Model,
  X-Tomato-Prompt (name@version, if the request used a prompt from the registry),
  X-Tomato-Fallback (true/false), X-Tomato-Attempts (number of provider tries),
  X-Tomato-Hidden (personal details we replaced, e.g. PHONE=1),
  X-Tomato-Cache (hit, miss, off), X-Tomato-Cache-Similarity (on a hit),
  X-Tomato-Cost-Inr (non-streaming only: a stream's cost is unknown until it ends),
  X-RateLimit-Limit-Requests, X-RateLimit-Remaining-Requests, Retry-After (on 429)
"""

from __future__ import annotations

import asyncio
import gc
import logging
import math
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from tomato.budgets import BudgetTracker
from tomato.config import PRETEND, get_settings
from tomato.db import apply_schema, create_pool
from tomato.embeddings import build_embedder
from tomato.gateway.auth import Cards
from tomato.gateway.background import all_done
from tomato.gateway.breaker import CircuitBreaker
from tomato.gateway.cache import SemanticCache
from tomato.gateway.chat import ChatCall
from tomato.gateway.latency import LatencyTracker
from tomato.gateway.limits import RateLimiter
from tomato.gateway.lookout import Lookout
from tomato.gateway.replies import openai_error, our_fault
from tomato.gateway.rests import RestingModels
from tomato.gateway.routing import all_models
from tomato.gateway.trace import TraceSink
from tomato.guardrails.topics import TopicGuard
from tomato.logs import hide_personal_details_in_logs
from tomato.providers import build_providers
from tomato.redis_trips import SharedTrips

log = logging.getLogger("tomato.gateway")

# OpenAI's libraries expect a date for every model. This is the day we wrote our menu (catalog.py).
MENU_SINCE = int(datetime(2026, 12, 22, tzinfo=UTC).timestamp())


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Runs once at startup (before `yield`) and once at shutdown (after it).
    hide_personal_details_in_logs()
    settings = get_settings()
    app.state.settings = settings
    app.state.pool = await create_pool(settings.database_url, ready=5, patience_s=3)
    await apply_schema(app.state.pool)
    # Redis normally answers in under a millisecond. If it takes longer than
    # half a second something is wrong, so give up and "fail open" (see
    # breaker.py and limits.py) instead of making every LLM call wait.
    app.state.redis = SharedTrips.from_url(
        settings.redis_url, decode_responses=True, socket_timeout=0.5, socket_connect_timeout=0.5, max_connections=1000
    )
    app.state.providers = build_providers(settings)
    if pretend := [p.name for p in app.state.providers.values() if p.config.is_pretend]:
        log.warning("PRETEND AI: there is no real model behind %s", ", ".join(pretend))
    app.state.breaker = CircuitBreaker(
        app.state.redis, settings.cb_failure_threshold, settings.cb_window_s, settings.cb_cooldown_ms
    )
    app.state.rests = RestingModels(app.state.redis)
    app.state.lookout = Lookout(app.state.redis, app.state.providers)
    app.state.cards = Cards(app.state.pool, app.state.redis)
    app.state.latency = LatencyTracker(app.state.redis)
    app.state.limiter = RateLimiter(app.state.redis)
    app.state.budgets = BudgetTracker(app.state.redis, settings.platform_budget_inr, settings.strangers_day_inr)
    app.state.topics = TopicGuard(app.state.redis)
    app.state.traces = TraceSink(app.state.redis)
    app.state.embedder = build_embedder(settings)
    app.state.cache = SemanticCache(app.state.pool, app.state.embedder, app.state.breaker)
    # Background jobs started with asyncio.create_task must be kept in a set,
    # or Python may garbage-collect a job before it finishes.
    app.state.background = set()
    # Python's cleaner (the garbage collector) now and then looks at every object there is. After
    # loading all our libraries that is 170,000 objects. For 80 ms everything stands still, and 50
    # customers wait at once (measured on 24 Dec 2026). But all of these objects are needed until
    # the end. So we tell the cleaner: this is furniture, look only at what comes in from now on.
    gc.freeze()
    yield
    gc.unfreeze()
    await all_done(app.state.background)
    for p in app.state.providers.values():
        await p.aclose()
    if app.state.embedder:
        await app.state.embedder.aclose()
    await app.state.redis.aclose()
    await app.state.pool.close()


async def no_such_address(request: Request, e: Exception) -> JSONResponse:
    """Wrong path or method. In the same shape as all other errors, because the reader is a program."""
    assert isinstance(e, HTTPException)
    return openai_error(
        e.status_code,
        f"There is no {request.method} {request.url.path}. To talk to a model: POST /v1/chat/completions",
        "invalid_request_error",
        "unknown_url",
        dict(e.headers or {}),
    )


async def crashed(_: Request, e: Exception) -> JSONResponse:
    return our_fault(e).response({})


app = FastAPI(
    title="Tomato AI Gateway",
    lifespan=lifespan,
    exception_handlers={HTTPException: no_such_address, Exception: crashed},
)


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}


@app.get("/v1/usage")
async def usage(request: Request):
    """What this team has used so far this month, and its limits."""
    team, _ = await request.app.state.cards.find(request, fresh=True)
    if team is None:
        return openai_error(401, "Missing or invalid API key.", "invalid_request_error", "invalid_api_key")
    try:
        used = await request.app.state.budgets.usage(str(team["team_id"]))
    except Exception:  # noqa: BLE001
        return openai_error(503, "Usage numbers are temporarily unavailable.", "server_error")
    return {
        "team": team["team_name"],
        "period": used.period,
        "requests": used.requests,
        "prompt_tokens": used.prompt_tokens,
        "completion_tokens": used.completion_tokens,
        "total_tokens": used.tokens,
        "spent_inr": round(used.spent_inr, 6),
        "budget_inr": float(team["budget_inr"]) if team["budget_inr"] is not None else None,
        "token_budget": team["token_budget"],
        "rpm": team["rpm"],
        "cache": {
            "lookups": used.cache_lookups,
            "hits": used.cache_hits,
            "hit_rate": round(used.cache_hits / used.cache_lookups, 4) if used.cache_lookups else None,
        },
    }


@app.post("/v1/feedback", status_code=202)
async def feedback(request: Request):
    """{"trace_id": "...", "good": true}. The trace id is in the X-Tomato-Trace-Id header of every answer.
    With it we can compare prompt versions on real users (see control/registry.py)."""
    team, _ = await request.app.state.cards.find(request, fresh=True)
    if team is None:
        return openai_error(401, "Missing or invalid API key.", "invalid_request_error", "invalid_api_key")
    try:
        body = await request.json()
        trace_id, good = UUID(str(body["trace_id"])), body["good"]
    except (ValueError, KeyError, TypeError):
        trace_id, good = None, None
    if trace_id is None or not isinstance(good, bool):
        return openai_error(400, 'Send {"trace_id": "...", "good": true or false}.', "invalid_request_error")
    # The trace itself may still be on its way to the database. So we store the team, too, and
    # reports only count feedback that comes from the team the trace belongs to.
    await request.app.state.pool.execute(
        """INSERT INTO feedback (trace_id, team_id, good) VALUES ($1, $2, $3)
           ON CONFLICT (trace_id, team_id) DO UPDATE SET good = excluded.good""",
        trace_id,
        team["team_id"],
        good,
    )
    return {"status": "ok"}


def _menu(request: Request) -> list[dict[str, Any]]:
    menu = [("auto", "tomato")]
    for p in request.app.state.providers.values():
        menu += [(f"{p.name}/{m.name}", PRETEND if p.config.is_pretend else p.name) for m in p.config.models]
    return [{"id": name, "object": "model", "created": MENU_SINCE, "owned_by": owner} for name, owner in menu]


@app.get("/v1/models")
async def list_models(request: Request):
    return {"object": "list", "data": _menu(request)}


@app.get("/v1/models/{name:path}")
async def one_model(request: Request, name: str):
    found = [m for m in _menu(request) if m["id"] == name]
    return (
        found[0]
        if found
        else openai_error(
            404, f"There is no model '{name}' here.", "invalid_request_error", "model_not_found", param="model"
        )
    )


@app.get("/v1/providers/health")
async def providers_health(request: Request):
    providers = request.app.state.providers
    look, medians = await asyncio.gather(
        request.app.state.lookout.look(), request.app.state.latency.medians(all_models(providers))
    )
    return {
        "providers": [
            {
                "name": n,
                "circuit": CircuitBreaker.state(look.open_until.get(n)),
                "models": [
                    {
                        "name": m.name,
                        "median_latency_ms": medians.get(f"{n}/{m.name}"),
                        "resting_s": math.ceil(look.seconds_to_rest(f"{n}/{m.name}")),
                    }
                    for m in p.config.models
                ],
            }
            for n, p in providers.items()
        ]
    }


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    return await ChatCall(request).run()
