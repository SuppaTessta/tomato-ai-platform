"""Who is asking? Every request carries a team's API key."""

from __future__ import annotations

import asyncio
from typing import Any

import asyncpg
from fastapi import Request

from tomato.security import hash_key

# Questions to Postgres that are on their way right now, by key.
_on_the_way: dict[str, asyncio.Task[asyncpg.Record | None]] = {}


async def _look_up(pool: asyncpg.Pool, key_hash: str) -> asyncpg.Record | None:
    return await pool.fetchrow(
        """SELECT k.id AS key_id, k.rpm, t.id AS team_id, t.name AS team_name,
                  t.routing_policy, t.budget_inr, t.token_budget, t.blocked_topics,
                  t.cache_enabled, t.cache_threshold, t.cache_ttl_s
           FROM api_keys k JOIN teams t ON t.id = k.team_id
           WHERE k.key_hash = $1 AND k.revoked_at IS NULL""",
        key_hash)


async def authenticate(request: Request) -> dict[str, Any] | None:
    """Read 'Authorization: Bearer <key>' and return the key's team, or None.

    If 50 requests of a team arrive together, the first one asks Postgres and the others wait for
    the same answer. That is not a cache: as soon as the answer is here, it is forgotten. So a
    revoked key and a changed limit still count from the very next request on.
    """
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("bearer "):
        return None
    key_hash = hash_key(header[7:].strip())
    lookup = _on_the_way.get(key_hash)
    if lookup is None:
        lookup = _on_the_way[key_hash] = asyncio.create_task(_look_up(request.app.state.pool, key_hash))
        lookup.add_done_callback(lambda _: _on_the_way.pop(key_hash, None))
    row = await asyncio.shield(lookup)                # shield: if one customer hangs up, the others still get it
    return dict(row) if row else None
