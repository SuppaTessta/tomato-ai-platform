"""Everything in one program (tomato/onebox.py), started like on the live server."""

import asyncio
import os
import signal
import socket
import subprocess
import sys
import time

import asyncpg
import httpx
import pytest

from tomato import onebox
from tomato.config import own_address
from tomato.tools import selftest

VIEWER = {"Authorization": "Bearer test-viewer-token"}
ADMIN = {"Authorization": "Bearer test-admin-token"}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def box():
    port = free_port()
    home = f"http://127.0.0.1:{port}"
    program = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "tomato.onebox:app", "--port", str(port)],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env={**os.environ, "GATEWAY_URL": home, "CONTROL_URL": home, "PUBLIC_URL": ""},
    )
    for _ in range(100):
        assert program.poll() is None, program.communicate()[0]
        try:
            httpx.get(home + "/healthz")
            break
        except httpx.TransportError:
            time.sleep(0.1)
    yield home
    program.send_signal(signal.SIGTERM)
    log, _ = program.communicate(timeout=20)  # it must stop by itself, and without an error
    assert program.returncode in (0, -signal.SIGTERM) and "Traceback" not in log, log


def test_every_part_answers_at_its_old_address(box):
    page = httpx.get(box + "/")
    assert page.status_code == 200 and "text/html" in page.headers["content-type"]
    assert "content-security-policy" in page.headers  # the control room's own rules still count
    assert httpx.get(box + "/v1/models").json()["object"] == "list"  # the gateway
    assert httpx.get(box + "/agent/customers").status_code == 401  # the agent, for a stranger
    assert httpx.get(box + "/agent/customers", headers=VIEWER).json()["customers"]
    assert httpx.get(box + "/v1/nothing-here").status_code == 404


def test_both_clerks_work_in_the_background(box):
    key = httpx.post(box + "/api/eval/team", json={}).json()["api_key"]
    r = httpx.post(
        box + "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert r.status_code == 200
    address = f"{box}/api/admin/traces/{r.headers['x-tomato-trace-id']}"
    for _ in range(50):
        if (trace := httpx.get(address, headers=VIEWER)).status_code == 200:
            break
        time.sleep(0.1)
    assert trace.json()["status"] == 200  # the filing clerk

    def admin(method, path, **body):
        r = httpx.request(method, box + path, headers=ADMIN, json=body)
        assert r.status_code < 300, r.text
        return r.json() if r.content else None

    admin("POST", "/api/admin/prompts", name="onebox-test", template="Be nice.")
    try:
        admin(
            "PUT",
            "/api/admin/datasets/onebox-test",
            examples=[{"input": "hi", "check": "contains", "expected": "mock"}],
        )
        run = admin(
            "POST",
            "/api/admin/evals",
            prompt="onebox-test",
            dataset="onebox-test",
            versions=[1],
            models=["mock-a/mock-a-model"],
        )
        for _ in range(100):
            if (run := httpx.get(f"{box}/api/admin/evals/{run['id']}", headers=VIEWER).json())["status"] == "done":
                break
            time.sleep(0.1)
        assert run["status"] == "done" and run["done"] == 1  # the eval runner, asking through the front door
    finally:
        admin("DELETE", "/api/admin/prompts/onebox-test")
        httpx.request("DELETE", box + "/api/admin/datasets/onebox-test", headers=ADMIN)


def test_the_shadow_clerk_works_in_the_background_too(box):
    team = httpx.post(box + "/api/admin/teams", headers=ADMIN, json={"name": f"onebox {time.time()}"}).json()
    test = httpx.post(
        box + "/api/admin/shadows",
        headers=ADMIN,
        json={"team_id": team["team"]["id"], "model": "mock-b/mock-b-model", "pairs": 1},
    ).json()

    async def revoke_its_key():
        db = await asyncpg.connect(os.environ["DATABASE_URL"])
        await db.execute(
            "UPDATE api_keys SET revoked_at = now() WHERE team_id = (SELECT id FROM teams WHERE name = 'Shadow tests')"
        )
        await db.close()

    asyncio.run(revoke_its_key())  # the clerk notices it, and makes a new one
    for _ in range(20):
        httpx.post(
            box + "/v1/chat/completions",
            headers={"Authorization": f"Bearer {team['api_key']}"},
            json={"messages": [{"role": "user", "content": "hi"}]},
        )
        time.sleep(0.5)
        if (test := httpx.get(f"{box}/api/admin/shadows/{test['id']}", headers=VIEWER).json())["status"] == "done":
            break
    assert test["pairs"] == 1 and test["results"][0]["candidate_answer"] == "[mock-b] You said: hi"


def test_a_giant_request_is_stopped_at_the_door(box):
    piece = b"x" * 1024 * 1024
    assert httpx.post(box + "/v1/chat/completions", content=piece * 12).status_code == 413
    # The same without telling the size beforehand.
    r = httpx.post(
        box + "/api/eval/team", content=(piece for _ in range(12)), headers={"Content-Type": "application/json"}
    )
    assert r.status_code == 413


async def test_it_keeps_itself_awake_and_survives_a_closed_door():
    calls = []

    def front_door(request):
        calls.append(str(request.url))
        if len(calls) == 2:
            raise httpx.ConnectError("the door is stuck")
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(front_door)) as http:
        task = asyncio.create_task(onebox.stay_awake("https://tomato.example", http, every_s=0.01))
        async with asyncio.timeout(5):
            while len(calls) < 4:
                await asyncio.sleep(0.01)
        task.cancel()
    assert set(calls) == {"https://tomato.example/healthz"}


@pytest.mark.parametrize(
    "env, address",
    [
        ({"PUBLIC_URL": "https://my.site/"}, "https://my.site"),
        ({"RAILWAY_PUBLIC_DOMAIN": "tomato.up.railway.app"}, "https://tomato.up.railway.app"),
        ({"RENDER_EXTERNAL_URL": "https://tomato.onrender.com"}, "https://tomato.onrender.com"),
        ({}, None),
    ],
)
def test_it_finds_out_its_own_address(monkeypatch, env, address):
    for name in ("PUBLIC_URL", "RAILWAY_PUBLIC_DOMAIN", "RENDER_EXTERNAL_URL"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert own_address() == address


async def test_a_clerk_who_stumbles_gets_up_again():
    tries, stop = [], asyncio.Event()

    async def clerk(stop):
        tries.append(1)
        if len(tries) < 3:
            raise RuntimeError("the database is not there yet")
        await stop.wait()

    task = asyncio.create_task(onebox.keep_working("clerk", clerk, stop, pause_s=0.01))
    async with asyncio.timeout(5):
        while len(tries) < 3:
            await asyncio.sleep(0.01)
    stop.set()
    await asyncio.wait_for(task, 1)


async def test_the_self_test_waits_for_the_front_door(box):
    assert await selftest.answers(box, tries=1)
    started = time.perf_counter()
    assert not await selftest.answers(f"http://127.0.0.1:{free_port()}", tries=3, pause_s=0.01)
    assert time.perf_counter() - started < 2
