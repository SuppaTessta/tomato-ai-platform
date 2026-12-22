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


def eval_team_name() -> str:
    return "eval-" + uuid.uuid4().hex[:10]
