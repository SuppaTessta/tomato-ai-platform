"""The gateway: the "data plane" that every LLM call passes through.

This is the HOT PATH. Each team's app waits on this code for every LLM call,
so it should do as little as possible before handing the request to a
provider. Slow work (writing traces, running evals) belongs elsewhere.

Endpoints:
  POST /v1/chat/completions   OpenAI-compatible, with streaming and tool calls
  GET  /v1/models             models a client can ask for
  GET  /v1/usage              what the calling team has used this month
  GET  /v1/providers/health   circuit-breaker state of each provider
  GET  /healthz               "am I alive?" check for the load balancer

Request headers we understand (all optional):
  X-Tomato-Route: <name>                  use a named route's policy
  X-Tomato-Chaos: fail-provider=<name>    pretend that provider is down (testing)

Response headers we add:
  X-Tomato-Route, X-Tomato-Provider, X-Tomato-Model,
  X-Tomato-Fallback (true/false), X-Tomato-Attempts (number of provider tries),
  X-Tomato-Cost-Inr (non-streaming only: a stream's cost is unknown until it ends),
  X-RateLimit-Limit-Requests, X-RateLimit-Remaining-Requests, Retry-After (on 429)
"""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

import redis.asyncio as aioredis
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from tomato.budgets import BudgetTracker
from tomato.catalog import cost_inr
from tomato.config import get_settings
from tomato.db import apply_schema, create_pool
from tomato.gateway.breaker import CircuitBreaker
from tomato.gateway.executor import (AllProvidersFailed, Attempt, ClientRequestError,
                                     Executor, parse_chaos)
from tomato.gateway.latency import LatencyTracker
from tomato.gateway.limits import RateDecision, RateLimiter
from tomato.gateway.routing import Target, candidates
from tomato.providers import Provider, build_providers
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
    # Redis normally answers in under a millisecond. If it takes longer than
    # half a second something is wrong, so give up and "fail open" (see
    # breaker.py and limits.py) instead of making every LLM call wait.
    app.state.redis = aioredis.from_url(settings.redis_url, decode_responses=True,
                                        socket_timeout=0.5, socket_connect_timeout=0.5)
    app.state.providers = build_providers(settings)
    app.state.breaker = CircuitBreaker(app.state.redis, settings.cb_failure_threshold,
                                       settings.cb_window_s, settings.cb_cooldown_ms)
    app.state.latency = LatencyTracker(app.state.redis)
    app.state.limiter = RateLimiter(app.state.redis)
    app.state.budgets = BudgetTracker(app.state.redis)
    # Background jobs started with asyncio.create_task must be kept in a set,
    # or Python may garbage-collect a job before it finishes.
    app.state.background = set()
    yield
    if app.state.background:
        await asyncio.gather(*app.state.background, return_exceptions=True)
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


def _rate_headers(decision: RateDecision | None) -> dict[str, str]:
    """Same header names OpenAI uses, so clients that already read them work."""
    if decision is None:
        return {}
    return {"X-RateLimit-Limit-Requests": str(decision.limit),
            "X-RateLimit-Remaining-Requests": str(decision.remaining)}


def _text_length(messages: list[Any]) -> int:
    # ensure_ascii=False keeps Hindi and other scripts as real characters;
    # otherwise each one becomes a 6-character code and inflates the count.
    return sum(len(json.dumps(m.get("content") or "", ensure_ascii=False))
               for m in messages if isinstance(m, dict))


def _reply_length(result: dict[str, Any]) -> int:
    """Characters the model wrote: text plus tool-call arguments. Works for a
    full reply ("message") and for one streamed chunk ("delta")."""
    total = 0
    for choice in result.get("choices") or []:
        part = choice.get("message") or choice.get("delta") or {}
        total += len(part.get("content") or "")
        for call in part.get("tool_calls") or []:
            total += len((call.get("function") or {}).get("arguments") or "")
    return total


