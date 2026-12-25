"""Admin API: manage teams, API keys, budgets and routes.

Every endpoint needs  Authorization: Bearer <ADMIN_TOKEN>  (see access.py).
"""

from __future__ import annotations

from typing import Any, Literal
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from tomato.control.access import OWN_TEAMS, check_access, hands_off, is_locked
from tomato.security import hash_key, key_prefix, new_api_key
from tomato.teams import announce_change, create_team_with_key

Policy = Literal["cheapest", "fastest", "best_quality"]


router = APIRouter(prefix="/api/admin", dependencies=[Depends(check_access)])


# Pydantic models describe what a valid request looks like. FastAPI checks every
# request against them and answers 422 with a clear message when something is off.
# extra="forbid" turns a typo like "budgt_inr" into an error instead of silence.
class TeamIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=80)
    routing_policy: Policy = "cheapest"
    budget_inr: float | None = Field(default=None, ge=0)
    token_budget: int | None = Field(default=None, ge=0)
    blocked_topics: list[str] = []
    rpm: int | None = Field(default=None, ge=0)      # for the team's first key


class TeamPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    routing_policy: Policy | None = None
    budget_inr: float | None = Field(default=None, ge=0)
    token_budget: int | None = Field(default=None, ge=0)
    blocked_topics: list[str] | None = None
    cache_enabled: bool | None = None
    cache_threshold: float | None = Field(default=None, ge=0.5, le=1)
    cache_ttl_s: int | None = Field(default=None, ge=1, le=7 * 24 * 3600)


# What an admin may change about a team, and which of these may be empty (= no limit).
EDITABLE = tuple(TeamPatch.model_fields)
MAY_BE_NULL = {"budget_inr", "token_budget"}


class KeyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(default="default", max_length=80)
    rpm: int | None = Field(default=None, ge=0)


class KeyPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rpm: int | None = Field(default=None, ge=0)


class RouteIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    policy: Policy
    providers: list[str] | None = None


async def _team_or_404(request: Request, team_id: UUID, change: bool = True) -> asyncpg.Record:
    row = await request.app.state.pool.fetchrow("SELECT * FROM teams WHERE id = $1", team_id)
    if row is None:
        raise HTTPException(404, "No such team.")
    if change:
        hands_off(request, row["name"], OWN_TEAMS)
    return row


async def _guard_key(request: Request, key_id: UUID) -> None:
    team = await request.app.state.pool.fetchval(
        "SELECT t.name FROM api_keys k JOIN teams t ON t.id = k.team_id WHERE k.id = $1", key_id)
    if team is None:
        raise HTTPException(404, "No such key.")
    hands_off(request, team, OWN_TEAMS)


async def _team_view(request: Request, t: asyncpg.Record) -> dict[str, Any]:
    pool, team_id = request.app.state.pool, t["id"]
    keys = await pool.fetch(
        "SELECT id, name, key_prefix, rpm, revoked_at, created_at FROM api_keys "
        "WHERE team_id = $1 ORDER BY created_at", team_id)
    routes = await pool.fetch(
        "SELECT name, policy, providers FROM routes WHERE team_id = $1 ORDER BY name", team_id)
    try:
        u = await request.app.state.budgets.usage(str(team_id))
        used = {"period": u.period, "spent_inr": round(u.spent_inr, 6), "tokens": u.tokens,
                "requests": u.requests, "cache_lookups": u.cache_lookups, "cache_hits": u.cache_hits}
    except Exception:  # noqa: BLE001
        used = None    # Redis is down: say "unknown", never "0"
    return {
        "id": str(team_id), "name": t["name"], "routing_policy": t["routing_policy"],
        "budget_inr": float(t["budget_inr"]) if t["budget_inr"] is not None else None,
        "token_budget": t["token_budget"], "blocked_topics": t["blocked_topics"],
        "cache_enabled": t["cache_enabled"], "cache_threshold": round(t["cache_threshold"], 4),
        "cache_ttl_s": t["cache_ttl_s"],
        "usage": used,
        "keys": [{"id": str(k["id"]), "name": k["name"], "prefix": k["key_prefix"],
                  "rpm": k["rpm"], "revoked": k["revoked_at"] is not None,
                  "created_at": k["created_at"].isoformat()} for k in keys],
        "routes": [dict(r) for r in routes],
        "locked": is_locked(request, t["name"], OWN_TEAMS),
    }


# ---------- teams ----------

@router.get("/teams")
async def list_teams(request: Request, include_eval: bool = False):
    # Teams made by the test hook are hidden by default so they don't bury the real ones.
    rows = await request.app.state.pool.fetch(
        "SELECT * FROM teams WHERE $1 OR name NOT LIKE 'eval-%' ORDER BY name LIMIT 200",
        include_eval)
    return {"teams": [await _team_view(request, t) for t in rows]}


@router.post("/teams", status_code=201)
async def create_team(request: Request, body: TeamIn):
    pool = request.app.state.pool
    if body.name.startswith("eval-"):
        raise HTTPException(422, "Names starting with 'eval-' are reserved for the test hook.")
    try:
        created = await create_team_with_key(pool, **body.model_dump())
    except asyncpg.UniqueViolationError:
        raise HTTPException(409, "A team with this name already exists.") from None
    view = await _team_view(request, await _team_or_404(request, UUID(created["team_id"]), change=False))
    # The only moment the full key is ever visible. We store just its hash.
    return {"api_key": created["api_key"], "team": view}


