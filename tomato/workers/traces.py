"""The filing clerk: takes traces out of the queue and files them in Postgres.

Start it with:  python -m tomato.workers.traces

What if this program crashes in the middle of its work? Redis Streams keep a list of notes
that were handed out but not yet confirmed. We confirm a note only AFTER it is safely in
Postgres. Notes of a crashed clerk are handed to the next one after half a minute. A note
can therefore be filed twice, but its id is the primary key, so the second time changes
nothing. "At least once" plus "twice does no harm" is as good as "exactly once".

Several clerks may work side by side: Redis gives each note to only one of them.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import socket
import time
import uuid
from datetime import datetime
from typing import Any

import asyncpg
import redis.asyncio as aioredis
from redis.exceptions import ResponseError

from tomato.config import get_settings
from tomato.db import apply_schema, create_pool
from tomato.gateway.trace import STREAM
from tomato.logs import hide_personal_details_in_logs

log = logging.getLogger("tomato.workers.traces")

GROUP = "filers"
BATCH = 200                      # filing 200 notes in one go is far quicker than 200 single trips
TAKE_OVER_AFTER_MS = 30_000

COLUMNS = ("id", "created_at", "team_id", "team_name", "key_id", "session_id", "route", "policy",
           "requested_model", "prompt", "prompt_version", "stream", "provider", "model", "status", "error_code", "prompt_tokens",
           "completion_tokens", "cost_inr", "latency_ms", "first_words_ms", "overhead_ms", "cache", "cache_info",
           "saved_inr", "fallback", "attempts", "guardrails", "request", "response")
_JSON = {"attempts", "cache_info", "guardrails", "request", "response"}
_UUID = {"id", "team_id", "key_id"}
_INSERT = (f"INSERT INTO traces ({', '.join(COLUMNS)}) VALUES "
           f"({', '.join(f'${i}' for i in range(1, len(COLUMNS) + 1))}) ON CONFLICT (id) DO NOTHING")

# A note that can never be filed, however often we try. Everything else (database restarting,
# network trouble) is a reason to try again later.
UNUSABLE = (ValueError, KeyError, TypeError, asyncpg.DataError, asyncpg.IntegrityConstraintViolationError)

Note = tuple[str, dict[str, str]]


def _row(fields: dict[str, str]) -> list[Any]:
    trace = json.loads(fields["trace"])
    row = []
    for name in COLUMNS:
        value = trace[name]
        if value is not None and name in _UUID:
            value = uuid.UUID(value)
        elif name in _JSON:
            value = None if value is None else json.dumps(value)
        elif name == "created_at":
            value = datetime.fromisoformat(value)
        row.append(value)
    return row


class TraceFiler:
    def __init__(self, redis: aioredis.Redis, pool: asyncpg.Pool, name: str):
        self.redis, self.pool, self.name = redis, pool, name
        self._looked_for_leftovers = float("-inf")

    async def prepare(self) -> None:
        try:                                     # id="0": include notes from before the first start
            await self.redis.xgroup_create(STREAM, GROUP, id="0", mkstream=True)
        except ResponseError as e:
            if "BUSYGROUP" not in str(e):        # "this group already exists" is fine
                raise

    async def run_once(self, wait_ms: int = 5000) -> int:
        """Take one handful of notes, file them, confirm them. Returns how many."""
        notes = await self._leftovers() or await self._new(wait_ms)
        if notes:
            await self._file(notes)
            ids = [note_id for note_id, _ in notes]
            async with self.redis.pipeline() as pipe:
                pipe.xack(STREAM, GROUP, *ids)
                pipe.xdel(STREAM, *ids)          # filed: free the memory in Redis
                await pipe.execute()
        return len(notes)

    async def _new(self, wait_ms: int) -> list[Note]:
        reply: Any = await self.redis.xreadgroup(GROUP, self.name, {STREAM: ">"}, count=BATCH, block=wait_ms)
        if isinstance(reply, dict):              # newer redis-py versions answer with a dictionary
            reply = list(reply.items())
        return _flatten(reply[0][1]) if reply else []

    async def _leftovers(self) -> list[Note]:
        """Notes that were handed out but never confirmed: their clerk probably crashed."""
        if time.monotonic() - self._looked_for_leftovers < TAKE_OVER_AFTER_MS / 2000:
            return []
        self._looked_for_leftovers = time.monotonic()
        reply = await self.redis.xautoclaim(STREAM, GROUP, self.name, TAKE_OVER_AFTER_MS, "0-0", count=BATCH)
        return [n for n in reply[1] if n[1]]

    async def _file(self, notes: list[Note]) -> None:
        try:
            await self.pool.executemany(_INSERT, [_row(fields) for _, fields in notes])
        except UNUSABLE:
            # One bad note must not block all others forever. File them one by one, and drop
            # only the ones that really can't be stored.
            for note_id, fields in notes:
                try:
                    await self.pool.execute(_INSERT, *_row(fields))
                except UNUSABLE as e:
                    log.error("dropping a trace that can't be stored (%s): %r", note_id, e)

    async def tidy_up(self, keep_days: int) -> None:
        await self.pool.execute("DELETE FROM traces WHERE created_at < now() - make_interval(days => $1)", keep_days)
        # Cached answers count for a week at most (see TeamIn in control/admin.py).
        await self.pool.execute("DELETE FROM cache_entries WHERE created_at < now() - interval '7 days'")


def _flatten(entries: Any) -> list[Note]:
    """redis-py sometimes wraps the entries in one more list."""
    return entries[0] if entries and isinstance(entries[0], list) else entries


async def work(stop: asyncio.Event) -> None:
    """Files traces until somebody sets `stop`."""
    settings = get_settings()
    pool = await create_pool(settings.database_url)
    await apply_schema(pool)
    redis = aioredis.from_url(settings.redis_url, decode_responses=True, socket_timeout=30)
    filer = TraceFiler(redis, pool, f"{socket.gethostname()}-{os.getpid()}")
    log.info("ready")
    ready, tidied = False, float("-inf")
    while not stop.is_set():
        try:
            if not ready:
                await filer.prepare()
                ready = True
            await filer.run_once()
            if time.monotonic() - tidied > 3600:
                await filer.tidy_up(settings.trace_days)
                tidied = time.monotonic()
        except Exception as e:  # noqa: BLE001
            # Redis or Postgres is away. The notes wait in the queue; nothing is confirmed.
            log.warning("filing paused, trying again in 2 s: %r", e)
            ready = False                        # a restarted, empty Redis needs its group again
            await asyncio.sleep(2)
    await redis.aclose()
    await pool.close()
    log.info("stopped")


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    hide_personal_details_in_logs()
    stop = asyncio.Event()                       # Docker says "please stop" with SIGTERM
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    await work(stop)


if __name__ == "__main__":
    asyncio.run(main())
