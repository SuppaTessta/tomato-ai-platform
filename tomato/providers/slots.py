"""How many questions may be at one company at the same moment?

Some companies count not only the requests per minute, but also how many they are answering right
now. Measured on 24 Dec 2026: our Claude account allows 25 at once. Number 26 gets a "429", although
a place becomes free moments later.

So we do what a full restaurant does: who finds no free table waits at the door, first come, first
served. Nobody tells us how many tables there are, so we learn it: when number 26 is sent away, there
are 25. Every few seconds we let one more in, in case we learned too small a number: a stranger with the
same account may have occupied places.

Each gateway process learns on its own. That needs no shared memory: if two of them are too many
together, both are refused now and then, and both shrink.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections import deque

ONE_MORE_EVERY_S = 3.0


class Slots:
    def __init__(self) -> None:
        self.taken = 0
        self.learned: int | None = None        # None = we were never refused
        self.refused_at = 0.0
        self.queue: deque[asyncio.Future[None]] = deque()

    def places(self) -> float:
        if self.learned is None:
            return math.inf
        return self.learned + int((time.monotonic() - self.refused_at) / ONE_MORE_EVERY_S)

    async def take(self, at_the_front: bool = False) -> None:
        """Comes back when there is a free place, and occupies it."""
        if self.taken < self.places() and (at_the_front or not self.queue):
            self.taken += 1
            return
        me = asyncio.get_running_loop().create_future()
        self.queue.appendleft(me) if at_the_front else self.queue.append(me)
        try:
            await me                           # invite() occupies the place for us
        except asyncio.CancelledError:
            if me.done() and not me.cancelled():
                self.give_back()               # invited at the very moment we lost patience
            else:
                self.queue.remove(me)
            raise

    def give_back(self) -> None:
        self.taken -= 1
        self.invite()

    def sent_away(self) -> None:
        """The company refused one of ours: it was full with all the others."""
        self.taken -= 1
        self.learned, self.refused_at = max(1, self.taken), time.monotonic()

    def invite(self) -> None:
        """Whoever is first in the queue may go in, as long as there are free places."""
        while self.queue and self.taken < self.places():
            guest = self.queue.popleft()
            if not guest.done():
                self.taken += 1
                guest.set_result(None)
