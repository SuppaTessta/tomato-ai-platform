"""The agent: a loop around a model.

A chatbot answers once. An agent goes round and round until the job is done:

    ask the model -> it wants to use a tool -> we use the tool -> we show it the result -> ask again

That's all. What makes it safe is everything around it: a limit on the rounds, rules in code
(shop.py), and a plan for the moment when no model answers at all.

Every question goes through the gateway, as for any other app. So the agent gets fallback, budget,
hidden phone numbers and traces without a line of code here.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

import asyncpg
import httpx

from tomato.agent import shop
from tomato.agent.tools import TOOLS, run_tool
from tomato.guardrails.pii import redact_request

log = logging.getLogger("tomato.agent")

PROMPT = "refund-agent"  # its text lives in the prompt registry, not in this code
MAX_ROUNDS = 8  # an agent without a limit can run in circles, and every round costs money
MAX_MESSAGES = 60

Event = dict[str, Any]


async def answer(
    pool: asyncpg.Pool, gateway: httpx.AsyncClient, chat_id: UUID, customer: str, text: str
) -> AsyncIterator[Event]:
    """Answers one message of the customer. Yields what happens, as it happens:
    {"type": "tool", ...} for every tool that was used, and finally {"type": "answer", ...}. Both say which
    call to the model led to it (trace_id), how long that took and what it cost."""
    chat = await pool.fetchrow("SELECT messages, prompt, version FROM agent_chats WHERE id = $1", chat_id)
    messages = json.loads(chat["messages"])
    instructions = {"id": chat["prompt"], "variables": {"customer_name": customer}}
    if chat["version"]:
        instructions["version"] = chat["version"]
    messages.append({"role": "user", "content": text})

    async def remember() -> None:
        # The gateway hides phone numbers from the models and in its records. We keep none either.
        clean = redact_request({"messages": messages})[0]["messages"]
        await pool.execute("UPDATE agent_chats SET messages = $2 WHERE id = $1", chat_id, json.dumps(clean))

    async def give_up(why: str, words: str) -> Event:
        """No model, or no end in sight: the customer still gets an answer, and a human the case."""
        ticket = await shop.hand_over(pool, chat_id, f"{why} The customer wrote: {text}")
        reply = f"{words} I have passed this on to a colleague, who will write to you within 24 hours. Your ticket is {ticket['ticket']}."
        messages.append({"role": "assistant", "content": reply})
        await remember()
        return {"type": "answer", "text": reply, "trouble": why}

    for _ in range(MAX_ROUNDS):
        started = time.perf_counter()
        try:
            r = await gateway.post(
                "/v1/chat/completions",
                headers={"X-Tomato-Session": f"refund-{chat_id}"},
                json={"model": "auto", "tools": TOOLS, "messages": messages[-MAX_MESSAGES:], "prompt": instructions},
            )
        except httpx.HTTPError as e:
            log.warning("the gateway did not answer: %r", e)
            yield await give_up("The gateway did not answer.", "I'm sorry, I can't look into this right now.")
            return
        if r.status_code != 200:
            code = (
                (r.json().get("error") or {}).get("code") if "json" in r.headers.get("content-type", "") else None
            ) or r.status_code
            if code == "blocked_topic":
                # We don't save this message. Otherwise it would travel along in every later request.
                yield {
                    "type": "answer",
                    "text": "I can only help with your orders and refunds.",
                    "trouble": "blocked_topic",
                }
                return
            log.warning("the gateway refused: %s", code)
            yield await give_up(f"The gateway refused ({code}).", "I'm sorry, I can't look into this right now.")
            return

        message = r.json()["choices"][0]["message"]
        seen = {
            "trace_id": r.headers.get("x-tomato-trace-id"),
            "model": r.headers.get("x-tomato-model"),
            "prompt": r.headers.get("x-tomato-prompt"),
            "ms": round((time.perf_counter() - started) * 1000),
            "cost_inr": float(r.headers.get("x-tomato-cost-inr", 0)),
        }
        calls = message.get("tool_calls") or []
        messages.append({k: v for k, v in message.items() if k in ("role", "content", "tool_calls") and v})
        if not calls:
            await remember()
            yield {"type": "answer", "text": message.get("content") or "", **seen}
            return
        for call in calls:
            result = await run_tool(pool, chat_id, customer, call)
            messages.append(
                {"role": "tool", "tool_call_id": call.get("id"), "content": json.dumps(result, ensure_ascii=False)}
            )
            yield {
                "type": "tool",
                "name": (call.get("function") or {}).get("name"),
                "arguments": (call.get("function") or {}).get("arguments"),
                "result": result,
                **seen,
            }
        await remember()  # money may have moved: this must not get lost, whatever comes next
    yield await give_up(f"No answer after {MAX_ROUNDS} rounds.", "I'm sorry, I could not solve this.")
