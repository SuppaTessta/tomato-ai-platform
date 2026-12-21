"""The gateway: the "data plane" that every LLM call passes through.

This is the HOT PATH. Each team's app waits on this code for every LLM call,
so it should do as little as possible before handing the request to a
provider. Slow work (writing traces, running evals) belongs elsewhere.

Endpoints:
  POST /v1/chat/completions   OpenAI-compatible, with streaming and tool calls
  GET  /v1/models             models a client can ask for
  GET  /v1/providers/health   circuit-breaker state of each provider
  GET  /healthz               "am I alive?" check for the load balancer

Request headers we understand (all optional):
  X-Tomato-Route: <name>                  use a named route's policy
  X-Tomato-Chaos: fail-provider=<name>    pretend that provider is down (testing)

Response headers we add:
  X-Tomato-Route, X-Tomato-Provider, X-Tomato-Model,
  X-Tomato-Fallback (true/false), X-Tomato-Attempts (number of provider tries)
"""

from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

import redis.asyncio as aioredis
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from tomato.config import get_settings
from tomato.db import apply_schema, create_pool
from tomato.gateway.breaker import CircuitBreaker
from tomato.gateway.executor import (AllProvidersFailed, Attempt, ClientRequestError,
                                     Executor, parse_chaos)
from tomato.gateway.latency import LatencyTracker
from tomato.gateway.routing import candidates
from tomato.providers import ProviderError, build_providers
from tomato.security import hash_key

log = logging.getLogger("tomato.gateway")


def openai_error(status: int, message: str, err_type: str, code: str | None = None,
                 headers: dict[str, str] | None = None, extra: dict | None = None) -> JSONResponse:
    """Errors in the same shape OpenAI uses, so existing SDKs show them properly."""
    error = {"message": message, "type": err_type, "code": code, **(extra or {})}
    return JSONResponse(status_code=status, content={"error": error}, headers=headers)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Runs once at startup (before `yield`) and once at shutdown (after it).
    settings = get_settings()
    app.state.settings = settings
    app.state.pool = await create_pool(settings.database_url)
    await apply_schema(app.state.pool)
    app.state.redis = aioredis.from_url(settings.redis_url, decode_responses=True)
    app.state.providers = build_providers(settings)
    app.state.breaker = CircuitBreaker(app.state.redis, settings.cb_failure_threshold,
                                       settings.cb_window_s, settings.cb_cooldown_ms)
    app.state.latency = LatencyTracker(app.state.redis)
    yield
    for p in app.state.providers.values():
        await p.aclose()
    await app.state.redis.aclose()
    await app.state.pool.close()


app = FastAPI(title="Tomato AI Gateway", lifespan=lifespan)


async def authenticate(request: Request) -> dict[str, Any] | None:
    """Read 'Authorization: Bearer <key>' and return the key's team, or None."""
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("bearer "):
        return None
    key = header[7:].strip()
    row = await request.app.state.pool.fetchrow(
        """SELECT k.id AS key_id, k.rpm, t.id AS team_id, t.name AS team_name,
                  t.routing_policy, t.budget_inr, t.token_budget, t.blocked_topics
           FROM api_keys k JOIN teams t ON t.id = k.team_id
           WHERE k.key_hash = $1 AND k.revoked_at IS NULL""",
        hash_key(key),
    )
    return dict(row) if row else None


async def resolve_route(request: Request, team: dict[str, Any]) -> dict[str, Any] | None:
    """Return {"name", "policy", "providers"} for this request, or None if the
    client named a route that doesn't exist."""
    name = (request.headers.get("x-tomato-route") or "default").strip()
    if name == "default":
        return {"name": "default", "policy": team["routing_policy"], "providers": None}
    row = await request.app.state.pool.fetchrow(
        "SELECT name, policy, providers FROM routes WHERE team_id = $1 AND name = $2",
        team["team_id"], name)
    return dict(row) if row else None


def _result_headers(route: str, target, attempts: list[Attempt]) -> dict[str, str]:
    # Real provider calls are the attempts with no `reason`; the others are
    # markers ("chaos", "circuit_open", "last_resort") where no call was made.
    calls = sum(1 for a in attempts if a.reason is None)
    return {
        "X-Tomato-Route": route,
        "X-Tomato-Provider": target.provider.name,
        "X-Tomato-Model": target.model,
        "X-Tomato-Fallback": "true" if any(not a.ok for a in attempts) else "false",
        "X-Tomato-Attempts": str(calls),
    }