def _tokens(usage: dict[str, Any] | None, body: dict[str, Any], reply_chars: int) -> tuple[int, int]:
    """(prompt_tokens, completion_tokens) for billing.

    We always trust the provider's own count when it sends one. Only if it is
    missing (e.g. the client hung up mid-stream, so the final usage chunk never
    came) do we estimate, with the common rule of thumb: 1 token is about 4
    characters. An estimate is fairer than recording zero.
    """
    if usage and usage.get("prompt_tokens") is not None:
        return int(usage["prompt_tokens"]), int(usage.get("completion_tokens") or 0)
    return max(1, _text_length(body["messages"]) // 4), max(0, reply_chars // 4)


async def _record_usage(app: FastAPI, team: dict[str, Any], target: Target,
                        prompt: int, completion: int) -> float:
    """Add this request to the team's monthly total (one quick Redis call).

    We do this BEFORE finishing the reply, so the team's very next request is
    checked against an up-to-date total. The slow part of bookkeeping, writing
    a full trace to the database, will go through a queue instead (M7).
    """
    inr = cost_inr(target.provider.name, target.model, prompt, completion,
                   app.state.settings.usd_inr)
    await app.state.budgets.record(str(team["team_id"]), inr, prompt, completion)
    return inr


def _start_task(app: FastAPI, coro) -> asyncio.Task:
    """Run something as its own task, so that it finishes even if the request
    it came from is cancelled."""
    task = asyncio.create_task(coro)
    app.state.background.add(task)
    task.add_done_callback(app.state.background.discard)
    return task


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}


@app.get("/v1/usage")
async def usage(request: Request):
    """What this team has used so far this month, and its limits."""
    team = await authenticate(request)
    if team is None:
        return openai_error(401, "Missing or invalid API key.", "invalid_request_error",
                            "invalid_api_key")
    try:
        used = await request.app.state.budgets.usage(str(team["team_id"]))
    except Exception:  # noqa: BLE001
        return openai_error(503, "Usage numbers are temporarily unavailable.", "server_error")
    return {
        "team": team["team_name"], "period": used.period, "requests": used.requests,
        "prompt_tokens": used.prompt_tokens, "completion_tokens": used.completion_tokens,
        "total_tokens": used.tokens, "spent_inr": round(used.spent_inr, 6),
        "budget_inr": float(team["budget_inr"]) if team["budget_inr"] is not None else None,
        "token_budget": team["token_budget"], "rpm": team["rpm"],
    }


@app.get("/v1/models")
async def list_models(request: Request):
    data = [{"id": "auto", "object": "model", "owned_by": "tomato"}]
    for p in request.app.state.providers.values():
        data += [{"id": f"{p.name}/{m.name}", "object": "model", "owned_by": p.name}
                 for m in p.config.models]
    return {"object": "list", "data": data}


def _all_models(providers: dict[str, Provider]) -> list[str]:
    return [f"{n}/{m.name}" for n, p in providers.items() for m in p.config.models]


