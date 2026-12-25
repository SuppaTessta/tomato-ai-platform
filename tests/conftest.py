"""Shared test setup.

Tests run against a real local Postgres (see README) and the mock providers,
so they need no internet and no API keys.
"""

import os

# These must be set BEFORE the app modules read their settings.
os.environ.setdefault("DATABASE_URL", "postgresql://tomato:tomato@localhost:5432/tomato")
# Redis database 15 is used only by tests, and wiped before each test. (TEST_REDIS_URL and DATABASE_URL
# let two people, or CI, run the tests at the same time.)
os.environ["REDIS_URL"] = os.getenv("TEST_REDIS_URL", "redis://localhost:6379/15")
# 1 dollar = 100 rupees keeps the sums in tests easy to follow.
os.environ["USD_INR"] = "100"
# Short timings so resilience tests run fast.
os.environ["BACKOFF_BASE_MS"] = "10"
os.environ["CB_FAILURE_THRESHOLD"] = "3"
os.environ["CB_COOLDOWN_MS"] = "300"
os.environ["MOCK_PROVIDER_ENABLED"] = "true"
os.environ["EVAL_HOOKS_ENABLED"] = "true"
os.environ["ADMIN_TOKEN"] = "test-admin-token"
os.environ["VIEWER_TOKEN"] = "test-viewer-token"
os.environ["GUEST_LOGIN"] = "true"
os.environ["REPORT_SECONDS"] = "0"            # tests want fresh numbers every time
# Many tests send the same message twice and want two real answers. test_cache.py switches it on.
os.environ["CACHE_ENABLED"] = "false"
for var in ("GEMINI_API_KEY", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY"):
    os.environ.pop(var, None)

import httpx  # noqa: E402
import pytest  # noqa: E402
import redis.asyncio as aioredis  # noqa: E402

from tomato.control.app import app as control_app  # noqa: E402
from tomato.gateway.app import app as gateway_app  # noqa: E402


@pytest.fixture
async def control():
    # lifespan_context runs the app's startup/shutdown code, like a real server would.
    async with control_app.router.lifespan_context(control_app):
        transport = httpx.ASGITransport(app=control_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://control") as client:
            yield client


@pytest.fixture
async def gateway():
    r = aioredis.from_url(os.environ["REDIS_URL"])
    await r.flushdb()
    await r.aclose()
    async with gateway_app.router.lifespan_context(gateway_app):
        transport = httpx.ASGITransport(app=gateway_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://gateway") as client:
            yield client


@pytest.fixture
async def api_key(control):
    resp = await control.post("/api/eval/team", json={})
    assert resp.status_code == 200
    return resp.json()["api_key"]