def _failure_response(exc: Exception, route: str) -> JSONResponse:
    if isinstance(exc, ClientRequestError):
        return openai_error(exc.error.status or 400, str(exc.error), "invalid_request_error",
                            "provider_rejected_request", headers={"X-Tomato-Route": route})
    assert isinstance(exc, AllProvidersFailed)
    return openai_error(503, "All providers failed for this request.", "provider_error",
                        "all_providers_failed", headers={"X-Tomato-Route": route},
                        extra={"attempts": [a.as_dict() for a in exc.attempts]})


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}


@app.get("/v1/models")
async def list_models(request: Request):
    data = [{"id": "auto", "object": "model", "owned_by": "tomato"}]
    for p in request.app.state.providers.values():
        data.append({"id": f"{p.name}/{p.config.default_model}", "object": "model",
                     "owned_by": p.name})
    return {"object": "list", "data": data}


@app.get("/v1/providers/health")
async def providers_health(request: Request):
    breaker: CircuitBreaker = request.app.state.breaker
    latency: LatencyTracker = request.app.state.latency
    names = list(request.app.state.providers)
    medians = await latency.medians(names)
    return {"providers": [{"name": n, "circuit": await breaker.state(n),
                           "median_latency_ms": medians.get(n)} for n in names]}


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    state = request.app.state

    team = await authenticate(request)
    if team is None:
        return openai_error(401, "Missing or invalid API key.", "invalid_request_error",
                            "invalid_api_key")

    try:
        body: dict[str, Any] = await request.json()
    except json.JSONDecodeError:
        return openai_error(400, "Request body must be JSON.", "invalid_request_error")
    if not isinstance(body, dict) or not isinstance(body.get("messages"), list) \
            or not body["messages"]:
        return openai_error(400, "'messages' must be a non-empty list.", "invalid_request_error")

    if not state.providers:
        return openai_error(503, "No LLM providers are configured.", "server_error")

    route = await resolve_route(request, team)
    if route is None:
        return openai_error(400, "Unknown route in X-Tomato-Route.", "invalid_request_error",
                            "unknown_route")

    # Latency numbers only matter for the "fastest" policy; skip the Redis
    # round trip otherwise (hot path!).
    latency_ms = (await state.latency.medians(list(state.providers))
                  if route["policy"] == "fastest" else None)
    targets = candidates(body.get("model", "auto"), route["policy"], state.providers,
                         latency_ms, route["providers"])
    if not targets:
        return openai_error(503, "No provider is allowed for this route.", "server_error")

    chaos = parse_chaos(request.headers.get("x-tomato-chaos"))
    wants_usage = bool((body.get("stream_options") or {}).get("include_usage"))
    provider_body = {k: v for k, v in body.items() if k != "stream_options"}
    executor = Executor(state.settings, state.breaker, state.latency)

    if not body.get("stream"):
        try:
            target, result, attempts = await executor.chat(targets, chaos, provider_body)
        except (ClientRequestError, AllProvidersFailed) as exc:
            return _failure_response(exc, route["name"])
        return JSONResponse(result, headers=_result_headers(route["name"], target, attempts))

    # Streaming: the executor returns once a provider has produced its first
    # chunk. Fallback is only possible up to that moment.
    try:
        target, (first, stream), attempts = await executor.open_stream(targets, chaos, provider_body)
    except (ClientRequestError, AllProvidersFailed) as exc:
        return _failure_response(exc, route["name"])

    async def sse() -> AsyncIterator[bytes]:
        chunk: dict[str, Any] | None = first
        try:
            while chunk is not None:
                is_usage_only = not chunk.get("choices") and chunk.get("usage")
                # OpenAI only sends the usage chunk if the client asked for it.
                if not is_usage_only or wants_usage:
                    yield f"data: {json.dumps(chunk)}\n\n".encode()
                try:
                    chunk = await stream.__anext__()
                except StopAsyncIteration:
                    chunk = None
        except ProviderError as e:
            # Mid-stream failure: too late to switch provider or change the
            # status code, so we send an error event (OpenAI does the same)
            # and tell the breaker this provider just failed.
            await state.breaker.record_failure(target.provider.name)
            err = {"error": {"message": str(e), "type": "provider_error"}}
            yield f"data: {json.dumps(err)}\n\n".encode()
        finally:
            await stream.aclose()
        yield b"data: [DONE]\n\n"

    return StreamingResponse(sse(), media_type="text/event-stream",
                             headers=_result_headers(route["name"], target, attempts))