@router.get("/teams/{team_id}")
async def get_team(request: Request, team_id: UUID):
    return await _team_view(request, await _team_or_404(request, team_id, change=False))


@router.delete("/teams/{team_id}")
async def delete_team(request: Request, team_id: UUID):
    """With its keys, routes and saved answers. Its traces stay: history doesn't change."""
    await _team_or_404(request, team_id)
    await request.app.state.pool.execute("DELETE FROM teams WHERE id = $1", team_id)
    await announce_change(request.app.state.redis)
    return {"deleted": str(team_id)}


@router.patch("/teams/{team_id}")
async def update_team(request: Request, team_id: UUID, body: TeamPatch):
    """Change only the fields that were sent. Sending null for a budget removes
    the limit; leaving the field out keeps it as it was."""
    pool = request.app.state.pool
    t = await _team_or_404(request, team_id)
    sent = body.model_dump(exclude_unset=True)
    for field, value in sent.items():
        if value is None and field not in MAY_BE_NULL:
            raise HTTPException(422, f"{field} can't be null.")
    new = [sent.get(field, t[field]) for field in EDITABLE]
    # The column names come from our own list above, never from the request.
    columns = ", ".join(f"{field} = ${i}" for i, field in enumerate(EDITABLE, 2))
    row = await pool.fetchrow(f"UPDATE teams SET {columns} WHERE id = $1 RETURNING *", team_id, *new)
    await announce_change(request.app.state.redis)
    return await _team_view(request, row)


@router.delete("/teams/{team_id}/cache")
async def clear_cache(request: Request, team_id: UUID):
    """Forget all saved answers of a team, e.g. after a wrong one got in or a price changed."""
    pool = request.app.state.pool
    await _team_or_404(request, team_id)
    gone = await pool.execute("DELETE FROM cache_entries WHERE team_id = $1", team_id)
    return {"removed": int(gone.split()[-1])}


# ---------- keys ----------

@router.post("/teams/{team_id}/keys", status_code=201)
async def create_key(request: Request, team_id: UUID, body: KeyIn):
    pool = request.app.state.pool
    await _team_or_404(request, team_id)
    key = new_api_key()
    key_id = await pool.fetchval(
        """INSERT INTO api_keys (team_id, key_hash, key_prefix, name, rpm)
           VALUES ($1, $2, $3, $4, $5) RETURNING id""",
        team_id, hash_key(key), key_prefix(key), body.name, body.rpm)
    return {"id": str(key_id), "api_key": key}


@router.patch("/keys/{key_id}")
async def update_key(request: Request, key_id: UUID, body: KeyPatch):
    if "rpm" not in body.model_fields_set:
        raise HTTPException(422, "Nothing to change: send rpm.")
    await _guard_key(request, key_id)
    await request.app.state.pool.execute("UPDATE api_keys SET rpm = $2 WHERE id = $1", key_id, body.rpm)
    await announce_change(request.app.state.redis)
    return {"id": str(key_id), "rpm": body.rpm}


@router.delete("/keys/{key_id}")
async def revoke_key(request: Request, key_id: UUID):
    """Revoke, don't delete: the row stays, so old usage can still be traced to it."""
    await _guard_key(request, key_id)
    await request.app.state.pool.execute("UPDATE api_keys SET revoked_at = COALESCE(revoked_at, now()) WHERE id = $1", key_id)
    await announce_change(request.app.state.redis)
    return {"id": str(key_id), "revoked": True}


# ---------- routes ----------

@router.put("/teams/{team_id}/routes/{name}")
async def save_route(request: Request, team_id: UUID, name: str, body: RouteIn):
    if name == "default":
        raise HTTPException(422, "'default' always follows the team's routing_policy.")
    known = {p.name for p in request.app.state.settings.providers()}
    unknown = [p for p in body.providers or [] if p not in known]
    if unknown:
        raise HTTPException(422, f"Unknown providers: {unknown}. Known: {sorted(known)}")
    pool = request.app.state.pool
    await _team_or_404(request, team_id)
    row = await pool.fetchrow(
        """INSERT INTO routes (team_id, name, policy, providers) VALUES ($1, $2, $3, $4)
           ON CONFLICT (team_id, name) DO UPDATE SET policy = $3, providers = $4
           RETURNING name, policy, providers""",
        team_id, name, body.policy, body.providers or None)
    await announce_change(request.app.state.redis)
    return dict(row)


@router.delete("/teams/{team_id}/routes/{name}")
async def delete_route(request: Request, team_id: UUID, name: str):
    await _team_or_404(request, team_id)
    done = await request.app.state.pool.fetchval(
        "DELETE FROM routes WHERE team_id = $1 AND name = $2 RETURNING name", team_id, name)
    if done is None:
        raise HTTPException(404, "No such route.")
    await announce_change(request.app.state.redis)
    return {"deleted": name}
