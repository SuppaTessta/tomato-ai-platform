"""Admin API: create teams, change limits, revoke keys, and see the gateway obey at once."""

import dataclasses
import uuid

import pytest

from tomato.control.app import app as control_app

from .test_limits import ask

ADMIN = {"Authorization": "Bearer test-admin-token"}


@pytest.fixture
async def team(gateway, control):
    """A fresh team made through the admin API. Returns {"api_key", "team"}."""
    r = await control.post("/api/admin/teams", headers=ADMIN,
                           json={"name": f"team-{uuid.uuid4().hex[:8]}"})
    assert r.status_code == 201
    return r.json()


async def test_admin_needs_the_right_token(control):
    assert (await control.get("/api/admin/teams")).status_code == 401
    wrong = {"Authorization": "Bearer nope"}
    assert (await control.get("/api/admin/teams", headers=wrong)).status_code == 401
    assert (await control.get("/api/admin/teams", headers=ADMIN)).status_code == 200


@pytest.mark.parametrize("token", ["", "change-me"])
@pytest.mark.parametrize("viewer, expected", [("", 503), ("test-viewer-token", 401)])
async def test_admin_is_closed_until_a_real_token_is_set(control, token, viewer, expected):
    saved = control_app.state.settings
    control_app.state.settings = dataclasses.replace(saved, admin_token=token, viewer_token=viewer)
    try:
        r = await control.get("/api/admin/teams", headers={"Authorization": f"Bearer {token}"})
    finally:
        control_app.state.settings = saved
    assert r.status_code == expected


async def test_new_team_key_works_and_is_never_shown_again(gateway, control, team):
    assert (await ask(gateway, team["api_key"])).status_code == 200
    r = await control.get(f"/api/admin/teams/{team['team']['id']}", headers=ADMIN)
    assert team["api_key"] not in r.text and "hash" not in r.text
    assert r.json()["usage"]["requests"] == 1              # spend is visible to admins


async def test_duplicate_name_and_typos_are_rejected(control, team):
    same = await control.post("/api/admin/teams", headers=ADMIN,
                              json={"name": team["team"]["name"]})
    assert same.status_code == 409
    typo = await control.post("/api/admin/teams", headers=ADMIN,
                              json={"name": "x", "budgt_inr": 5})
    assert typo.status_code == 422


async def test_budget_changes_apply_immediately(gateway, control, team):
    url, key = f"/api/admin/teams/{team['team']['id']}", team["api_key"]
    await control.patch(url, headers=ADMIN, json={"budget_inr": 0, "routing_policy": "best_quality"})
    assert (await ask(gateway, key)).status_code == 429
    r = await control.patch(url, headers=ADMIN, json={"budget_inr": None})   # null = no limit
    assert r.json()["budget_inr"] is None
    assert r.json()["routing_policy"] == "best_quality"    # field we didn't send is untouched
    reply = await ask(gateway, key)
    assert reply.status_code == 200 and reply.headers["x-tomato-provider"] == "mock-b"


async def test_second_key_has_its_own_limit_and_can_be_revoked(gateway, control, team):
    r = await control.post(f"/api/admin/teams/{team['team']['id']}/keys", headers=ADMIN,
                           json={"name": "batch-job", "rpm": 1})
    second = r.json()
    assert (await ask(gateway, second["api_key"])).status_code == 200
    assert (await ask(gateway, second["api_key"])).status_code == 429
    assert (await ask(gateway, team["api_key"])).status_code == 200      # first key unaffected

    await control.delete(f"/api/admin/keys/{second['id']}", headers=ADMIN)
    assert (await ask(gateway, second["api_key"])).status_code == 401    # stops working at once
    assert (await ask(gateway, team["api_key"])).status_code == 200


async def test_routes_can_be_managed(gateway, control, team):
    url = f"/api/admin/teams/{team['team']['id']}/routes/support-chat"
    bad = await control.put(url, headers=ADMIN, json={"policy": "cheapest", "providers": ["nope"]})
    assert bad.status_code == 422
    await control.put(url, headers=ADMIN, json={"policy": "cheapest", "providers": ["mock-b"]})
    r = await ask(gateway, team["api_key"], **{"X-Tomato-Route": "support-chat"})
    assert r.headers["x-tomato-provider"] == "mock-b"
    await control.delete(url, headers=ADMIN)
    r = await ask(gateway, team["api_key"], **{"X-Tomato-Route": "support-chat"})
    assert r.status_code == 400
