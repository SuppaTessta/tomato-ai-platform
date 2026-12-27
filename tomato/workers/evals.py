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
import contextlib
import json
import logging
import signal
from typing import Any
from uuid import UUID

import asyncpg
import httpx
import redis.asyncio as aioredis

from tomato.budgets import BudgetTracker
from tomato.config import get_settings
from tomato.control.access import ADMINS, PLATFORM
from tomato.db import apply_schema, create_pool
from tomato.evals import grade, in_words, judge_request, request_for
from tomato.logs import hide_personal_details_in_logs
from tomato.teams import service_key
from tomato.workers.patience import PAUSES_S, ask_exactly

log = logging.getLogger("tomato.workers.evals")

TEAM = "Evals"
AT_ONCE = 4  # questions at the same time
DEAD_AFTER_S = 180

_CLAIM = f"""UPDATE eval_runs SET status = 'running', alive_at = now() WHERE id = (
                 SELECT id FROM eval_runs
                 WHERE status = 'waiting' OR (status = 'running' AND alive_at < now() - interval '{DEAD_AFTER_S} seconds')
                 ORDER BY created_at LIMIT 1 FOR UPDATE SKIP LOCKED) RETURNING *"""


class Runner:
    def __init__(
        self,
        pool: asyncpg.Pool,
        gateway: httpx.AsyncClient,
        budgets: BudgetTracker,
        pauses_s: tuple[float, ...] = PAUSES_S,
    ):
        self.pool, self.gateway, self.budgets, self.pauses_s = pool, gateway, budgets, pauses_s

    async def run_once(self) -> UUID | None:
        """Take one order and finish it. None: there was nothing to do."""
        run = await self.pool.fetchrow(_CLAIM)
        if run is None:
            return None
        examples = json.loads(run["examples"])
        done = {
            (r["example"], r["version"], r["model"])
            for r in await self.pool.fetch(
                "SELECT example, version, model FROM eval_results WHERE run_id = $1", run["id"]
            )
        }
        jobs = [
            (i, v, m)
            for i in range(len(examples))
            for v in run["versions"]
            for m in run["models"]
            if (i, v, m) not in done
        ]
        log.info("run %s: %d questions", run["id"], len(jobs))
        places = asyncio.Semaphore(AT_ONCE)
        visitor = run["owner"] not in (ADMINS, PLATFORM)

        async def one(i: int, version: int, model: str) -> None:
            async with places:
                if await self._still_wanted(run["id"]):
                    try:
                        result = await self.ask(run, examples[i], version, model)
                    except (AttributeError, LookupError, TypeError, ValueError) as e:
                        # A question that nobody can grade must not stop the others, again and again.
                        log.exception("run %s, example %d", run["id"], i)
                        result = (None, f"could not be graded: {e!r}"[:200], "", None, None, None)
                    if visitor:
                        await self.budgets.record_run(run["owner"], result[4] or 0)
                        if await self.budgets.no_more_runs(run["owner"]):
                            await self._stop(run["id"])
                    await self.pool.execute(
                        """INSERT INTO eval_results (run_id, example, version, model, passed, why, answer, latency_ms, cost_inr, trace_id)
                           VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10) ON CONFLICT DO NOTHING""",
                        run["id"],
                        i,
                        version,
                        model,
                        *result,
                    )

        await asyncio.gather(*(one(*job) for job in jobs))
        await self.pool.execute(
            "UPDATE eval_runs SET status = 'done', finished_at = now() WHERE id = $1 AND status = 'running'", run["id"]
        )
        return run["id"]

    async def _stop(self, run_id: UUID) -> None:
        await self.pool.execute(
            "UPDATE eval_runs SET status = 'stopped', finished_at = now() WHERE id = $1 AND status = 'running'", run_id
        )

    async def _still_wanted(self, run_id: UUID) -> bool:
        """Gives a sign of life, and notices when somebody pressed "stop"."""
        return (
            await self.pool.fetchval(
                "UPDATE eval_runs SET alive_at = now() WHERE id = $1 AND status = 'running' RETURNING true", run_id
            )
            or False
        )

    async def ask(self, run: asyncpg.Record, example: dict[str, Any], version: int, model: str) -> tuple:
        """(passed, why, answer, latency_ms, cost_inr, trace_id)"""
        body = {
            **request_for(example),
            "prompt": {"id": run["prompt"], "version": version, "variables": example.get("variables", {})},
        }
        reply = await ask_exactly(self.gateway, model, body, f"eval-{run['id']}", self.pauses_s)
        if reply.code == "invalid_json_output":
            return False, "not valid JSON, even after one repair", "", reply.latency_ms, None, reply.trace_id
        if reply.message is None:
            return None, reply.why, "", None, None, reply.trace_id
        passed, why = await self._grade(example, reply.message)
        return passed, why, in_words(reply.message), reply.latency_ms, reply.cost_inr, reply.trace_id

    async def _grade(self, example: dict[str, Any], message: dict[str, Any]) -> tuple[bool | None, str]:
        if example.get("check") != "judge":
            verdict = grade(example, message)
            return verdict.passed, verdict.why
        r = await self.gateway.post("/v1/chat/completions", json=judge_request(example, in_words(message)))
        word = (
            (r.json()["choices"][0]["message"].get("content") or "").strip(" .\n").upper()
            if r.status_code == 200
            else ""
        )
        if word not in ("YES", "NO"):
            return None, "the judge gave no clear answer"
        return word == "YES", "" if word == "YES" else f"the judge says no: {example['expected']}"


async def work(stop: asyncio.Event) -> None:
    """Does the orders until somebody sets `stop`."""
    settings = get_settings()
    pool = await create_pool(settings.database_url)
    redis = aioredis.from_url(settings.redis_url, decode_responses=True)
    await apply_schema(pool)
    key = await service_key(pool, TEAM, budget_inr=settings.evals_budget_inr)
    async with httpx.AsyncClient(
        base_url=settings.gateway_url, headers={"Authorization": f"Bearer {key}"}, timeout=120
    ) as gateway:
        runner = Runner(pool, gateway, BudgetTracker(redis))
        log.info("ready")
        while not stop.is_set():
            try:
                worked = await runner.run_once()
            except Exception as e:  # noqa: BLE001
                log.warning("trying again in 2 s: %r", e)
                worked = None
            if worked is None:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), 2)
    await redis.aclose()
    await pool.close()
    log.info("stopped")


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    hide_personal_details_in_logs()
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    await work(stop)


if __name__ == "__main__":
    asyncio.run(main())
