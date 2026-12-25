"""Admin API: manage teams, API keys, budgets and routes.

Every endpoint needs  Authorization: Bearer <key>.  Who may do what is written in access.py.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from tomato.control.access import (
    ADMINS,
    PLATFORM,
    check_access,
    may_change,
    must_own,
    not_too_often,
    visible_team,
)
from tomato.security import hash_key, key_prefix, new_api_key
from tomato.teams import announce_change, create_team_with_key

Policy = Literal["cheapest", "fastest", "best_quality"]
# The upper ends are not meant to be reached. They keep the numbers inside what the database can store.
Rupees = Annotated[float, Field(ge=0, le=10_000_000)]
Tokens = Annotated[int, Field(ge=0, le=10**15)]
PerMinute = Annotated[int, Field(ge=0, le=1_000_000)]
Topics = Annotated[list[Annotated[str, Field(max_length=100)]], Field(max_length=20)]
VISITORS_TEAMS_PER_HOUR = 20


router = APIRouter(prefix="/api/admin", dependencies=[Depends(check_access)])


# Pydantic models describe what a valid request looks like. FastAPI checks every
# request against them and answers 422 with a clear message when something is off.
# extra="forbid" turns a typo like "budgt_inr" into an error instead of silence.
class TeamIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=80)
    routing_policy: Policy = "cheapest"
    budget_inr: Rupees | None = None
    token_budget: Tokens | None = None
    blocked_topics: Topics = []
    rpm: PerMinute | None = None  # for the team's first key


class TeamPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    routing_policy: Policy | None = None
    budget_inr: Rupees | None = None
    token_budget: Tokens | None = None
    blocked_topics: Topics | None = None
    cache_enabled: bool | None = None
    cache_threshold: float | None = Field(default=None, ge=0.5, le=1)
    cache_ttl_s: int | None = Field(default=None, ge=1, le=7 * 24 * 3600)


# What an admin may change about a team, and which of these may be empty (= no limit).
EDITABLE = tuple(TeamPatch.model_fields)
MAY_BE_NULL = {"budget_inr", "token_budget"}


class KeyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(default="default", max_length=80)
    rpm: PerMinute | None = None


class KeyPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rpm: PerMinute | None = None


class RouteIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    policy: Policy
    providers: list[str] | None = None


async def _team(request: Request, team_id: UUID) -> asyncpg.Record:
    row = await request.app.state.pool.fetchrow("SELECT * FROM teams WHERE id = $1", team_id)
    if row is None or visible_team(request, team_id) != team_id:
        raise HTTPException(404, "No such team.")
    return row


async def _team_to_change(request: Request, team_id: UUID) -> asyncpg.Record:
    team = await _team(request, team_id)
    must_own(request, team["owner"], team["name"])
    return team


async def _guard_key(request: Request, key_id: UUID) -> None:
    team = await request.app.state.pool.fetchrow(
        "SELECT t.name, t.owner FROM api_keys k JOIN teams t ON t.id = k.team_id WHERE k.id = $1", key_id
    )
    if team is None:
        raise HTTPException(404, "No such key.")
    must_own(request, team["owner"], team["name"])


def _affordable(request: Request, budget_inr: float | None) -> None:
    """Visitors spend real money, too. So their teams need a budget, and not a large one."""
    most = request.app.state.settings.strangers_team_max_inr
    if request.state.caller.role == "visitor" and (budget_inr is None or budget_inr > most):
        raise HTTPException(422, f"A visitor's team needs a monthly budget of at most ₹{most:g}.")


async def _team_view(request: Request, t: asyncpg.Record) -> dict[str, Any]:
    pool, team_id = request.app.state.pool, t["id"]
    keys = await pool.fetch(
        "SELECT id, name, key_prefix, rpm, revoked_at, created_at FROM api_keys WHERE team_id = $1 ORDER BY created_at",
        team_id,
    )
    routes = await pool.fetch("SELECT name, policy, providers FROM routes WHERE team_id = $1 ORDER BY name", team_id)
    try:
        u = await request.app.state.budgets.usage(str(team_id))
        used = {
            "period": u.period,
            "spent_inr": round(u.spent_inr, 6),
            "tokens": u.tokens,
            "requests": u.requests,
            "cache_lookups": u.cache_lookups,
            "cache_hits": u.cache_hits,
        }
    except Exception:  # noqa: BLE001
        used = None  # Redis is down: say "unknown", never "0"
    return {
        "id": str(team_id),
        "name": t["name"],
        "routing_policy": t["routing_policy"],
        "budget_inr": float(t["budget_inr"]) if t["budget_inr"] is not None else None,
        "token_budget": t["token_budget"],
        "blocked_topics": t["blocked_topics"],
        "cache_enabled": t["cache_enabled"],
        "cache_threshold": round(t["cache_threshold"], 4),
        "cache_ttl_s": t["cache_ttl_s"],
        "usage": used,
        "keys": [
            {
                "id": str(k["id"]),
                "name": k["name"],
                "prefix": k["key_prefix"],
                "rpm": k["rpm"],
                "revoked": k["revoked_at"] is not None,
                "created_at": k["created_at"].isoformat(),
            }
            for k in keys
        ],
        "routes": [dict(r) for r in routes],
        "owner": t["owner"],
        "locked": not may_change(request, t["owner"]),
    }


# ---------- teams ----------


@router.get("/teams")
async def list_teams(request: Request, strangers: bool = False):
    # First those of the caller. Teams of the test hook and of other visitors are left out unless somebody
    # asks for them, so that they don't bury the real ones.
    rows = await request.app.state.pool.fetch(
        """SELECT * FROM teams WHERE ($1::uuid IS NULL OR id = $1) AND ($1 IS NOT NULL OR $2 OR owner IN ($3, $4, $5))
           ORDER BY owner = $5 DESC, name LIMIT 200""",
        visible_team(request, None),
        strangers,
        ADMINS,
        PLATFORM,
        request.state.caller.name,
    )
    return {"teams": [await _team_view(request, t) for t in rows]}


@router.post("/teams", status_code=201)
async def create_team(request: Request, body: TeamIn):
    pool = request.app.state.pool
    if body.name.startswith(("eval-", "visitor-")):
        raise HTTPException(422, "Names starting with 'eval-' or 'visitor-' are given out by the platform itself.")
    _affordable(request, body.budget_inr)
    await not_too_often(request, "new teams", VISITORS_TEAMS_PER_HOUR)
    try:
        created = await create_team_with_key(pool, **body.model_dump(), owner=request.state.caller.name)
    except asyncpg.UniqueViolationError:
        raise HTTPException(409, "A team with this name already exists.") from None
    view = await _team_view(request, await _team(request, UUID(created["team_id"])))
    # The only moment the full key is ever visible. We store just its hash.
    return {"api_key": created["api_key"], "team": view}


@router.get("/teams/{team_id}")
async def get_team(request: Request, team_id: UUID):
    return await _team_view(request, await _team(request, team_id))


@router.delete("/teams/{team_id}")
async def delete_team(request: Request, team_id: UUID):
    """With its keys, routes and saved answers. Its traces stay: history doesn't change."""
    await _team_to_change(request, team_id)
    await request.app.state.pool.execute("DELETE FROM teams WHERE id = $1", team_id)
    await announce_change(request.app.state.redis)
    return {"deleted": str(team_id)}


