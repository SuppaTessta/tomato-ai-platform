"""Who may use the control plane? Three keys, from "everything" to "only looking".

  ADMIN_TOKEN    everything
  TESTER_TOKEN   for visitors who want to try things: may create teams, prompts and comparisons,
                 but can't touch what the platform itself needs, and can't delete anything
  VIEWER_TOKEN   only reading (every request that isn't a GET is refused)

A note on "failing": rate limits fail OPEN (if in doubt, let the request
through) because availability matters most there. Security checks must fail
CLOSED (if in doubt, refuse). So if nobody has set a proper token, this API
refuses everyone instead of being open to the world.
"""

from __future__ import annotations

import re
import secrets
from typing import Literal

from fastapi import HTTPException, Request

Role = Literal["admin", "tester", "viewer"]

# What our own programs live on. A visitor could otherwise break the demo for everybody else.
OWN_TEAMS = {"Refund agent", "Platform analyst", "Evals", "Load test"}
OWN_PROMPTS = {"refund-agent", "platform-analyst"}
OWN_DATASETS = {"refund-decisions"}
# Everything else that can be deleted is for admins only.
TESTERS_MAY_DELETE = re.compile(r"/(?:keys|routes)/[^/]+$|/cache$")


def _same(given: str, expected: str) -> bool:
    # compare_digest always takes the same time. A normal == stops at the first
    # wrong letter, and that tiny time difference can be used to guess a secret
    # one letter at a time.
    return secrets.compare_digest(given.encode(), expected.encode())


def role_of(request: Request) -> Role:
    """Whose key is this? 401 if we don't know it."""
    settings = request.app.state.settings
    keys: dict[Role, str] = {}
    if settings.admin_token and settings.admin_token != "change-me":  # noqa: S105
        keys["admin"] = settings.admin_token
    if settings.tester_token:
        keys["tester"] = settings.tester_token
    if settings.viewer_token:
        keys["viewer"] = settings.viewer_token
    if not keys:
        raise HTTPException(503, "Admin API is disabled: set a real ADMIN_TOKEN.")
    given = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
    role = next((r for r, key in keys.items() if _same(given, key)), None)
    if role is None:
        raise HTTPException(401, "Invalid admin token.")
    return role


def check_access(request: Request) -> Role:
    """Used in front of the whole admin API. Changing something needs more than a viewer's key,
    and that is decided here, once, by the kind of request. A new endpoint can't forget to check."""
    role = role_of(request)
    if role == "viewer" and request.method not in ("GET", "HEAD"):
        raise HTTPException(403, "This login may look, but not change anything.")
    if role == "tester" and request.method == "DELETE" and not TESTERS_MAY_DELETE.search(request.url.path):
        raise HTTPException(403, "The test login can't delete this.")
    return role


def is_locked(request: Request, name: str, own: set[str]) -> bool:
    return name in own and role_of(request) != "admin"


def hands_off(request: Request, name: str, own: set[str]) -> None:
    """Refuses testers who want to change something that our own programs need."""
    if is_locked(request, name, own):
        raise HTTPException(403, f"'{name}' belongs to the platform itself, so the test login can't change it. "
                                 "Create one of your own to try this.")
