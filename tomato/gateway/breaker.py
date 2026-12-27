"""Circuit breaker: stop calling a provider that keeps failing.

Like the breaker in a house's fuse box: when something goes wrong too often,
it "opens" and cuts the line, so we stop wasting time (and the client's
patience) on a provider that is down.

The three states, per provider:

  CLOSED     normal. Every request may use the provider. We count its successes
             and failures, and start counting anew every cb_window_s (30 s).
     |  5 failures in a row: it is down.
     |  Or 5 failures that are at least half of all calls: it is not down, but
     |  so sick that asking it does more harm than good.
     v
  OPEN       provider skipped instantly (no waiting for a timeout) until the
             cooldown (cb_cooldown_ms) passes. Answers to requests that began
             earlier still come in. They don't count, neither good nor bad.
     |  cooldown over
     v
  HALF-OPEN  exactly ONE request (the "probe") is let through to test it.
             probe succeeds -> CLOSED (counters reset)
             probe fails    -> OPEN again for another cooldown

Why Redis and not a Python variable? The gateway runs several worker
processes (and could run on several machines). A variable lives in one
process only, so each would learn about an outage separately. Redis gives
all of them one shared view.

If Redis itself is down, the breaker "fails open": it lets requests through.
Losing the breaker is better than blocking every LLM call.
"""

from __future__ import annotations

import logging
import time

import redis.asyncio as aioredis

log = logging.getLogger("tomato.breaker")


class CircuitBreaker:
    def __init__(self, redis: aioredis.Redis, threshold: int, window_s: int, cooldown_ms: int):
        self.redis = redis
        self.threshold = threshold
        self.window_s = window_s
        self.cooldown_ms = cooldown_ms

    @staticmethod
    def _keys(provider: str) -> tuple[str, str, str]:
        base = f"cb:{provider}"
        return f"{base}:calls", CircuitBreaker.open_key(provider), f"{base}:probe"

    @staticmethod
    def open_key(provider: str) -> str:
        """The note that says until when a circuit is open. No note: it is closed."""
        return f"cb:{provider}:open_until"

    @staticmethod
    def state(open_until: float | None) -> str:
        if open_until is None:
            return "closed"
        return "open" if time.time() * 1000 < open_until else "half_open"

    async def allow(self, provider: str) -> bool:
        """May a request use this provider right now?"""
        try:
            note = await self.redis.get(self.open_key(provider))
        except Exception as e:  # noqa: BLE001
            log.warning("breaker allow() failed open for %s: %r", provider, e)
            return True
        return await self.admit(provider, float(note) if note else None)

    async def admit(self, provider: str, open_until: float | None) -> bool:
        """The same for somebody who has already read the note (lookout.py)."""
        state = self.state(open_until)
        if state != "half_open":
            return state == "closed"
        try:
            # SET ... NX only succeeds for the first caller, so exactly one request becomes the probe.
            # The probe slot expires on its own in case that request dies without reporting back.
            return bool(await self.redis.set(self._keys(provider)[2], "1", nx=True, px=max(self.cooldown_ms, 5000)))
        except Exception as e:  # noqa: BLE001
            log.warning("breaker admit() failed open for %s: %r", provider, e)
            return True

    async def _state_now(self, provider: str) -> str:
        note = await self.redis.get(self.open_key(provider))
        return self.state(float(note) if note else None)

    async def _count(self, key: str, ok: bool, broke_off: bool = False) -> tuple[int, int, int]:
        """Notes how a call ended. Returns (failures in a row, all failures, all successes)."""
        pipe = self.redis.pipeline()
        pipe.hincrby(key, "good" if ok else "bad", 1)
        if broke_off:
            pipe.hincrby(key, "good", -1)
        pipe.hset(key, "row", 0) if ok else pipe.hincrby(key, "row", 1)
        pipe.expire(key, self.window_s, nx=True)  # nx: the 30 s begin with the first call
        pipe.hmget(key, "row", "bad", "good")
        row, bad, good = (await pipe.execute())[-1]
        return int(row or 0), int(bad or 0), int(good or 0)

    async def record_success(self, provider: str) -> None:
        calls_key, open_key, probe_key = self._keys(provider)
        try:
            now = await self._state_now(provider)
            if now == "open":  # a late answer. Only the probe may close the circuit
                return
            if now == "half_open":  # the probe worked: back to CLOSED, and yesterday's failures are forgotten
                await self.redis.delete(open_key, probe_key, calls_key)
            await self._count(calls_key, ok=True)
        except Exception as e:  # noqa: BLE001
            log.warning("breaker record_success failed for %s: %r", provider, e)

    async def release_probe(self, provider: str) -> None:
        """The request told us nothing about the provider's health (e.g. the client sent
        nonsense). If it was the probe, free the slot so another request can test."""
        try:
            await self.redis.delete(self._keys(provider)[2])
        except Exception as e:  # noqa: BLE001
            log.warning("breaker release_probe failed for %s: %r", provider, e)

    async def record_failure(self, provider: str, broke_off: bool = False) -> bool:
        """Count a failure. Returns True if the breaker is now OPEN. `broke_off`: a stream that died in the
        middle. Its first words were counted as a success, and that is taken back."""
        calls_key, open_key, probe_key = self._keys(provider)
        try:
            now = await self._state_now(provider)
            if now == "open":  # a late answer. The end of the break stays where it is
                return True
            row, bad, good = await self._count(calls_key, ok=False, broke_off=broke_off)
            down, sick = row >= self.threshold, bad >= self.threshold and bad >= good
            if now == "half_open" or down or sick:
                open_until = time.time() * 1000 + self.cooldown_ms
                pipe = self.redis.pipeline()
                # Keep the key a while after the cooldown so we can tell
                # "half-open" from "closed"; it cleans itself up later.
                pipe.set(open_key, str(open_until), px=self.cooldown_ms + 300_000)
                pipe.delete(probe_key)
                await pipe.execute()
                log.warning("circuit OPEN for %s (%d failures, %d successes)", provider, bad, good)
                return True
            return False
        except Exception as e:  # noqa: BLE001
            log.warning("breaker record_failure failed for %s: %r", provider, e)
            return False