@app.get("/v1/providers/health")
async def providers_health(request: Request):
    breaker: CircuitBreaker = request.app.state.breaker
    latency: LatencyTracker = request.app.state.latency
    providers = request.app.state.providers
    medians = await latency.medians(_all_models(providers))
    return {"providers": [
        {"name": n, "circuit": await breaker.state(n),
         "models": [{"name": m.name, "median_latency_ms": medians.get(f"{n}/{m.name}")}
                    for m in p.config.models]}
        for n, p in providers.items()]}


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    state = request.app.state

    team = await authenticate(request)
    if team is None:
        return openai_error(401, "Missing or invalid API key.", "invalid_request_error",
                            "invalid_api_key")

    # Limits come first: refusing a request should be cheap, so we do it before
    # reading the body or contacting anyone.
    rate: RateDecision | None = None
    if team["rpm"] is not None:
        rate = await state.limiter.hit(str(team["key_id"]), team["rpm"])
        if not rate.allowed:
            return openai_error(
                429, f"Rate limit reached: {rate.limit} requests per minute for this key. "
                     f"Try again in {rate.retry_after_s} s.",
                "rate_limit_error", "rate_limit_exceeded",
                headers={"Retry-After": str(rate.retry_after_s), **_rate_headers(rate)})
    over = await state.budgets.over_budget(team)
    if over:
        return openai_error(429, over, "insufficient_quota", "budget_exceeded",
                            headers=_rate_headers(rate))

    try:
        body: dict[str, Any] = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        return openai_error(400, "Request body must be JSON.", "invalid_request_error")
    if not isinstance(body, dict) or not isinstance(body.get("messages"), list) \
            or not body["messages"]:
        return openai_error(400, "'messages' must be a non-empty list.", "invalid_request_error")
    for name in ("max_tokens", "max_completion_tokens"):
        limit = body.get(name)
        if limit is not None and (type(limit) is not int or limit < 1):
            return openai_error(400, f"'{name}' must be a whole number, 1 or more.",
                                "invalid_request_error")

    if not state.providers:
        return openai_error(503, "No LLM providers are configured.", "server_error")

    route = await resolve_route(request, team)
    if route is None:
        return openai_error(400, "Unknown route in X-Tomato-Route.", "invalid_request_error",
                            "unknown_route")

    # Latency numbers only matter for the "fastest" policy; skip the Redis
    # round trip otherwise (hot path!).
    latency_ms = (await state.latency.medians(_all_models(state.providers))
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
        prompt, completion = _tokens(result.get("usage"), body, _reply_length(result))
        inr = await _record_usage(request.app, team, target, prompt, completion)
        return JSONResponse(result, headers={**_result_headers(route["name"], target, attempts),
                                             **_rate_headers(rate),
                                             "X-Tomato-Cost-Inr": f"{inr:.6f}"})

    # Streaming: the executor returns once a provider has produced its first
    # words. Fallback is only possible up to that moment.
    try:
        target, (early, stream), attempts = await executor.open_stream(targets, chaos, provider_body)
    except (ClientRequestError, AllProvidersFailed) as exc:
        return _failure_response(exc, route["name"])

    async def chunks() -> AsyncIterator[dict[str, Any]]:
        for chunk in early:
            yield chunk
        async for chunk in stream:
            yield chunk

    async def sse() -> AsyncIterator[bytes]:
        final_usage: dict[str, Any] | None = None
        reply_chars = 0
        try:
            async for chunk in chunks():
                final_usage = chunk.get("usage") or final_usage
                reply_chars += _reply_length(chunk)
                # OpenAI only sends the usage-only chunk if the client asked for it.
                if chunk.get("choices") or wants_usage:
                    yield f"data: {json.dumps(chunk)}\n\n".encode()
        except Exception as e:  # noqa: BLE001
            # The provider broke mid-stream. Too late to switch provider or change the
            # status code, so we send an error event (OpenAI does the same) and tell the
            # breaker that this provider just failed.
            log.warning("stream from %s broke: %r", target.label, e)
            await state.breaker.record_failure(target.provider.name)
            err = {"error": {"message": f"{target.provider.name} failed mid-stream.",
                             "type": "provider_error"}}
            yield f"data: {json.dumps(err)}\n\n".encode()
        finally:
            # `finally` also runs when the client hangs up half-way, so a team
            # can't dodge its budget by disconnecting early. In that case this
            # function is being cancelled, so the recording runs as its own task.
            prompt, completion = _tokens(final_usage, body, reply_chars)
            recording = _start_task(request.app, _record_usage(request.app, team, target,
                                                               prompt, completion))
            await stream.aclose()
        await recording          # normal ending: be sure it's counted before saying "done"
        yield b"data: [DONE]\n\n"

    return StreamingResponse(sse(), media_type="text/event-stream",
                             headers={**_result_headers(route["name"], target, attempts),
                                      **_rate_headers(rate)})
