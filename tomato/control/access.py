"""Who may use the control plane, and what may they change?

  ADMIN_TOKEN      an admin may do everything
  VIEWER_TOKEN     a viewer may look at everything, and change nothing
  a team's key     people of a product team see their own team, and change nothing
  a visitor's key  a visitor may look around, create things, and change what they have created

VISITORS. "Try it without a key" on the start page gives every visitor a small team of their own, with
its own key and its own budget. This key opens both doors: the gateway and the control room. The same
goes for the teams that the test hook makes.

Whatever a visitor creates gets an OWNER: the name of that first team. Visitors may change what belongs
to them and nothing else. So nobody can spoil the demo for the next one.

A note on "failing": rate limits fail OPEN (if in doubt, let the request through) because
availability matters most there. Security checks must fail CLOSED (if in doubt, refuse). So as long
as nobody has set a real ADMIN_TOKEN, nobody is an admin. And a short one opens nothing: people like short
passwords, and the first guess of everybody is "admin".
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from fastapi import HTTPException, Request

from tomato.security import hash_key

ADMINS, PLATFORM = "admin", "platform"  # owners that are not visitors. The second one: our own programs
SHORTEST = 16  # characters of an admin's or viewer's key. deploy/onebox.sh has the same number


@dataclass(frozen=True)
class Caller:
    role: Literal["admin", "viewer", "team", "visitor"]
    name: str = ""  # who will own what they create
    team_id: UUID | None = None  # the team whose key it is


def _opens(given: str, expected: str) -> bool:
    # compare_digest always takes the same time. A normal == stops at the first
    # wrong letter, and that tiny time difference can be used to guess a secret
    # one letter at a time.
    return len(expected) >= SHORTEST and secrets.compare_digest(given.encode(), expected.encode())


async def caller_of(request: Request) -> Caller:
    """Whose key is this? 401 if we don't know it."""
    settings = request.app.state.settings
    given = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
    if _opens(given, settings.admin_token):
        return Caller("admin", ADMINS)
    if _opens(given, settings.viewer_token):
        return Caller("viewer")
    if given and given in (settings.admin_token, settings.viewer_token):  # it opens nothing, so we may say why
        raise HTTPException(
            401, f"This key is shorter than {SHORTEST} characters, so it is switched off. Set a longer one."
        )
    team = await request.app.state.pool.fetchrow(
        """SELECT t.id, t.owner FROM api_keys k JOIN teams t ON t.id = k.team_id
           WHERE k.key_hash = $1 AND k.revoked_at IS NULL""",
        hash_key(given),
    )
    if team is None:
        raise HTTPException(401, "This key is not known.")
    return Caller("team" if team["owner"] in (ADMINS, PLATFORM) else "visitor", team["owner"], team["id"])


async def check_access(request: Request) -> Caller:
    """Stands in front of the whole admin API. Whether somebody may change anything at all is decided
    here, once. Whether they may change THIS thing: see must_own()."""
    caller = request.state.caller = await caller_of(request)
    if caller.role in ("viewer", "team") and request.method not in ("GET", "HEAD"):
        raise HTTPException(403, "This key may look, but not change anything.")
    if request.method not in ("GET", "HEAD"):
        await not_too_often(request, "changes", 300)
    return caller


def may_change(request: Request, owner: str) -> bool:
    caller: Caller = request.state.caller
    return caller.role == "admin" or (caller.role == "visitor" and caller.name == owner)


def must_own(request: Request, owner: str, what: str) -> None:
    if not may_change(request, owner):
        raise HTTPException(
            403, f"'{what}' does not belong to you, so you can't change it. Create one of your own to try this."
        )


def may_read(caller: Caller, owner: str | None) -> bool:
    """Everybody may see THAT something was asked, how long it took and what it cost. What was said is for
    the team itself and for people who may see everything. Visitors can also read what our demo programs
    said (the pages of these programs tell them so). `owner`: of the team whose customer it was."""
    return caller.role != "visitor" or owner in (PLATFORM, caller.name)


def visible_team(request: Request, wanted: UUID | None) -> UUID | None:
    """People of a team see their own team, whatever they ask for."""
    caller: Caller = request.state.caller
    return caller.team_id if caller.role == "team" else wanted


def address_of(request: Request) -> str:
    """Where does the request come from? Our front door (Caddy, or Railway's) writes it into X-Real-IP
    and overwrites whatever a clever visitor has put there."""
    return request.headers.get("x-real-ip") or (request.client.host if request.client else "unknown")


async def not_too_often(request: Request, what: str, per_hour: int) -> None:
    """Visitors may try everything, but not a thousand times, because it costs real money. We count by
    address: a new visitor's key is free, a new address is not."""
    if request.state.caller.role != "visitor":
        return
    decision = await request.app.state.visits.hit(f"{what}:{address_of(request)}", per_hour)
    if not decision.allowed:
        raise HTTPException(
            429,
            f"Visitors may do this {per_hour} times per hour. Please come back a little later.",
            {"Retry-After": str(decision.retry_after_s)},
        )
