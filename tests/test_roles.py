"""The test login: judges and visitors may try everything, but can't break the demo for the others."""

import dataclasses
import uuid

import pytest

from tomato.control.app import app as control_app

ADMIN = {"Authorization": "Bearer test-admin-token"}
TESTER = {"Authorization": "Bearer test-tester-token"}


@pytest.fixture
async def door(control):
    control_app.state.settings = dataclasses.replace(control_app.state.settings, tester_token="test-tester-token")

    async def call(method, path, who=TESTER, **body):
        return await control.request(method, f"/api/admin{path}", headers=who, json=body or None)
    return call


async def test_a_tester_can_try_everything_with_things_of_their_own(door):
    name = f"tester-{uuid.uuid4().hex[:8]}"
    assert (await door("GET", "/me")).json() == {"role": "tester"}
    team = (await door("POST", "/teams", name=name)).json()["team"]
    assert team["locked"] is False
    assert (await door("PATCH", f"/teams/{team['id']}", budget_inr=5)).status_code == 200
    assert (await door("POST", f"/teams/{team['id']}/keys", name="second")).status_code == 201
    assert (await door("DELETE", f"/keys/{team['keys'][0]['id']}")).status_code == 200
    assert (await door("PUT", f"/teams/{team['id']}/routes/chat", policy="fastest")).status_code == 200
    assert (await door("DELETE", f"/teams/{team['id']}/routes/chat")).status_code == 200
    assert (await door("DELETE", f"/teams/{team['id']}/cache")).status_code == 200
    assert (await door("POST", "/prompts", name=name, template="One")).status_code == 201
    assert (await door("POST", f"/prompts/{name}/versions", template="Two")).status_code == 201
    assert (await door("POST", f"/prompts/{name}/live", version=2)).status_code == 200
    assert (await door("PUT", f"/datasets/{name}", examples=[{"input": "x", "expected": "y"}])).status_code == 200
    assert (await door("POST", "/evals", prompt=name, dataset=name, versions=[1, 2], models=["mock-a/mock-a-model"])).status_code == 201
    # but the big broom is for admins
    for path in (f"/teams/{team['id']}", f"/prompts/{name}", f"/datasets/{name}"):
        assert (await door("DELETE", path)).status_code == 403
        assert (await door("DELETE", path, ADMIN)).status_code == 200
        assert (await door("GET", path, ADMIN)).status_code == 404


async def test_a_tester_can_not_touch_what_the_platform_needs(door):
    pool = control_app.state.pool
    team_id = await pool.fetchval("INSERT INTO teams (name) VALUES ('Refund agent') ON CONFLICT (name) DO UPDATE SET name = excluded.name RETURNING id")
    key_id = await pool.fetchval("INSERT INTO api_keys (team_id, key_hash, key_prefix) VALUES ($1, $2, 'x') RETURNING id", team_id, uuid.uuid4().hex)
    assert (await door("GET", f"/teams/{team_id}")).json()["locked"] is True             # looking is fine
    for method, path, body in (("PATCH", f"/teams/{team_id}", {"budget_inr": 0}), ("POST", f"/teams/{team_id}/keys", {"name": "x"}),
                               ("DELETE", f"/keys/{key_id}", {}), ("PATCH", f"/keys/{key_id}", {"rpm": 0}), ("DELETE", f"/teams/{team_id}/cache", {}),
                               ("PUT", f"/teams/{team_id}/routes/x", {"policy": "fastest"}), ("DELETE", f"/teams/{team_id}/routes/x", {}),
                               ("POST", "/prompts/refund-agent/versions", {"template": "Be rude."}), ("DELETE", "/prompts/refund-agent", {}),
                               ("PUT", "/datasets/refund-decisions", {"examples": [{"input": "x", "expected": "y"}]})):
        r = await door(method, path, **body)
        assert r.status_code == 403, (method, path, r.text)
    assert (await door("PATCH", f"/keys/{key_id}", ADMIN, rpm=100)).status_code == 200
    assert (await door("DELETE", f"/keys/{key_id}", ADMIN)).status_code == 200


async def test_the_guest_button_hands_out_the_test_key(control, door):
    control_app.state.settings = dataclasses.replace(control_app.state.settings, guest_login=True)
    assert (await control.get("/api/guest")).json() == {"key": "test-tester-token"}
