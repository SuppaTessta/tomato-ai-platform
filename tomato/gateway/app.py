"""The gateway: the "data plane" that every LLM call passes through.

This is the HOT PATH. Each team's app waits on this code for every LLM call,
so it should do as little as possible before handing the request to a
provider. Slow work (writing traces, running evals) belongs elsewhere.

Endpoints:
  POST /v1/chat/completions   OpenAI-compatible, with streaming and tool calls
  GET  /v1/models             models a client can ask for
  GET  /healthz               "am I alive?" check for the load balancer
"""

from __future__ import annotations

import json
import time
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from tomato.config import get_settings
from tomato.db import apply_schema, create_pool
from tomato.gateway.routing import candidates
from tomato.providers import ProviderError, build_providers
from tomato.security import hash_key


def openai_error(status: int, message: str, err_type: str, code: str | None = None) -> JSONResponse:
    """Errors in the same shape OpenAI uses, so existing SDKs show them properly."""
    return JSONResponse(status_code=status,
                        content={"error": {"message": message, "type": err_type, "code": code}})


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Runs once at startup (before `yield`) and once at shutdown (after it).
    settings = get_settings()
    app.state.settings = settings
    app.state.pool = await create_pool(settings.database_url)
    await apply_schema(app.state.pool)
    app.state.providers = build_providers(settings)
    yield
    for p in app.state.providers.values():
        await p.aclose()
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


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    started = time.perf_counter()

    team = await authenticate(request)
    if team is None:
        return openai_error(401, "Missing or invalid API key.", "invalid_request_error",
                            "invalid_api_key")

    try:
        body: dict[str, Any] = await request.json()
    except json.JSONDecodeError:
        return openai_error(400, "Request body must be JSON.", "invalid_request_error")
    if not isinstance(body.get("messages"), list) or not body["messages"]:
        return openai_error(400, "'messages' must be a non-empty list.", "invalid_request_error")

    providers = request.app.state.providers
    if not providers:
        return openai_error(503, "No LLM providers are configured.", "server_error")

    targets = candidates(body.get("model", "auto"), team["routing_policy"], providers)
    target = targets[0]  # Day 1: first choice only. Fallback is added next.
    provider_body = {**body, "model": target.model}
    wants_usage = bool((body.get("stream_options") or {}).get("include_usage"))
    provider_body.pop("stream_options", None)

    headers = {"X-Tomato-Provider": target.provider.name, "X-Tomato-Model": target.model}

    if not body.get("stream"):
        try:
            result = await target.provider.chat(provider_body)
        except ProviderError as e:
            status = 400 if (e.status == 400) else 502
            return openai_error(status, str(e), "provider_error")
        headers["X-Tomato-Latency-Ms"] = str(int((time.perf_counter() - started) * 1000))
        return JSONResponse(result, headers=headers)

    # Streaming. We pull the FIRST chunk before answering, so that if the
    # provider fails straight away we can still return a normal error (and,
    # later, fall back to another provider). Once we send the first byte to the
    # client, the HTTP status is fixed at 200 and we can't switch any more.
    stream = target.provider.stream(provider_body)
    try:
        first = await stream.__anext__()
    except StopAsyncIteration:
        return openai_error(502, "Provider returned an empty stream.", "provider_error")
    except ProviderError as e:
        status = 400 if (e.status == 400) else 502
        return openai_error(status, str(e), "provider_error")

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
            # Mid-stream failure: too late to change the status code, so we
            # send an error event, which is what OpenAI does too.
            err = {"error": {"message": str(e), "type": "provider_error"}}
            yield f"data: {json.dumps(err)}\n\n".encode()
        yield b"data: [DONE]\n\n"

    return StreamingResponse(sse(), media_type="text/event-stream", headers=headers)
