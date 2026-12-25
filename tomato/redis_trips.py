"""One trip to Redis for everybody who wants something at the same moment.

A question costs Redis almost nothing. It costs US something: borrow a connection, write, wait, read,
give the connection back. When 50 requests arrived together, each with seven small questions, that
was 350 trips, and the customers waited for them. Like a waiter who runs to the kitchen for every
single glass of water.

This waiter looks around first:

  * All questions that come up in the same turn of the event loop go into one trip (Redis calls
    that a "pipeline"), and everybody gets his own answer.
  * If ten tables ask the very same thing ("is the kitchen still open?"), he asks once.

Nobody waits longer for it, because the trip starts as soon as the code that is running just now
makes a pause. And the more customers there are, the fewer trips each of them costs.

The code that asks doesn't notice any of this: `await redis.get(...)` looks the same as always.
There are two rules. Questions of the same moment have no order among themselves. And questions that
wait for something to happen (XREADGROUP with `block`) don't belong here, because everybody on the
same trip would wait with them. The clerks in tomato/workers use an ordinary client for that.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

import redis.asyncio as aioredis

# These only look and change nothing, so one answer is good for everybody who asks the same.
READING = {"GET", "MGET", "HMGET"}


@dataclass
class Order:
    command: tuple[Any, ...]
    options: dict[str, Any]
    answers: list[asyncio.Future] = field(default_factory=list)       # one for everybody who asked this


class SharedTrips(aioredis.Redis):
    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._orders: list[Order] = []                # what the next trip will ask
        self._readings: dict[tuple, Order] = {}       # those of them that others may join
        self._walking: set[asyncio.Task[None]] = set()

    # (A future instead of a coroutine: `await` works with both.)
    def execute_command(self, *command: Any, **options: Any) -> asyncio.Future:  # type: ignore[override]
        """Every single command of the library comes through here."""
        loop = asyncio.get_running_loop()
        if not self._orders:
            loop.call_soon(self._start)               # = after everybody else who can run right now
        order = self._readings.get(command) if command[0] in READING else None
        if order is None:
            order = Order(command, options)
            self._orders.append(order)
            if command[0] in READING:
                self._readings[command] = order
        order.answers.append(answer := loop.create_future())
        return answer

    def _start(self) -> None:
        orders, self._orders, self._readings = self._orders, [], {}
        walk = asyncio.create_task(self._walk(orders))
        self._walking.add(walk)                       # Python may throw away a task that nobody holds
        walk.add_done_callback(self._walking.discard)

    async def _walk(self, orders: list[Order]) -> None:
        try:
            if len(orders) == 1:
                results = [await super().execute_command(*orders[0].command, **orders[0].options)]
            else:
                pipe = self.pipeline(transaction=False)
                for order in orders:
                    pipe.execute_command(*order.command, **order.options)
                results = await pipe.execute(raise_on_error=False)
        except Exception as e:  # noqa: BLE001        # Redis can't be reached: everybody has to know
            results = [e] * len(orders)
        for order, result in zip(orders, results, strict=True):
            for answer in order.answers:
                if answer.done():
                    continue                          # this customer has left in the meantime
                if isinstance(result, Exception):
                    answer.set_exception(result)
                else:
                    answer.set_result(result)
