"""Circuit breaker: stop calling a provider that keeps failing.

Like the breaker in a house's fuse box: when something goes wrong too often,
it "opens" and cuts the line, so we stop wasting time (and the client's
patience) on a provider that is down.

The three states, per provider:

  CLOSED     normal. Every request may use the provider. We count failures IN A
             ROW: any success sets the count back to 0, and so does a quiet
             spell of cb_window_s without a failure.
     |  cb_failure_threshold failures in a row
     v
  OPEN       provider skipped instantly (no waiting for a timeout) until the
             cooldown (cb_cooldown_ms) passes.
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
        return f"{base}:fails", CircuitBreaker.open_key(provider), f"{base}:probe"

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

    async def record_success(self, provider: str) -> None:
        try:
            await self.redis.delete(*self._keys(provider))     # back to CLOSED
        except Exception as e:  # noqa: BLE001
            log.warning("breaker record_success failed for %s: %r", provider, e)

    async def release_probe(self, provider: str) -> None:
        """The request told us nothing about the provider's health (e.g. the client sent
        nonsense). If it was the probe, free the slot so another request can test."""
        try:
            await self.redis.delete(self._keys(provider)[2])
        except Exception as e:  # noqa: BLE001
            log.warning("breaker release_probe failed for %s: %r", provider, e)

    async def record_failure(self, provider: str) -> bool:
        """Count a failure. Returns True if the breaker is now OPEN."""
        fails_key, open_key, probe_key = self._keys(provider)
        try:
            was_probing = await self.redis.get(open_key) is not None
            pipe = self.redis.pipeline()
            pipe.incr(fails_key)
            pipe.expire(fails_key, self.window_s)   # forgotten after a quiet spell
            fails, _ = await pipe.execute()
            if was_probing or fails >= self.threshold:
                open_until = time.time() * 1000 + self.cooldown_ms
                pipe = self.redis.pipeline()
                # Keep the key a while after the cooldown so we can tell
                # "half-open" from "closed"; it cleans itself up later.
                pipe.set(open_key, str(open_until), px=self.cooldown_ms + 300_000)
                pipe.delete(probe_key)
                await pipe.execute()
                log.warning("circuit OPEN for %s (%s failures)", provider, fails)
                return True
            return False
        except Exception as e:  # noqa: BLE001
            log.warning("breaker record_failure failed for %s: %r", provider, e)
            return False
