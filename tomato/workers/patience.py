"""Ask exactly this model, and be patient if it is busy.

For customers the gateway's fallback is a blessing: if one model can't answer, another one does. But the
eval runner and the shadow clerk want to know what THIS model says. So if another one has answered, we
wait and ask again. After the last try the model gave "no answer", which is not the same as a bad one.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import httpx

PAUSES_S = (3, 15, 45)  # free AI keys allow only a few questions per minute
# Asking again can't help: the request is wrong (400, 413), our own key or budget is the problem (401,
# budget_exceeded), or the model did answer, but not in the format that was asked for.
FINAL = {400, 401, 413, "budget_exceeded", "invalid_json_output"}


@dataclass
class Reply:
    message: dict[str, Any] | None = None  # None: no answer from this model ...
    why: str = ""  # ... and this is the reason,
    code: str | None = None  # with the gateway's short name for it
    latency_ms: float | None = None
    cost_inr: float | None = None
    trace_id: UUID | None = None


async def ask_exactly(
    gateway: httpx.AsyncClient, model: str, body: dict[str, Any], session: str, pauses_s: tuple[float, ...] = PAUSES_S
) -> Reply:
    reply = Reply()
    for pause in (*pauses_s, None):
        started = time.perf_counter()
        try:
            r = await gateway.post(
                "/v1/chat/completions",
                json={**body, "model": model, "stream": False},
                headers={"X-Tomato-Session": session, "X-Tomato-Cache": "off"},
            )  # off: the model's own answer, not a saved one
        except httpx.HTTPError as e:
            reply = Reply(why=f"the gateway did not answer: {e!r}")
        else:
            reply = _read(r, model, (time.perf_counter() - started) * 1000)
            if reply.message or FINAL & {r.status_code, reply.code}:
                break
        if pause is not None:
            await asyncio.sleep(pause)
    return reply


def _read(r: httpx.Response, model: str, latency_ms: float) -> Reply:
    trace_id = UUID(r.headers["x-tomato-trace-id"]) if "x-tomato-trace-id" in r.headers else None
    if r.status_code == 200:
        answered_by = f"{r.headers.get('x-tomato-provider')}/{r.headers.get('x-tomato-model')}"
        if answered_by != model:
            return Reply(why=f"busy, {answered_by} answered instead", trace_id=trace_id)
        return Reply(
            r.json()["choices"][0]["message"],
            latency_ms=latency_ms,
            cost_inr=float(r.headers.get("x-tomato-cost-inr", 0)),
            trace_id=trace_id,
        )
    error = (r.json().get("error") or {}) if "json" in r.headers.get("content-type", "") else {}
    return Reply(
        why=f"{r.status_code} {error.get('code') or ''}: {error.get('message', r.text)}"[:500],
        code=error.get("code"),
        latency_ms=latency_ms,
        trace_id=trace_id,
    )
