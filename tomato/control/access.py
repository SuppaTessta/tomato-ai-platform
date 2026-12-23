"""Who may use the control plane? Two keys: one to change things, one to look.

  ADMIN_TOKEN    everything
  VIEWER_TOKEN   only reading (every request that isn't a GET is refused)

A note on "failing": rate limits fail OPEN (if in doubt, let the request
through) because availability matters most there. Security checks must fail
CLOSED (if in doubt, refuse). So if nobody has set a proper token, this API
refuses everyone instead of being open to the world.
"""

from __future__ import annotations

import secrets
from typing import Literal

from fastapi import HTTPException, Request

Role = Literal["admin", "viewer"]


def _same(given: str, expected: str) -> bool:
    # compare_digest always takes the same time. A normal == stops at the first
    # wrong letter, and that tiny time difference can be used to guess a secret
    # one letter at a time.
    return secrets.compare_digest(given.encode(), expected.encode())


def check_access(request: Request) -> Role:
    """Used in front of the whole admin API. Changing something needs the admin key, and that
    is decided here, once, by the kind of request. A new endpoint can't forget to check."""
    role = role_of(request)
    if role != "admin" and request.method not in ("GET", "HEAD"):
        raise HTTPException(403, "This login may look, but not change anything.")
    return role


def role_of(request: Request) -> Role:
    """Whose key is this? 401 if we don't know it."""
    settings = request.app.state.settings
    keys: dict[Role, str] = {}
    if settings.admin_token and settings.admin_token != "change-me":
        keys["admin"] = settings.admin_token
    if settings.viewer_token:
        keys["viewer"] = settings.viewer_token
    if not keys:
        raise HTTPException(503, "Admin API is disabled: set a real ADMIN_TOKEN.")
    given = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
    role = next((r for r, key in keys.items() if _same(given, key)), None)
    if role is None:
        raise HTTPException(401, "Invalid admin token.")
    return role
