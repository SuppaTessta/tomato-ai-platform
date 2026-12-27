"""Remembering how fast each model has been, for the "fastest" policy.

For each model ("anthropic/claude-haiku-5-5") we keep the last 50 latency samples in a Redis list and use
the MEDIAN. Why the median, not the average? One very slow request (say 20 s)
would drag an average up for a long time; the median ignores single outliers.

The sample is "time until the first useful byte": the whole reply for normal
calls, the first words for streams. That is what a user feels as "speed".
Only answers to apps count (chat.py), not the small jobs of the platform itself.

Numbers nobody has refreshed for 10 minutes are forgotten. A model that was slow
this morning then gets another chance, instead of being avoided forever.
"""

from __future__ import annotations

import contextlib
import statistics

import redis.asyncio as aioredis

SAMPLES = 50
FORGET_AFTER_S = 600


class LatencyTracker:
    def __init__(self, redis: aioredis.Redis):
        self.redis = redis

    async def record(self, model: str, ms: float) -> None:
        key = f"lat:{model}"
        with contextlib.suppress(Exception):  # nice to have, never a reason to fail
            pipe = self.redis.pipeline()
            pipe.lpush(key, int(ms))
            pipe.ltrim(key, 0, SAMPLES - 1)  # keep only the newest 50
            pipe.expire(key, FORGET_AFTER_S)
            await pipe.execute()

    async def medians(self, models: list[str]) -> dict[str, float]:
        try:
            pipe = self.redis.pipeline()
            for m in models:
                pipe.lrange(f"lat:{m}", 0, -1)
            results = await pipe.execute()
        except Exception:  # noqa: BLE001
            return {}
        return {m: statistics.median(int(x) for x in vals) for m, vals in zip(models, results, strict=True) if vals}
