"""Taking notes out of a tray (a Redis Stream) without losing one.

Whoever takes a note confirms it only AFTER the work is done. If a program crashes before that, its
notes are handed to the next one after a while. So the same work can come twice, and the programs
that use this make sure that the second time changes nothing (see traces.py and shadows.py).
"""

from __future__ import annotations

import time
from typing import Any

import asyncpg
import redis.asyncio as aioredis
from redis.exceptions import ResponseError

# A note that can never be filed, however often we try. Everything else (database restarting,
# network trouble) is a reason to try again later.
UNUSABLE = (ValueError, KeyError, TypeError, asyncpg.DataError, asyncpg.IntegrityConstraintViolationError)

Note = tuple[str, dict[str, str]]                # its number in the stream, and its fields


class Tray:
    def __init__(self, redis: aioredis.Redis, stream: str, group: str, reader: str):
        self.redis, self.stream, self.group, self.reader = redis, stream, group, reader
        self._looked_for_leftovers = float("-inf")

    async def prepare(self) -> None:
        """Before the very first note, or when Redis was emptied."""
        try:                                     # id="0": include notes from before the first start
            await self.redis.xgroup_create(self.stream, self.group, id="0", mkstream=True)
        except ResponseError as e:
            if "BUSYGROUP" not in str(e):        # "this group already exists" is fine
                raise

    async def take(self, most: int, wait_ms: int, take_over_after_ms: int) -> list[Note]:
        """Up to `most` notes. If there are none, it waits a moment for a new one."""
        try:
            return await self._leftovers(most, take_over_after_ms) or await self._new(most, wait_ms)
        except ResponseError as e:
            if "NOGROUP" not in str(e):
                raise
            # Only now, and not after every trouble: when Redis is full it refuses to make a group, but
            # still hands out notes. And taking them away is exactly what gives it room again.
            await self.prepare()
            return []

    async def confirm(self, notes: list[Note]) -> None:
        ids = [note_id for note_id, _ in notes]
        async with self.redis.pipeline() as pipe:
            pipe.xack(self.stream, self.group, *ids)
            pipe.xdel(self.stream, *ids)         # the work is done: free the memory in Redis
            await pipe.execute()

    async def _new(self, most: int, wait_ms: int) -> list[Note]:
        reply: Any = await self.redis.xreadgroup(self.group, self.reader, {self.stream: ">"}, count=most, block=wait_ms)
        if isinstance(reply, dict):              # newer redis-py versions answer with a dictionary
            reply = list(reply.items())
        return _flatten(reply[0][1]) if reply else []

    async def _leftovers(self, most: int, take_over_after_ms: int) -> list[Note]:
        """Notes that were handed out but never confirmed: their reader probably crashed."""
        if time.monotonic() - self._looked_for_leftovers < take_over_after_ms / 2000:
            return []
        reply = await self.redis.xautoclaim(self.stream, self.group, self.reader, take_over_after_ms, "0-0", count=most)
        found = [note for note in reply[1] if note[1]]
        if not found:                            # as long as there are some, we look again at once
            self._looked_for_leftovers = time.monotonic()
        return found


def _flatten(entries: Any) -> list[Note]:
    """redis-py sometimes wraps the entries in one more list."""
    return entries[0] if entries and isinstance(entries[0], list) else entries
