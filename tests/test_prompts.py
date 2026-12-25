"""The prompt registry: which instructions does an app get, and who decides?"""

import asyncio
import dataclasses
import json
import uuid

import pytest

from tomato.gateway.app import app as gateway_app
from tomato.gateway.background import all_done
from tomato.prompts import (
    Prompt,
    PromptError,
    in_test_group,
    read_request,
    variables_in,
)

ADMIN = {"Authorization": "Bearer test-admin-token"}
VIEWER = {"Authorization": "Bearer test-viewer-token"}


class Registry:
    def __init__(self, control, gateway, key):
        self.control, self.gateway, self.key = control, gateway, {"Authorization": f"Bearer {key}"}
        self.name = f"test-{uuid.uuid4().hex[:10]}"

    async def admin(self, method, path, expect=(200, 201), **body):
        r = await self.control.request(method, f"/api/admin/prompts{path}", headers=ADMIN, json=body or None)
        assert r.status_code in (expect if isinstance(expect, tuple) else (expect,)), r.text
        return r.json()

    async def create(self, *templates):
        await self.admin("POST", "", name=self.name, template=templates[0])
        for t in templates[1:]:
            await self.admin("POST", f"/{self.name}/versions", template=t)

    async def ask(self, text="Hi", session=None, expect=200, version=None, stream=False, **variables):
        wish = {"id": self.name, "variables": variables, **({"version": version} if version else {})}
        r = await self.gateway.post(
            "/v1/chat/completions",
            headers={**self.key, **({"X-Tomato-Session": session} if session else {})},
            json={"model": "auto", "prompt": wish, "stream": stream, "messages": [{"role": "user", "content": text}]},
        )
        assert r.status_code == expect, r.text
        return r


@pytest.fixture
async def registry(control, gateway, api_key):
    return Registry(control, gateway, api_key)


async def seen_by_provider(r):
    """The messages as the provider got them (they are kept in the trace)."""
    await all_done(gateway_app.state.background)
    trace = json.loads((await gateway_app.state.redis.xrevrange("traces", count=1))[0][1]["trace"])
    assert trace["id"] == r.headers["x-tomato-trace-id"]
    return trace


async def test_the_live_version_is_put_in_front(registry):
    await registry.create("You help customers in {{ city }}. Limit: {{limit}} rupees.")
    r = await registry.ask(city="Pune", limit=500, unused="is fine")
    trace = await seen_by_provider(r)
    assert trace["request"]["messages"] == [
        {"role": "system", "content": "You help customers in Pune. Limit: 500 rupees."},
        {"role": "user", "content": "Hi"},
    ]
    assert r.headers["x-tomato-prompt"] == f"{registry.name}@1"
    assert (trace["prompt"], trace["prompt_version"]) == (registry.name, 1)


async def test_promote_and_go_back_without_a_deploy(registry):
    await registry.create("[mock-a:reply]old[/reply]", "[mock-a:reply]new[/reply]")

    async def answer(**more):
        return (await registry.ask(**more)).json()["choices"][0]["message"]["content"]

    assert await answer() == "old"  # saving a version doesn't make it live
    assert await answer(version=2) == "new"  # but an app can try it
    await registry.admin("POST", f"/{registry.name}/live", version=2)
    assert await answer() == "new"
    p = await registry.admin("POST", f"/{registry.name}/live", version=1)
    assert await answer() == "old" and [h["version"] for h in p["history"]] == [1, 2, 1]
    assert (await registry.ask(stream=True)).headers["x-tomato-prompt"].endswith("@1")


async def test_after_a_promotion_the_cache_forgets_the_old_answers(registry):
    gateway_app.state.settings = dataclasses.replace(gateway_app.state.settings, cache_enabled=True)
    await registry.create("[mock-a:reply]old[/reply]", "[mock-a:reply]new[/reply]")
    await seen_by_provider(await registry.ask())  # wait until it is saved
    assert (await registry.ask()).headers["x-tomato-cache"] == "hit"
    await registry.admin("POST", f"/{registry.name}/live", version=2)
    r = await registry.ask()
    assert r.headers["x-tomato-cache"] == "miss" and r.json()["choices"][0]["message"]["content"] == "new"


async def test_a_version_with_a_new_variable_needs_a_second_thought(registry):
    await registry.create("Hello", "Hello {{name}}")
    no = await registry.admin("POST", f"/{registry.name}/live", expect=409, version=2)
    assert "name" in no["detail"] and "force" not in no["detail"]
    await registry.admin("POST", f"/{registry.name}/test", expect=409, version=2, percent=10)
    await registry.admin("POST", f"/{registry.name}/live", version=2, force=True)
    r = await registry.ask(expect=400)
    assert r.json()["error"]["code"] == "prompt_variable_missing" and "name" in r.json()["error"]["message"]


@pytest.mark.parametrize(
    "wish, code",
    [
        ("refund", "invalid_prompt"),
        ({}, "invalid_prompt"),
        ({"id": "no-such-prompt"}, "unknown_prompt"),
        ({"id": "x", "variables": []}, "unknown_prompt"),
        ({"id": "x", "variables": ["a"]}, "invalid_prompt"),
        ({"id": "x", "variables": {"a": {"b": 1}}}, "invalid_prompt"),
        ({"id": "x", "version": "latest"}, "invalid_prompt"),
    ],
)
async def test_unclear_wishes_are_refused(gateway, api_key, wish, code):
    r = await gateway.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}"},
        json={"prompt": wish, "messages": [{"role": "user", "content": "Hi"}]},
    )
    assert r.status_code == 400 and r.json()["error"]["code"] == code


