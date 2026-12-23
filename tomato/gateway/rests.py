"""Models that asked for a break.

"429 too many requests" means: our allowance for this ONE model is used up for now. The company is
healthy, and its other models have allowances of their own. So this is no case for the circuit
breaker, which guards whole companies. We leave this model alone, for exactly as long as it asked.

The note lives in Redis, like the breaker's, so all gateway processes see it. It deletes itself when
the time is over. If Redis is down, nobody rests: asking once too often is better than not asking.
"""

from __future__ import annotations

import logging

import redis.asyncio as aioredis

log = logging.getLogger("tomato.rests")

UNKNOWN_S = 3.0       # it didn't say how long
LONGEST_S = 60.0      # ask again at least once a minute, even if it said "tomorrow"


class RestingModels:
    def __init__(self, redis: aioredis.Redis):
        self.redis = redis

    async def rest(self, label: str, seconds: float | None) -> None:
        wait = min(UNKNOWN_S if seconds is None else seconds, LONGEST_S)
        try:
            if wait > 0:
                await self.redis.set(f"rest:{label}", "1", px=max(1, int(wait * 1000)))
        except Exception as e:  # noqa: BLE001
            log.warning("could not note that %s rests: %r", label, e)

    async def seconds_left(self, label: str) -> float:
        """0 = awake."""
        try:
            return max(0, await self.redis.pttl(f"rest:{label}")) / 1000
        except Exception as e:  # noqa: BLE001
            log.warning("could not see whether %s rests: %r", label, e)
            return 0.0
