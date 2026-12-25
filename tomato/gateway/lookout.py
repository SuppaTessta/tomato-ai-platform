"""One look at all kitchens: which models are resting, which circuits are open?

Both answers are notes in Redis (rests.py, breaker.py). We read all of them with one question, before
we know which model will be asked. It costs no trip of its own, because it travels together with the
rate limit and the budget. If something goes wrong with the first model and time has passed, the
executor looks again.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field

import redis.asyncio as aioredis

from tomato.gateway.breaker import CircuitBreaker
from tomato.gateway.rests import RestingModels
from tomato.gateway.routing import all_models
from tomato.providers import Provider

log = logging.getLogger("tomato.lookout")


@dataclass
class Look:
    at: float = field(default_factory=time.monotonic)
    open_until: dict[str, float] = field(default_factory=dict)  # company -> clock time in ms
    awake_at: dict[str, float] = field(default_factory=dict)  # "company/model" -> clock time in ms

    def seconds_to_rest(self, label: str) -> float:
        """0 = awake."""
        return max(0.0, self.awake_at.get(label, 0) / 1000 - time.time())


class Lookout:
    def __init__(self, redis: aioredis.Redis, providers: dict[str, Provider]):
        self.redis = redis
        self.companies, self.models = list(providers), all_models(providers)
        self.keys = [CircuitBreaker.open_key(c) for c in self.companies] + [RestingModels.key(m) for m in self.models]

    async def look(self) -> Look:
        """If Redis is down, everything looks fine: trying once too often is better than not trying."""
        if not self.keys:
            return Look()
        try:
            notes = [float(n) if n else None for n in await self.redis.mget(self.keys)]
        except Exception as e:  # noqa: BLE001
            log.warning("could not look around: %r", e)
            return Look()
        n = len(self.companies)
        return Look(
            open_until={c: t for c, t in zip(self.companies, notes[:n], strict=True) if t},
            awake_at={m: t for m, t in zip(self.models, notes[n:], strict=True) if t},
        )
