"""Everything in one program, for a server that is small and free.

  uvicorn tomato.onebox:app

On a normal server each of our programs lives in a container of its own (docker-compose.yml), and
Caddy sends every request to the right one. A free server has room for one small program. So this
one plays all the parts: doorman, gateway, control room, agent, and the three clerks in the
background. (And four example teams, so that the demo has something to show.) The parts themselves are the same code and don't know about it.

What we gain: a quarter of the memory. What we lose: the walls between the parts. If one of them
used up the processor, all of them would be slow, and a crash takes all of them down for some
seconds. That is fine for a demo, and it is why docker-compose.yml stays the plan for real traffic.

deploy/onebox.sh starts it, together with its own Postgres and Redis.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager

import httpx
from starlette.routing import Router

from tomato.agent.app import app as agent
from tomato.config import own_address
from tomato.control.app import app as control
from tomato.gateway.app import app as gateway
from tomato.workers import evals, examples, shadows, traces

log = logging.getLogger("tomato.onebox")

MAX_REQUEST = 11 * 1024 * 1024  # like in deploy/Caddyfile: larger requests are refused at the door
AWAKE_EVERY_S = 240


async def doorman(scope, receive, send) -> None:
    """Who gets this request? The same rules as in deploy/Caddyfile."""
    path = scope["path"]
    part = gateway if path.startswith("/v1/") else agent if path.startswith("/agent/") else control
    await part(scope, receive, send)


async def keep_working(
    name: str, clerk: Callable[[asyncio.Event], Awaitable[None]], stop: asyncio.Event, pause_s: float = 2
) -> None:
    """What Docker's "restart: unless-stopped" does for a container: whoever falls over is put back on his feet."""
    while not stop.is_set():
        try:
            await clerk(stop)
        except Exception:
            log.exception("the %s stumbled, starting again", name)
            await asyncio.sleep(pause_s)


async def stay_awake(address: str, http: httpx.AsyncClient, every_s: float = AWAKE_EVERY_S) -> None:
    """Free servers fall asleep when nothing goes out (Railway) or nobody comes in (Render) for some
    minutes, and the next visitor has to wait. So we call our own front door now and then. That is
    traffic in both directions, and we notice if the door is stuck."""
    while True:
        await asyncio.sleep(every_s)
        try:
            r = await http.get(f"{address}/healthz")
            if r.status_code != 200:
                log.warning("our own front door answered %s", r.status_code)
        except httpx.HTTPError as e:
            log.warning("our own front door did not answer: %r", e)


@asynccontextmanager
async def lifespan(_):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for noisy in ("httpx", "httpx2"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    async with (
        gateway.router.lifespan_context(gateway),
        control.router.lifespan_context(control),
        agent.router.lifespan_context(agent),
        httpx.AsyncClient(timeout=30) as http,
    ):
        stop = asyncio.Event()
        clerks = [
            asyncio.create_task(keep_working(name, clerk, stop))
            for name, clerk in (
                ("filing clerk", traces.work),
                ("eval runner", evals.work),
                ("shadow clerk", shadows.work),
                ("example teams", examples.work),
            )
        ]
        address = own_address()
        wake_up_calls = [asyncio.create_task(stay_awake(address, http))] if address else []
        log.info("ready, public address: %s", address or "unknown")
        yield
        # All clerks can be interrupted at any moment without losing anything (see their files).
        # A few seconds are enough to finish what is on the desk.
        stop.set()
        await asyncio.wait(clerks, timeout=6)
        for task in clerks + wake_up_calls:
            task.cancel()
        await asyncio.gather(*clerks, *wake_up_calls, return_exceptions=True)


app = Router(default=doorman, lifespan=lifespan, max_body_size=MAX_REQUEST)
