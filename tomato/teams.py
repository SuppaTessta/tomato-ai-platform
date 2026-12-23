"""Creating teams and API keys (used by the control plane)."""

from __future__ import annotations

import uuid
from typing import Any

import asyncpg

from tomato.security import hash_key, key_prefix, new_api_key


async def create_team_with_key(pool: asyncpg.Pool, name: str, *, rpm: int | None = None,
                               budget_inr: float | None = None,
                               token_budget: int | None = None,
                               blocked_topics: list[str] | None = None,
                               routing_policy: str = "cheapest") -> dict[str, Any]:
    """Create a team and one API key in a single transaction.

    A transaction means "both rows are saved, or neither is". Without it, a
    crash between the two inserts could leave a team with no key.
    The plain key is returned ONCE here and never stored.
    """
    key = new_api_key()
    async with pool.acquire() as conn:
        async with conn.transaction():
            team_id = await conn.fetchval(
                """INSERT INTO teams (name, budget_inr, token_budget, blocked_topics,
                                      routing_policy)
                   VALUES ($1, $2, $3, $4, $5) RETURNING id""",
                name, budget_inr, token_budget, blocked_topics or [], routing_policy,
            )
            await conn.execute(
                """INSERT INTO api_keys (team_id, key_hash, key_prefix, rpm)
                   VALUES ($1, $2, $3, $4)""",
                team_id, hash_key(key), key_prefix(key), rpm,
            )
    return {"team_id": str(team_id), "api_key": key}


async def service_key(pool: asyncpg.Pool, team: str, *, budget_inr: float, rpm: int | None = None,
                      blocked_topics: list[str] | None = None) -> str:
    """The API key of one of our own programs (eval runner, refund agent).

    Each start makes a new key and removes the one from last time. Only its fingerprint is
    stored, so there is no secret that somebody has to keep in a file. The team is created at
    the first start. Later its settings belong to the admins, so we don't touch them.
    """
    key = new_api_key()
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute("INSERT INTO teams (name, budget_inr, blocked_topics) VALUES ($1, $2, $3) ON CONFLICT (name) DO NOTHING",
                           team, budget_inr, blocked_topics or [])
        team_id = await conn.fetchval("SELECT id FROM teams WHERE name = $1", team)
        await conn.execute("DELETE FROM api_keys WHERE team_id = $1 AND name = 'service'", team_id)
        await conn.execute("INSERT INTO api_keys (team_id, key_hash, key_prefix, name, rpm) VALUES ($1, $2, $3, 'service', $4)",
                           team_id, hash_key(key), key_prefix(key), rpm)
    return key


def eval_team_name() -> str:
    return "eval-" + uuid.uuid4().hex[:10]
