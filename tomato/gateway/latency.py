"""Remembering how fast each provider has been, for the "fastest" policy.

For each provider we keep the last 50 latency samples in a Redis list and use
the MEDIAN. Why the median, not the average? One very slow request (say 20 s)
would drag an average up for a long time; the median ignores single outliers.

The sample is "time until the first useful byte": the whole reply for normal
calls, the first chunk for streams. That is what a user feels as "speed".
"""

from __future__ import annotations

import statistics

import redis.asyncio as aioredis

SAMPLES = 50


class LatencyTracker:
    def __init__(self, redis: aioredis.Redis):
        self.redis = redis

    async def record(self, provider: str, ms: float) -> None:
        key = f"lat:{provider}"
        try:
            pipe = self.redis.pipeline()
            pipe.lpush(key, int(ms))
            pipe.ltrim(key, 0, SAMPLES - 1)    # keep only the newest 50
            await pipe.execute()
        except Exception:  # noqa: BLE001  (speed stats are nice-to-have, never fatal)
            pass

    async def medians(self, providers: list[str]) -> dict[str, float]:
        try:
            pipe = self.redis.pipeline()
            for p in providers:
                pipe.lrange(f"lat:{p}", 0, -1)
            results = await pipe.execute()
        except Exception:  # noqa: BLE001
            return {}
        return {p: statistics.median(int(x) for x in vals)
                for p, vals in zip(providers, results) if vals}
