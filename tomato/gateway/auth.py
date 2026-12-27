"""Who is asking? Every request carries a team's API key, like an ID card at the canteen's door.

We remember whose card it is, so that Postgres isn't asked again for every request. But when an admin
revokes a key, it must stop working at once, not "within a minute". So there is a number in Redis, the
EDITION. The control room counts it up after every change of a team, a key or a route. A request reads
this number together with its rate limit, on a trip to Redis that it makes anyway (chat.py). Is it
another number than the one under which we remembered the card? Then Postgres is asked again.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import asyncpg
import redis.asyncio as aioredis
from fastapi import Request

from tomato.db import DATABASE_AWAY, in_time
from tomato.security import hash_key
from tomato.teams import EDITION

log = logging.getLogger("tomato.auth")

REMEMBER_S = 60  # in case the news of a change got lost on its way
MOST_CARDS = 5_000
PATIENCE_S = 3.0  # with Postgres, for a team that we don't know yet
SHORT_PATIENCE_S = 0.5  # for one that we know, and only want to ask about once more


class Cards:
    def __init__(self, pool: asyncpg.Pool, redis: aioredis.Redis):
        self.pool = pool
        self.redis = redis
        self._known: dict[str, tuple[str | None, float, dict[str, Any]]] = {}  # key -> edition, since when, team
        self._on_the_way: dict[str, asyncio.Task[dict[str, Any] | None]] = {}

    async def edition(self) -> str | None:
        """None: Redis can't tell us, so nothing that we remember can be trusted."""
        try:
            return str(await self.redis.get(EDITION) or 0)
        except Exception as e:  # noqa: BLE001
            log.warning("could not read the edition: %r", e)
            return None

    async def find(self, request: Request, fresh: bool = False) -> tuple[dict[str, Any] | None, str | None]:
        """The team of the key in 'Authorization: Bearer <key>' (None if there is no such key), and the
        edition it was remembered under. No edition: we have just asked Postgres, no doubt possible."""
        header = request.headers.get("authorization", "")
        if not header.lower().startswith("bearer "):
            return None, None
        key = hash_key(header[7:].strip())
        edition, since, team = self._known.get(key, (None, 0.0, None))
        if team and not fresh and time.monotonic() - since < REMEMBER_S:
            return team, edition
        # 50 requests with the same key in the same moment: the first one asks, the others wait for its answer.
        lookup = self._on_the_way.get(key)
        if lookup is None:
            lookup = self._on_the_way[key] = asyncio.create_task(self._ask_postgres(key))
            lookup.add_done_callback(lambda _: self._on_the_way.pop(key, None))
        try:
            patience_s = SHORT_PATIENCE_S if team and not fresh else PATIENCE_S
            # shield: if one of them hangs up, the others still get it
            return await in_time(asyncio.shield(lookup), patience_s), None
        except DATABASE_AWAY:
            if team and not fresh:  # Postgres is away. Then nobody can have changed the team
                self._known[key] = (edition, time.monotonic(), team)  # and we don't ask again for a minute
                return team, edition
            raise

    async def _ask_postgres(self, key: str) -> dict[str, Any] | None:
        edition = await self.edition()  # BEFORE we ask. If somebody changes the team right now, we notice next time
        row = await self.pool.fetchrow(
            """SELECT k.id AS key_id, k.rpm, t.id AS team_id, t.name AS team_name,
                      t.routing_policy, t.budget_inr, t.token_budget, t.blocked_topics,
                      t.cache_enabled, t.cache_threshold, t.cache_ttl_s,
                      t.owner NOT IN ('admin', 'platform') AS stranger,
                      s.id AS shadow_test, s.percent AS shadow_percent,
                      ARRAY(SELECT ROW(name, policy, providers) FROM routes WHERE team_id = t.id) AS routes
               FROM api_keys k JOIN teams t ON t.id = k.team_id
                    LEFT JOIN shadow_tests s ON s.team_id = t.id AND s.status = 'running'   -- one at most
               WHERE k.key_hash = $1 AND k.revoked_at IS NULL""",
            key,
        )
        self._known.pop(key, None)
        if row is None:
            return None
        team = {
            **row,
            "routes": {name: {"policy": policy, "providers": providers} for name, policy, providers in row["routes"]},
        }
        if len(self._known) >= MOST_CARDS:
            self._known.clear()
        if edition is not None:
            self._known[key] = (edition, time.monotonic(), team)
        return team
