"""Work that nobody waits for: the paperwork after an answer."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Any


def start_task(running: set[asyncio.Task], work: Coroutine[Any, Any, None]) -> asyncio.Task:
    """Run something as its own task, so that it finishes even if the request it came from is
    cancelled. Python may throw away a task that nobody holds on to, hence the set `running`
    (app.state.background). When the gateway stops, it waits for everything in there."""
    task = asyncio.create_task(work)
    running.add(task)
    task.add_done_callback(running.discard)
    return task


async def all_done(running: set[asyncio.Task]) -> None:
    """Waits until there is no work left. Paperwork can start more paperwork, so we look again."""
    while running:
        await asyncio.wait(running)
        await asyncio.sleep(0)          # one moment for `discard` above. Without it, we could go round here forever
