"""The web page: does it arrive, is it safe, and does a request really travel all the way to it?"""

import asyncio
import re
from pathlib import Path

import pytest

from tomato.control.app import app as control_app
from tomato.control.observability import SharedAnswers
from tomato.gateway.app import app as gateway_app
from tomato.workers.traces import TraceFiler

STATIC = Path("tomato/control/static")
VIEWER = {"Authorization": "Bearer test-viewer-token"}


async def test_the_page_and_its_files_arrive(control):
    page = await control.get("/")
    assert page.status_code == 200 and "text/html" in page.headers["content-type"]
    for file in re.findall(r'(?:src|href)="([^"]+)"', page.text):
        assert (await control.get(f"/{file}")).status_code == 200, file
    assert (await control.get("/js/main.js")).headers["content-type"].startswith("text/javascript")
    assert (await control.get("/no-such-page")).status_code == 404


async def test_the_browser_may_only_run_our_own_scripts(control):
    page = await control.get("/")
    rule = page.headers["content-security-policy"]
    assert "default-src 'self'" in rule and "unsafe" not in rule
    assert "<script>" not in page.text and "onclick=" not in page.text      # they would be blocked by our own rule
    assert (await control.get("/api/admin/me", headers=VIEWER)).headers["cache-control"] == "no-store"


def test_texts_can_never_become_html():
    """Traces show what strangers typed. These are the commands that would turn text into HTML or code."""
    dangerous = re.compile(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|\beval\(|new Function|DOMParser")
    for file in STATIC.glob("js/*.js"):
        assert not dangerous.search(file.read_text()), file


async def test_guests_get_the_viewer_key_and_only_if_we_want_guests(control, monkeypatch):
    assert (await control.get("/api/guest")).status_code == 404             # off unless switched on
    settings = control_app.state.settings
    monkeypatch.setattr(control_app.state, "settings", type(settings)(guest_login=True))
    assert (await control.get("/api/guest")).json() == {"key": "test-viewer-token"}
    monkeypatch.setattr(control_app.state, "settings", type(settings)(guest_login=True, viewer_token=""))
    assert (await control.get("/api/guest")).status_code == 404


async def test_a_request_travels_all_the_way_to_the_dashboard(gateway, control):
    made = await control.post("/api/admin/teams", headers={"Authorization": "Bearer test-admin-token"},
                              json={"name": f"Journey {asyncio.get_running_loop().time()}"})
    team, key = made.json()["team"], {"Authorization": f"Bearer {made.json()['api_key']}"}
    reply = await gateway.post("/v1/chat/completions", headers={**key, "X-Tomato-Session": "journey-1"}, json={
        "model": "auto", "messages": [{"role": "user", "content": "Call me on 98765 43210 [mock-a:fail=503]"}]})
    assert reply.status_code == 200
    filer = TraceFiler(gateway_app.state.redis, control_app.state.pool, "test")
    await filer.prepare()
    for _ in range(50):                             # the gateway sends the note in the background
        if await filer.run_once(10):
            break

    totals = (await control.get(f"/api/admin/metrics?hours=1&team={team['id']}", headers=VIEWER)).json()["totals"]
    assert (totals["requests"], totals["errors"], totals["saved_by_fallback"]) == (1, 0, 1)
    assert totals["cost_inr"] > 0 and totals["p95_ms"] > 0

    trace = (await control.get(f"/api/admin/traces/{reply.headers['x-tomato-trace-id']}", headers=VIEWER)).json()
    assert [(a["provider"], a["ok"]) for a in trace["attempts"]] == [("mock-a", False), ("mock-a", False), ("mock-b", True)]
    assert trace["session_id"] == "journey-1" and trace["guardrails"]["hidden"] == {"PHONE": 1}
    assert "98765" not in str(trace) and "[PHONE_1]" in str(trace)


@pytest.mark.parametrize("seconds, expected", [(60, 1), (0, 2)])
async def test_visitors_share_a_report(seconds, expected):
    done = []

    async def heavy():
        await asyncio.sleep(0.01)
        done.append(1)
        return len(done)

    reports = SharedAnswers(seconds)
    assert await asyncio.gather(*(reports.get("same page", heavy) for _ in range(10))) == [1] * 10
    await reports.get("same page", heavy)                                   # a moment later
    assert len(done) == expected


async def test_one_visitor_leaving_does_not_stop_the_report_for_the_others():
    async def heavy():
        await asyncio.sleep(0.05)
        return "ready"

    reports = SharedAnswers(5)
    first, second = (asyncio.create_task(reports.get("page", heavy)) for _ in range(2))
    await asyncio.sleep(0.01)
    first.cancel()
    assert await second == "ready"
