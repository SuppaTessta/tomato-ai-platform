"""Rate limits per API key: "how FAST may this key send requests?"

(Budgets, "how MUCH may this team spend?", are in tomato/budgets.py.)

The counters live in Redis so that every gateway process sees the same
numbers. If Redis is unreachable, requests are let through ("fail open"):
blocking all of Tomato's LLM traffic because a counter store is down would be
worse than a few minutes without limits.
"""

from __future__ import annotations

import logging
import math
import uuid
from dataclasses import dataclass

import redis.asyncio as aioredis

log = logging.getLogger("tomato.limits")

# A "sliding window log". For each key we keep a sorted set of the times of
# its recent requests. To decide on a new request:
#   1. throw away entries older than 60 s
#   2. count what's left
#   3. if under the limit, add this request's time and allow it
# Every request has a name (its trace id). If the same one is counted again, because an admin has
# changed the key in the meantime, its first entry goes away: one request is one request.
#
# This runs as a Lua script INSIDE Redis. Redis runs a script all at once,
# with nothing else in between, so two requests arriving together can't
# both see "59 of 60" and both get in.
#
# The time comes from Redis's own clock (TIME), not the gateway's, so several
# gateway machines with slightly different clocks still agree.
_SLIDING_WINDOW = """
local key    = KEYS[1]
local window = tonumber(ARGV[1])
local limit  = tonumber(ARGV[2])
local t      = redis.call('TIME')
local now    = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
redis.call('ZREMRANGEBYSCORE', key, 0, now - window)
redis.call('ZREM', key, ARGV[3])
local count = redis.call('ZCARD', key)
if count < limit then
  redis.call('ZADD', key, now, ARGV[3])
  redis.call('PEXPIRE', key, window)
  return {1, limit - count - 1, 0}
end
local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
if not oldest[2] then return {0, 0, window} end   -- limit is 0: nothing is ever allowed
return {0, 0, math.max(1, tonumber(oldest[2]) + window - now)}
"""


@dataclass
class RateDecision:
    allowed: bool
    limit: int
    remaining: int
    retry_after_s: int     # how long until a slot frees up (0 if allowed)


class RateLimiter:
    def __init__(self, redis: aioredis.Redis, window_ms: int = 60_000):
        self.window_ms = window_ms
        self._script = redis.register_script(_SLIDING_WINDOW)

    async def hit(self, key_id: str, limit: int, request_id: str | None = None) -> RateDecision:
        try:
            allowed, remaining, retry_ms = await self._script(
                keys=[f"rl:key:{key_id}"],
                args=[self.window_ms, limit, request_id or uuid.uuid4().hex])
        except Exception as e:  # noqa: BLE001
            log.warning("rate limiter failed open: %r", e)
            return RateDecision(True, limit, limit, 0)
        return RateDecision(bool(allowed), limit, int(remaining), math.ceil(int(retry_ms) / 1000))
