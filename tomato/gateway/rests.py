"""Models that asked for a break.

"429 too many requests" means: our allowance for this ONE model is used up for now. The company is
healthy, and its other models have allowances of their own. So this is no case for the circuit
breaker, which guards whole companies. We leave this model alone, for exactly as long as it asked.

The note lives in Redis, like the breaker's, so all gateway processes see it. It deletes itself when
the time is over. If Redis is down, nobody rests: asking once too often is better than not asking.
"""

from __future__ import annotations

import logging
import time

import redis.asyncio as aioredis

log = logging.getLogger("tomato.rests")

UNKNOWN_S = 3.0       # it didn't say how long
LONGEST_S = 60.0      # ask again at least once a minute, even if it said "tomorrow"


class RestingModels:
    def __init__(self, redis: aioredis.Redis):
        self.redis = redis

    @staticmethod
    def key(label: str) -> str:
        return f"rest:{label}"

    async def rest(self, label: str, seconds: float | None) -> float:
        """Leaves a note with the time when the model may be asked again. Who reads it: lookout.py.
        Returns how long it rests."""
        wait = min(UNKNOWN_S if seconds is None else seconds, LONGEST_S)
        try:
            if wait > 0:
                await self.redis.set(self.key(label), time.time() * 1000 + wait * 1000, px=max(1, int(wait * 1000)))
        except Exception as e:  # noqa: BLE001
            log.warning("could not note that %s rests: %r", label, e)
        return wait