@router.patch("/teams/{team_id}")
async def update_team(request: Request, team_id: UUID, body: TeamPatch):
    """Change only the fields that were sent. Sending null for a budget removes
    the limit; leaving the field out keeps it as it was."""
    pool = request.app.state.pool
    t = await _team_to_change(request, team_id)
    sent = body.model_dump(exclude_unset=True)
    if "budget_inr" in sent:
        _affordable(request, sent["budget_inr"])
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
    await _team_to_change(request, team_id)
    gone = await pool.execute("DELETE FROM cache_entries WHERE team_id = $1", team_id)
    return {"removed": int(gone.split()[-1])}


# ---------- keys ----------


@router.post("/teams/{team_id}/keys", status_code=201)
async def create_key(request: Request, team_id: UUID, body: KeyIn):
    pool = request.app.state.pool
    await _team_to_change(request, team_id)
    key = new_api_key()
    key_id = await pool.fetchval(
        """INSERT INTO api_keys (team_id, key_hash, key_prefix, name, rpm)
           VALUES ($1, $2, $3, $4, $5) RETURNING id""",
        team_id,
        hash_key(key),
        key_prefix(key),
        body.name,
        body.rpm,
    )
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
    await request.app.state.pool.execute(
        "UPDATE api_keys SET revoked_at = COALESCE(revoked_at, now()) WHERE id = $1", key_id
    )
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
    await _team_to_change(request, team_id)
    row = await pool.fetchrow(
        """INSERT INTO routes (team_id, name, policy, providers) VALUES ($1, $2, $3, $4)
           ON CONFLICT (team_id, name) DO UPDATE SET policy = $3, providers = $4
           RETURNING name, policy, providers""",
        team_id,
        name,
        body.policy,
        body.providers or None,
    )
    await announce_change(request.app.state.redis)
    return dict(row)


@router.delete("/teams/{team_id}/routes/{name}")
async def delete_route(request: Request, team_id: UUID, name: str):
    await _team_to_change(request, team_id)
    done = await request.app.state.pool.fetchval(
        "DELETE FROM routes WHERE team_id = $1 AND name = $2 RETURNING name", team_id, name
    )
    if done is None:
        raise HTTPException(404, "No such route.")
    await announce_change(request.app.state.redis)
    return {"deleted": name}
