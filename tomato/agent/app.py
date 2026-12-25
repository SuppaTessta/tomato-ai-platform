"""The refund agent: our reference app. It shows that a real app can live on the platform.

It is a separate program with its own tables. It has no key of any AI company. All it knows is
the gateway's address and the API key of its own team.

  GET  /agent/customers              the pretend customers to choose from
  POST /agent/chats                  start a chat as one of them
  GET  /agent/chats/{id}             the customer's orders, with what was refunded so far
  POST /agent/chats/{id}/messages    say something; the answer comes as a stream of events
  POST /agent/feedback               thumbs up or down for an answer
  POST /agent/ask                    a question about the platform itself (see analyst.py)
"""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from uuid import UUID

import httpx
import httpx2
import redis.asyncio as aioredis
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from tomato.agent import analyst, loop, shop
from tomato.agent.seed import seed
from tomato.config import get_settings
from tomato.control.access import caller_of, not_too_often
from tomato.db import apply_schema, create_pool
from tomato.gateway.limits import RateLimiter
from tomato.logs import hide_personal_details_in_logs
from tomato.teams import service_key

log = logging.getLogger("tomato.agent")

@asynccontextmanager
async def lifespan(app: FastAPI):
    hide_personal_details_in_logs()
    settings = app.state.settings = get_settings()
    pool = app.state.pool = await create_pool(settings.database_url)
    await apply_schema(pool)
    await apply_schema(pool, "agent.sql")
    await seed(pool)

    async def gateway_for(team: str, **limits) -> httpx.AsyncClient:
        key = await service_key(pool, team, **limits)
        return httpx.AsyncClient(base_url=settings.gateway_url, timeout=90, headers={"Authorization": f"Bearer {key}"})
    app.state.gateway = await gateway_for("Refund agent", budget_inr=settings.agent_budget_inr, rpm=60, blocked_topics=["politics"])
    app.state.analyst_gateway = await gateway_for("Platform analyst", budget_inr=settings.agent_budget_inr / 2, rpm=30)
    app.state.redis = aioredis.from_url(settings.redis_url, decode_responses=True, socket_timeout=0.5, socket_connect_timeout=0.5)
    app.state.visits = RateLimiter(app.state.redis, window_ms=3_600_000)      # visitors: per hour
    app.state.busy = set()                       # chats that are being answered right now
    app.state.tasks = set()
    yield
    await asyncio.gather(*app.state.tasks, return_exceptions=True)
    await app.state.gateway.aclose()
    await app.state.analyst_gateway.aclose()
    await app.state.redis.aclose()
    await pool.close()


async def let_in(request: Request) -> None:
    """Whoever may look at the whole control room may also talk to the agent. The refunds are play money."""
    request.state.caller = await caller_of(request)
    if request.state.caller.role == "team":
        raise HTTPException(403, "Please sign in as a visitor for this.")


app = FastAPI(title="Tomato Refund Agent", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
guarded = [Depends(let_in)]


class ChatIn(BaseModel):
    customer: str


class MessageIn(BaseModel):
    text: str = Field(min_length=1, max_length=2_000)


class QuestionIn(BaseModel):
    question: str = Field(min_length=3, max_length=500)


class FeedbackIn(BaseModel):
    trace_id: UUID
    good: bool


async def _customer_of(request: Request, chat_id: UUID) -> str:
    customer = await request.app.state.pool.fetchval("SELECT customer FROM agent_chats WHERE id = $1", chat_id)
    if customer is None:
        raise HTTPException(404, "No such chat.")
    return customer


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}


@app.get("/agent/customers", dependencies=guarded)
async def customers():
    return {"customers": [{"name": name, "city": person["city"]} for name, person in shop.DEMO.items()]}


@app.post("/agent/chats", status_code=201, dependencies=guarded)
async def start_chat(request: Request, body: ChatIn):
    if body.customer not in shop.DEMO:
        raise HTTPException(422, "No such customer.")
    return await get_chat(request, await shop.open_chat(request.app.state.pool, body.customer))


@app.get("/agent/chats/{chat_id}", dependencies=guarded)
async def get_chat(request: Request, chat_id: UUID):
    customer = await _customer_of(request, chat_id)
    return {"id": str(chat_id), "customer": customer, "session": f"refund-{chat_id}",
            "orders": await shop.orders(request.app.state.pool, chat_id, customer)}


@app.post("/agent/chats/{chat_id}/messages", dependencies=guarded)
async def say(request: Request, chat_id: UUID, body: MessageIn):
    """Server-Sent Events: one for every tool the agent uses, then the answer.

    The work itself runs as its own task. If the visitor closes the page in the middle, the agent
    still finishes: half a refund, or a refund that nobody wrote down, would be worse."""
    state = request.app.state
    customer = await _customer_of(request, chat_id)
    if chat_id in state.busy:
        raise HTTPException(409, "The agent is still answering your last message.")
    await not_too_often(request, "messages to the agent", 60)
    state.busy.add(chat_id)
    events: asyncio.Queue[dict | None] = asyncio.Queue()

    async def work() -> None:
        try:
            async for event in loop.answer(state.pool, state.gateway, chat_id, customer, body.text):
                events.put_nowait(event)
        except Exception:
            log.exception("the agent crashed")
            events.put_nowait({"type": "answer", "text": "I'm sorry, something went wrong on our side. Please try again.", "trouble": "crash"})
        finally:
            state.busy.discard(chat_id)
            events.put_nowait(None)

    task = asyncio.create_task(work())
    state.tasks.add(task)
    task.add_done_callback(state.tasks.discard)

    async def stream():
        while (event := await events.get()) is not None:
            yield f"data: {json.dumps(event)}\n\n"
    return StreamingResponse(stream(), media_type="text/event-stream")


@app.post("/agent/ask", dependencies=guarded)
async def ask(request: Request, body: QuestionIn):
    await not_too_often(request, "questions", 30)
    headers = {"Authorization": request.headers["authorization"]}      # the visitor's own key opens the MCP door
    try:
        async with httpx2.AsyncClient(base_url=request.app.state.settings.control_url, headers=headers, timeout=30) as control:
            return await analyst.ask(request.app.state.analyst_gateway, control, body.question)
    except Exception as e:  # noqa: BLE001
        log.warning("the analyst failed: %r", e)
        raise HTTPException(503, "The analyst can't be reached right now.") from None


@app.post("/agent/feedback", status_code=202, dependencies=guarded)
async def feedback(request: Request, body: FeedbackIn):
    r = await request.app.state.gateway.post("/v1/feedback", json={"trace_id": str(body.trace_id), "good": body.good})
    if r.status_code != 202:
        raise HTTPException(502, "The gateway did not take the feedback.")
    return {"status": "ok"}
