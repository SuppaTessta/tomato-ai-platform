"""Creating teams and API keys (used by the control plane)."""

from __future__ import annotations

import logging
from typing import Any

import asyncpg
import redis.asyncio as aioredis

from tomato.security import hash_key, key_prefix, new_api_key

log = logging.getLogger("tomato.teams")

EDITION = "teams:edition"  # a number in Redis that goes up with every change of a team, key or route


async def announce_change(redis: aioredis.Redis) -> None:
    """Tells all gateways to forget what they remember about teams and keys (gateway/auth.py). If Redis
    can't be reached, the gateways can't read the number either, and ask Postgres for every request."""
    try:
        await redis.incr(EDITION)
    except Exception as e:  # noqa: BLE001
        log.warning("could not announce a change: %r", e)


async def create_team_with_key(
    pool: asyncpg.Pool,
    name: str,
    *,
    rpm: int | None = None,
    budget_inr: float | None = None,
    token_budget: int | None = None,
    blocked_topics: list[str] | None = None,
    routing_policy: str = "cheapest",
    owner: str = "admin",
) -> dict[str, Any]:
    """Create a team and one API key in a single transaction.

    A transaction means "both rows are saved, or neither is". Without it, a
    crash between the two inserts could leave a team with no key.
    The plain key is returned ONCE here and never stored.
    """
    key = new_api_key()
    async with pool.acquire() as conn, conn.transaction():
        team_id = await conn.fetchval(
            """INSERT INTO teams (name, budget_inr, token_budget, blocked_topics,
                                      routing_policy, owner)
                   VALUES ($1, $2, $3, $4, $5, $6) RETURNING id""",
            name,
            budget_inr,
            token_budget,
            blocked_topics or [],
            routing_policy,
            owner,
        )
        await conn.execute(
            """INSERT INTO api_keys (team_id, key_hash, key_prefix, rpm)
                   VALUES ($1, $2, $3, $4)""",
            team_id,
            hash_key(key),
            key_prefix(key),
            rpm,
        )
    return {"team_id": str(team_id), "api_key": key}


async def service_key(
    pool: asyncpg.Pool,
    team: str,
    *,
    budget_inr: float,
    rpm: int | None = None,
    blocked_topics: list[str] | None = None,
    policy: str = "cheapest",
) -> str:
    """The API key of one of our own programs (eval runner, refund agent).

    Each start makes a new key and removes the one from last time. Only its fingerprint is
    stored, so there is no secret that somebody has to keep in a file. The team is created at
    the first start. Later its settings belong to the admins, so we don't touch them.
    """
    key = new_api_key()
    async with pool.acquire() as conn, conn.transaction():
        team_id = await conn.fetchval(
            """INSERT INTO teams (name, budget_inr, blocked_topics, routing_policy, owner) VALUES ($1, $2, $3, $4, 'platform')
               ON CONFLICT (name) DO UPDATE SET owner = 'platform' RETURNING id""",
            team,
            budget_inr,
            blocked_topics or [],
            policy,
        )
        await conn.execute("DELETE FROM api_keys WHERE team_id = $1 AND name = 'service'", team_id)
        await conn.execute(
            "INSERT INTO api_keys (team_id, key_hash, key_prefix, name, rpm) VALUES ($1, $2, $3, 'service', $4)",
            team_id,
            hash_key(key),
            key_prefix(key),
            rpm,
        )
    return key
