"""The eval runner: does the test runs that somebody ordered in the control room.

Start it with:  python -m tomato.workers.evals

A run asks every example, with every chosen prompt version, on every chosen model, and grades the
answers. That can take minutes, so it happens here, in the background.

It asks through the gateway, like every other app, with the key of its own team "Evals". So test
runs have traces, a budget and a price, and they test what customers really get.

Orders wait in a Postgres table. Redis Streams would work too, but there are only a few orders a
day, and each one needs a status that people can look at. If the runner dies in the middle, its
sign of life gets old. After the restart the order is taken again, and only what is missing is
asked. (SKIP LOCKED: should two runners overlap for a moment, they don't take the same order.)
"""

from __future__ import annotations

import asyncio
import json
import logging
import signal
import time
from typing import Any
from uuid import UUID

import asyncpg
import httpx

from tomato.config import get_settings
from tomato.db import apply_schema, create_pool
from tomato.evals import grade, in_words, judge_request, request_for
from tomato.logs import hide_personal_details_in_logs
from tomato.security import hash_key, key_prefix, new_api_key

log = logging.getLogger("tomato.workers.evals")

TEAM = "Evals"
AT_ONCE = 4                                      # questions at the same time
DEAD_AFTER_S = 180
# If a model is busy (free keys allow only a few questions per minute), wait and ask again.
PAUSES_S = (3, 15, 45)

_CLAIM = f"""UPDATE eval_runs SET status = 'running', alive_at = now() WHERE id = (
                 SELECT id FROM eval_runs
                 WHERE status = 'waiting' OR (status = 'running' AND alive_at < now() - interval '{DEAD_AFTER_S} seconds')
                 ORDER BY created_at LIMIT 1 FOR UPDATE SKIP LOCKED) RETURNING *"""


async def own_key(pool: asyncpg.Pool, budget_inr: float) -> str:
    """A fresh API key for the team "Evals" at every start. Only its fingerprint is stored, so
    nobody has to keep it in a file, and the one from last time stops working."""
    key = new_api_key()
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute("INSERT INTO teams (name, budget_inr) VALUES ($1, $2) ON CONFLICT (name) DO NOTHING", TEAM, budget_inr)
        team_id = await conn.fetchval("SELECT id FROM teams WHERE name = $1", TEAM)
        await conn.execute("DELETE FROM api_keys WHERE team_id = $1 AND name = 'eval-runner'", team_id)
        await conn.execute("INSERT INTO api_keys (team_id, key_hash, key_prefix, name) VALUES ($1, $2, $3, 'eval-runner')",
                           team_id, hash_key(key), key_prefix(key))
    return key