async def test_a_version_that_does_not_exist(registry):
    await registry.create("Hello")
    assert (await registry.ask(version=7, expect=400)).json()["error"]["code"] == "unknown_prompt"
    await registry.admin("POST", f"/{registry.name}/live", expect=404, version=7)


def test_values_are_texts_and_nothing_more():
    p = Prompt("p", 1, "Name: {{name}}, city: {{ city }}")
    assert p.fill({"name": "{{city}}", "city": "Pune"}) == "Name: {{city}}, city: Pune"  # not filled in twice
    assert p.fill({"name": r"\g<0> {% for %} ${x}", "city": 5}) == r"Name: \g<0> {% for %} ${x}, city: 5"
    assert variables_in("{{b}} {{a}} {{ b }} {{1x}} {{}} {c}") == ["b", "a"]
    with pytest.raises(PromptError):
        p.fill({"name": "x"})


async def test_personal_details_in_variables_are_hidden_too(registry):
    await registry.create("The customer's phone is {{phone}}.")
    trace = await seen_by_provider(await registry.ask(phone="98765 43210"))
    assert "98765" not in str(trace) and "[PHONE_1]" in trace["request"]["messages"][0]["content"]


async def test_two_people_saving_at_once_get_two_versions(registry):
    await registry.create("Hello")
    saved = await asyncio.gather(
        *(registry.admin("POST", f"/{registry.name}/versions", template=f"T{i}") for i in range(5))
    )
    assert sorted(s["version"] for s in saved) == [2, 3, 4, 5, 6]


# ---------- A/B test ----------


def test_a_conversation_always_gets_the_same_version():
    ids = [f"conversation-{i}" for i in range(4000)]
    share = sum(in_test_group("p", i, 20) for i in ids) / len(ids)
    assert 0.17 < share < 0.23
    assert all(in_test_group("p", i, 20) == in_test_group("p", i, 20) for i in ids[:50])
    assert all(
        in_test_group("p", i, 50) for i in ids if in_test_group("p", i, 20)
    )  # raising the share moves nobody back
    assert not any(in_test_group("p", i, 0) for i in ids) and all(in_test_group("p", i, 100) for i in ids)
    assert [in_test_group("p", i, 50) for i in ids] != [in_test_group("q", i, 50) for i in ids]


async def test_the_whole_life_of_an_ab_test(registry, control):
    await registry.create("one", "two")
    await registry.admin("POST", f"/{registry.name}/test", version=2, percent=50)
    got = {}
    for i in range(24):
        first, again = (await registry.ask(session=f"s{i}")).headers, (await registry.ask(session=f"s{i}")).headers
        assert first["x-tomato-prompt"] == again["x-tomato-prompt"]
        got.setdefault(first["x-tomato-prompt"][-1], []).append(first["x-tomato-trace-id"])
    assert set(got) == {"1", "2"}
    assert (await registry.ask(version=1)).headers["x-tomato-prompt"].endswith("@1")  # a fixed wish wins
    p = await registry.admin("POST", f"/{registry.name}/live", version=2)  # the winner goes live
    assert p["live_version"] == 2 and p["test_version"] is None and p["test_percent"] == 0
    assert (await registry.ask(session="s1")).headers["x-tomato-prompt"].endswith("@2")
    await registry.admin("POST", f"/{registry.name}/test", expect=422, version=2, percent=10)


async def test_feedback_is_counted_per_version_and_only_from_the_own_team(registry, control, gateway):
    from tomato.control.app import app as control_app
    from tomato.workers.traces import TraceFiler

    await registry.create("one")
    ids = [(await registry.ask()).headers["x-tomato-trace-id"] for _ in range(3)]
    stranger = {"Authorization": f"Bearer {(await control.post('/api/eval/team', json={})).json()['api_key']}"}
    for headers, trace_id, good in (
        (registry.key, ids[0], False),
        (registry.key, ids[0], True),
        (registry.key, ids[1], False),
        (stranger, ids[2], False),
    ):
        assert (
            await gateway.post("/v1/feedback", headers=headers, json={"trace_id": trace_id, "good": good})
        ).status_code == 202
    for bad in ({}, {"trace_id": "x", "good": True}, {"trace_id": ids[0], "good": "yes"}, []):
        assert (await gateway.post("/v1/feedback", headers=registry.key, json=bad)).status_code == 400
    assert (await gateway.post("/v1/feedback", json={"trace_id": ids[0], "good": True})).status_code == 401

    filer = TraceFiler(gateway_app.state.redis, control_app.state.pool, "test")
    await filer.prepare()
    for _ in range(50):
        await filer.run_once(10)
        row = (await registry.admin("GET", f"/{registry.name}/results"))["versions"]
        if row and row[0]["requests"] == 3:
            break
    assert (row[0]["requests"], row[0]["thumbs_up"], row[0]["thumbs_down"], row[0]["errors"]) == (3, 1, 1, 0)
    assert row[0]["cost_inr"] > 0 and row[0]["p95_ms"] > 0


async def test_who_may_do_what(registry, control):
    await registry.create("Hello {{name}}")
    r = await control.get(f"/api/admin/prompts/{registry.name}", headers=VIEWER)
    assert r.json()["versions"][0]["variables"] == ["name"]
    assert (
        await control.post(f"/api/admin/prompts/{registry.name}/live", headers=VIEWER, json={"version": 1})
    ).status_code == 403
    await registry.admin("POST", "", expect=409, name=registry.name, template="x")
    await registry.admin("POST", "", expect=422, name="Not A Name", template="x")
    assert registry.name in [p["name"] for p in (await registry.admin("GET", ""))["prompts"]]


def test_reading_the_prompt_field():
    assert read_request({"id": "a", "version": "3"}) == ("a", 3, {})
    assert read_request({"id": "a", "variables": None}) == ("a", None, {})
