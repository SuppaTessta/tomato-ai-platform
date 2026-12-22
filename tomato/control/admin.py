"""Admin API: manage teams, API keys, budgets and routes.

Every endpoint needs  Authorization: Bearer <ADMIN_TOKEN>.

A note on "failing": rate limits fail OPEN (if in doubt, let the request
through) because availability matters most there. Security checks must fail
CLOSED (if in doubt, refuse). So if nobody has set a proper ADMIN_TOKEN, this
API refuses everyone instead of being open to the world.
"""

from __future__ import annotations

import secrets
from typing import Any, Literal
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from tomato.security import hash_key, key_prefix, new_api_key
from tomato.teams import create_team_with_key

Policy = Literal["cheapest", "fastest", "best_quality"]


def require_admin(request: Request) -> None:
    expected = request.app.state.settings.admin_token
    if not expected or expected == "change-me":
        raise HTTPException(503, "Admin API is disabled: set a real ADMIN_TOKEN.")
    given = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
    # compare_digest always takes the same time. A normal == stops at the first
    # wrong letter, and that tiny time difference can be used to guess a secret
    # one letter at a time.
    if not secrets.compare_digest(given.encode(), expected.encode()):
        raise HTTPException(401, "Invalid admin token.")


router = APIRouter(prefix="/api/admin", dependencies=[Depends(require_admin)])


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


async def _team_or_404(pool: asyncpg.Pool, team_id: UUID) -> asyncpg.Record:
    row = await pool.fetchrow("SELECT * FROM teams WHERE id = $1", team_id)
    if row is None:
        raise HTTPException(404, "No such team.")
    return row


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
                "requests": u.requests}
    except Exception:  # noqa: BLE001
        used = None    # Redis is down: say "unknown", never "0"
    return {
        "id": str(team_id), "name": t["name"], "routing_policy": t["routing_policy"],
        "budget_inr": float(t["budget_inr"]) if t["budget_inr"] is not None else None,
        "token_budget": t["token_budget"], "blocked_topics": t["blocked_topics"],
        "usage": used,
        "keys": [{"id": str(k["id"]), "name": k["name"], "prefix": k["key_prefix"],
                  "rpm": k["rpm"], "revoked": k["revoked_at"] is not None,
                  "created_at": k["created_at"].isoformat()} for k in keys],
        "routes": [dict(r) for r in routes],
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
    view = await _team_view(request, await _team_or_404(pool, UUID(created["team_id"])))
    # The only moment the full key is ever visible. We store just its hash.
    return {"api_key": created["api_key"], "team": view}


@router.get("/teams/{team_id}")
async def get_team(request: Request, team_id: UUID):
    return await _team_view(request, await _team_or_404(request.app.state.pool, team_id))


@router.patch("/teams/{team_id}")
async def update_team(request: Request, team_id: UUID, body: TeamPatch):
    """Change only the fields that were sent. Sending null for a budget removes
    the limit; leaving the field out keeps it as it was."""
    pool = request.app.state.pool
    t = await _team_or_404(pool, team_id)
    sent = body.model_dump(exclude_unset=True)
    for field in ("routing_policy", "blocked_topics"):
        if field in sent and sent[field] is None:
            raise HTTPException(422, f"{field} can't be null.")
    new = {**{k: t[k] for k in ("routing_policy", "budget_inr", "token_budget",
                                "blocked_topics")}, **sent}
    row = await pool.fetchrow(
        """UPDATE teams SET routing_policy = $2, budget_inr = $3, token_budget = $4,
                  blocked_topics = $5 WHERE id = $1 RETURNING *""",
        team_id, new["routing_policy"], new["budget_inr"], new["token_budget"],
        new["blocked_topics"])
    return await _team_view(request, row)


# ---------- keys ----------

@router.post("/teams/{team_id}/keys", status_code=201)
async def create_key(request: Request, team_id: UUID, body: KeyIn):
    pool = request.app.state.pool
    await _team_or_404(pool, team_id)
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
    done = await request.app.state.pool.fetchval(
        "UPDATE api_keys SET rpm = $2 WHERE id = $1 RETURNING id", key_id, body.rpm)
    if done is None:
        raise HTTPException(404, "No such key.")
    return {"id": str(key_id), "rpm": body.rpm}


@router.delete("/keys/{key_id}")
async def revoke_key(request: Request, key_id: UUID):
    """Revoke, don't delete: the row stays, so old usage can still be traced to it."""
    done = await request.app.state.pool.fetchval(
        "UPDATE api_keys SET revoked_at = COALESCE(revoked_at, now()) WHERE id = $1 RETURNING id",
        key_id)
    if done is None:
        raise HTTPException(404, "No such key.")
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
    await _team_or_404(pool, team_id)
    row = await pool.fetchrow(
        """INSERT INTO routes (team_id, name, policy, providers) VALUES ($1, $2, $3, $4)
           ON CONFLICT (team_id, name) DO UPDATE SET policy = $3, providers = $4
           RETURNING name, policy, providers""",
        team_id, name, body.policy, body.providers or None)
    return dict(row)


@router.delete("/teams/{team_id}/routes/{name}")
async def delete_route(request: Request, team_id: UUID, name: str):
    done = await request.app.state.pool.fetchval(
        "DELETE FROM routes WHERE team_id = $1 AND name = $2 RETURNING name", team_id, name)
    if done is None:
        raise HTTPException(404, "No such route.")
    return {"deleted": name}