class Runner:
    def __init__(self, pool: asyncpg.Pool, gateway: httpx.AsyncClient, pauses_s: tuple[float, ...] = PAUSES_S):
        self.pool, self.gateway, self.pauses_s = pool, gateway, pauses_s

    async def run_once(self) -> UUID | None:
        """Take one order and finish it. None: there was nothing to do."""
        run = await self.pool.fetchrow(_CLAIM)
        if run is None:
            return None
        examples = json.loads(run["examples"])
        done = {(r["example"], r["version"], r["model"]) for r in await self.pool.fetch(
            "SELECT example, version, model FROM eval_results WHERE run_id = $1", run["id"])}
        jobs = [(i, v, m) for i in range(len(examples)) for v in run["versions"] for m in run["models"]
                if (i, v, m) not in done]
        log.info("run %s: %d questions", run["id"], len(jobs))
        places = asyncio.Semaphore(AT_ONCE)

        async def one(i: int, version: int, model: str) -> None:
            async with places:
                if await self._still_wanted(run["id"]):
                    result = await self.ask(run, examples[i], version, model)
                    await self.pool.execute(
                        """INSERT INTO eval_results (run_id, example, version, model, passed, why, answer, latency_ms, cost_inr, trace_id)
                           VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10) ON CONFLICT DO NOTHING""",
                        run["id"], i, version, model, *result)

        await asyncio.gather(*(one(*job) for job in jobs))
        await self.pool.execute("UPDATE eval_runs SET status = 'done', finished_at = now() WHERE id = $1 AND status = 'running'", run["id"])
        return run["id"]

    async def _still_wanted(self, run_id: UUID) -> bool:
        """Gives a sign of life, and notices when somebody pressed "stop"."""
        return await self.pool.fetchval("UPDATE eval_runs SET alive_at = now() WHERE id = $1 AND status = 'running' RETURNING true", run_id) or False

    async def ask(self, run: asyncpg.Record, example: dict[str, Any], version: int, model: str) -> tuple:
        """(passed, why, answer, latency_ms, cost_inr, trace_id)"""
        body = {**request_for(example), "model": model,
                "prompt": {"id": run["prompt"], "version": version, "variables": example.get("variables", {})}}
        headers = {"X-Tomato-Session": f"eval-{run['id']}", "X-Tomato-Cache": "off"}   # we want the model's own answer
        why = ""
        for pause in (*self.pauses_s, None):
            started = time.perf_counter()
            try:
                r = await self.gateway.post("/v1/chat/completions", json=body, headers=headers)
            except httpx.HTTPError as e:
                why = f"the gateway did not answer: {e!r}"
            else:
                latency_ms = (time.perf_counter() - started) * 1000
                answered_by = f"{r.headers.get('x-tomato-provider')}/{r.headers.get('x-tomato-model')}"
                trace_id = UUID(r.headers["x-tomato-trace-id"]) if "x-tomato-trace-id" in r.headers else None
                if r.status_code == 200 and answered_by == model:
                    message = r.json()["choices"][0]["message"]
                    passed, why = await self._grade(example, message)
                    return passed, why, in_words(message), latency_ms, float(r.headers.get("x-tomato-cost-inr", 0)), trace_id
                if r.status_code == 200:         # the fallback helped, but we wanted to test THIS model
                    why = f"busy, {answered_by} answered instead"
                else:
                    error = (r.json().get("error") or {}) if "json" in r.headers.get("content-type", "") else {}
                    why = f"{r.status_code} {error.get('code') or ''}: {error.get('message', r.text)}"[:500]
                    if error.get("code") == "invalid_json_output":
                        return False, "not valid JSON, even after one repair", "", latency_ms, None, trace_id
                    if r.status_code in (400, 401, 413):
                        break                    # asking again can't help
            if pause is not None:
                await asyncio.sleep(pause)
        return None, why, "", None, None, None

    async def _grade(self, example: dict[str, Any], message: dict[str, Any]) -> tuple[bool | None, str]:
        if example.get("check") != "judge":
            verdict = grade(example, message)
            return verdict.passed, verdict.why
        r = await self.gateway.post("/v1/chat/completions", json=judge_request(example, in_words(message)))
        word = (r.json()["choices"][0]["message"].get("content") or "").strip(" .\n").upper() if r.status_code == 200 else ""
        if word not in ("YES", "NO"):
            return None, "the judge gave no clear answer"
        return word == "YES", "" if word == "YES" else f"the judge says no: {example['expected']}"


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    hide_personal_details_in_logs()
    settings = get_settings()
    pool = await create_pool(settings.database_url)
    await apply_schema(pool)
    key = await own_key(pool, settings.evals_budget_inr)
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    async with httpx.AsyncClient(base_url=settings.gateway_url, headers={"Authorization": f"Bearer {key}"}, timeout=120) as gateway:
        runner = Runner(pool, gateway)
        log.info("ready")
        while not stop.is_set():
            try:
                worked = await runner.run_once()
            except Exception as e:  # noqa: BLE001
                log.warning("trying again in 2 s: %r", e)
                worked = None
            if worked is None:
                try:
                    await asyncio.wait_for(stop.wait(), 2)
                except asyncio.TimeoutError:
                    pass
    await pool.close()
    log.info("stopped")


if __name__ == "__main__":
    asyncio.run(main())
