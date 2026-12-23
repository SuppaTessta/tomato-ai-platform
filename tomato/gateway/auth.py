"""Who is asking? Every request carries a team's API key."""

from __future__ import annotations

from typing import Any

from fastapi import Request

from tomato.security import hash_key


async def authenticate(request: Request) -> dict[str, Any] | None:
    """Read 'Authorization: Bearer <key>' and return the key's team, or None."""
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("bearer "):
        return None
    key = header[7:].strip()
    row = await request.app.state.pool.fetchrow(
        """SELECT k.id AS key_id, k.rpm, t.id AS team_id, t.name AS team_name,
                  t.routing_policy, t.budget_inr, t.token_budget, t.blocked_topics,
                  t.cache_enabled, t.cache_threshold, t.cache_ttl_s
           FROM api_keys k JOIN teams t ON t.id = k.team_id
           WHERE k.key_hash = $1 AND k.revoked_at IS NULL""",
        hash_key(key),
    )
    return dict(row) if row else None
