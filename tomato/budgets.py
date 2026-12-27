"""Monthly budgets per team: "how MUCH may this team spend?"

Shared by two services: the gateway ENFORCES budgets on every request, and the
control plane SHOWS them to admins.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

import redis.asyncio as aioredis

log = logging.getLogger("tomato.budgets")

IST = ZoneInfo("Asia/Kolkata")  # Tomato is an Indian company: months start at midnight IST
MICRO = 1_000_000  # money is stored as whole micro-rupees (see BudgetTracker)
VISITORS_RUNS_INR = 10.0  # for the comparisons of one visitor per day


def current_period() -> str:
    """'2026-12': the budget month, in Indian time."""
    return datetime.now(IST).strftime("%Y-%m")


def today() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d")


def rupees(amount: float) -> str:
    """₹1,250.00 for normal amounts, ₹0.004 for tiny ones (never a puzzling "₹0.00")."""
    if amount >= 1:
        return f"₹{amount:,.2f}"
    return "₹" + (f"{amount:.6f}".rstrip("0").rstrip(".") or "0")


PROMISE_S = 300  # longer than any request takes. If a gateway crashes, its promises are forgotten after that

# A request promises what it will probably cost, before it is sent. The next one sees what is spent AND what the others
# have promised. Without that, twenty big requests in the same moment all saw the same free budget, and all went through.
# One script inside Redis, like in gateway/limits.py: nothing can happen between looking and promising.
#
# KEYS: two for every fence: its total (a hash), and its promises (a sorted set; the score says when one expires).
# ARGV: my promise "<micro-rupees>:<tokens>:<request>", then for every fence the most rupees and the most tokens (-1: any).
_PROMISE = f"""
local now = tonumber(redis.call('TIME')[1])
for i = 1, #KEYS, 2 do
  redis.call('ZREMRANGEBYSCORE', KEYS[i + 1], 0, now)
  local used = redis.call('HMGET', KEYS[i], 'micro_inr', 'prompt_tokens', 'completion_tokens')
  local money, tokens = tonumber(used[1] or 0), tonumber(used[2] or 0) + tonumber(used[3] or 0)
  for _, promise in ipairs(redis.call('ZRANGE', KEYS[i + 1], 0, -1)) do
    local m, t = string.match(promise, '^(%d+):(%d+):')
    money, tokens = money + tonumber(m), tokens + tonumber(t)
  end
  local most_money, most_tokens = tonumber(ARGV[i + 1]), tonumber(ARGV[i + 2])
  if (most_money >= 0 and money >= most_money) or (most_tokens >= 0 and tokens >= most_tokens) then return 0 end
end
for i = 1, #KEYS, 2 do
  redis.call('ZADD', KEYS[i + 1], now + {PROMISE_S}, ARGV[1])
  redis.call('EXPIRE', KEYS[i + 1], {PROMISE_S})
end
return 1
"""


@dataclass
class TeamUsage:
    period: str
    spent_inr: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    requests: int = 0
    cache_lookups: int = 0
    cache_hits: int = 0

    @property
    def tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


class BudgetTracker:
    """Monthly spend per team, in a Redis hash  spend:<team_id>:<YYYY-MM>. Two more hashes count for
    everybody together (spend:all:<month>), and for the teams of strangers (spend:strangers:<day>).

    Money is stored as an INTEGER number of micro-rupees (1 rupee = 1,000,000).
    Decimal fractions like 0.1 can't be stored exactly as floating-point
    numbers, and adding thousands of them slowly drifts. Whole numbers never
    drift.
    """

    def __init__(self, redis: aioredis.Redis, platform_budget_inr: float = 0, strangers_day_inr: float = 0):
        self.redis = redis
        self.platform_budget_inr = platform_budget_inr  # for all teams together, 0 = no limit
        self.strangers_day_inr = strangers_day_inr  # per day, for all teams that strangers made, 0 = no limit
        self._promise = redis.register_script(_PROMISE)

    @staticmethod
    def _key(team_id: str, period: str) -> str:
        return f"spend:{team_id}:{period}"

    async def usage(self, team_id: str, period: str | None = None) -> TeamUsage:
        """Raises if Redis is unreachable: "we don't know" must never be
        reported as "zero spent"."""
        period = period or current_period()
        micro, *counts = await self.redis.hmget(
            self._key(team_id, period),
            "micro_inr",
            "prompt_tokens",
            "completion_tokens",
            "requests",
            "cache_lookups",
            "cache_hits",
        )
        return TeamUsage(period, int(micro or 0) / MICRO, *(int(n or 0) for n in counts))

    async def record(
        self,
        team: dict,
        inr: float,
        prompt_tokens: int,
        completion_tokens: int,
        requests: int = 1,
        cache: str | None = None,
        promise: str | None = None,
    ) -> None:
        """`requests=0` adds the cost of a helper call (topic check, repair) without counting it
        as one more request. `cache` says whether the cache was asked: "hit", "miss" or "off".
        `promise`: this is the bill for it, so it is no longer needed."""
        key, everybody = self._key(str(team["team_id"]), current_period()), self._key("all", current_period())
        try:
            pipe = self.redis.pipeline()
            pipe.hincrby(everybody, "micro_inr", round(inr * MICRO))
            pipe.expire(everybody, 60 * 60 * 24 * 62)
            if team.get("stranger"):
                pipe.hincrby(self._key("strangers", today()), "micro_inr", round(inr * MICRO))
                pipe.expire(self._key("strangers", today()), 60 * 60 * 24 * 3)
            pipe.hincrby(key, "micro_inr", round(inr * MICRO))
            pipe.hincrby(key, "prompt_tokens", prompt_tokens)
            pipe.hincrby(key, "completion_tokens", completion_tokens)
            pipe.hincrby(key, "requests", requests)
            if cache in ("hit", "miss"):
                pipe.hincrby(key, "cache_lookups", 1)
                pipe.hincrby(key, "cache_hits", 1 if cache == "hit" else 0)
            pipe.expire(key, 60 * 60 * 24 * 62)  # keep about two months, then clean up
            if promise:
                for _, promises, *_ in self._fences(team):
                    pipe.zrem(promises, promise)
            await pipe.execute()
        except Exception as e:  # noqa: BLE001
            log.error("budget record failed for team %s: %r", team["team_id"], e)

    # Comparisons (workers/evals.py) are asked and paid for by our own team "Evals". Without a limit for each visitor,
    # the first one could use up its month. Counted per day, and not in the visitor's own budget: after a comparison,
    # the playground should still work.

    async def record_run(self, visitor: str, inr: float) -> None:
        key = self._key(f"runs-of-{visitor}", today())
        await self.redis.hincrby(key, "micro_inr", round(inr * MICRO))
        await self.redis.expire(key, 60 * 60 * 24 * 2)

    async def no_more_runs(self, visitor: str) -> bool:
        return (await self.usage(f"runs-of-{visitor}", today())).spent_inr >= VISITORS_RUNS_INR

    async def over_budget(self, team: dict) -> str | None:
        """Return a message if the team, or the whole platform, has used up its budget, else None.

        This is the quick look at the very beginning, for a clear message. Requests that are still on
        their way are looked at in promise(), when we know how large this one is.
        """
        if team.get("budget_inr") is not None and float(team["budget_inr"]) <= 0:
            return "Team monthly budget is ₹0, so no requests are allowed."
        has_own_limit = team.get("budget_inr") is not None or team.get("token_budget") is not None
        if not has_own_limit and not self.platform_budget_inr and not team.get("stranger"):
            return None
        try:
            everybody, used, strangers = await asyncio.gather(
                self.usage("all"), self.usage(str(team["team_id"])), self.usage("strangers", today())
            )
        except Exception as e:  # noqa: BLE001
            log.warning("budget check failed open: %r", e)
            return None
        if self.platform_budget_inr and everybody.spent_inr >= self.platform_budget_inr:
            return "The platform's budget for all teams is used up this month. Please contact the platform team."
        if team.get("stranger") and self.strangers_day_inr and strangers.spent_inr >= self.strangers_day_inr:
            return "Today's budget for all test teams together is used up. It starts again at midnight, Indian time."
        if team.get("budget_inr") is not None and used.spent_inr >= float(team["budget_inr"]):
            return (
                f"Team monthly budget of {rupees(float(team['budget_inr']))} is used up "
                f"(spent {rupees(used.spent_inr)} in {used.period})."
            )
        if team.get("token_budget") is not None and used.tokens >= int(team["token_budget"]):
            return (
                f"Team monthly token budget of {team['token_budget']} is used up "
                f"({used.tokens} tokens in {used.period})."
            )
        return None

    def _fences(self, team: dict) -> list[tuple[str, str, float | None, int | None]]:
        """All limits for this team: (key of the total, key of the promises, most rupees, most tokens)."""
        month, day, me = current_period(), today(), str(team["team_id"])
        fences = []
        if team.get("budget_inr") is not None or team.get("token_budget") is not None:
            fences.append((self._key(me, month), f"promises:{me}", team.get("budget_inr"), team.get("token_budget")))
        if self.platform_budget_inr:
            fences.append((self._key("all", month), "promises:all", self.platform_budget_inr, None))
        if team.get("stranger") and self.strangers_day_inr:
            fences.append((self._key("strangers", day), "promises:strangers", self.strangers_day_inr, None))
        return fences

    async def promise(self, team: dict, request_id: str, inr: float, tokens: int) -> str | None:
        """Sets this amount aside. "" if there is nothing to watch, None if there is no room: then the budget will be
        used up by requests that are being answered right now."""
        if not (fences := self._fences(team)):
            return ""
        promise = f"{round(inr * MICRO)}:{tokens}:{request_id}"
        limits: list[int] = []
        for _, _, most_inr, most_tokens in fences:
            limits += [
                -1 if most_inr is None else round(float(most_inr) * MICRO),
                -1 if most_tokens is None else int(most_tokens),
            ]
        try:
            room = await self._promise(
                keys=[k for total, set_, *_ in fences for k in (total, set_)], args=[promise, *limits]
            )
        except Exception as e:  # noqa: BLE001
            log.warning("budget promise failed open: %r", e)
            return ""
        return promise if room else None

    async def take_back(self, team: dict, promise: str) -> None:
        """Nobody has answered, so there is nothing to pay."""
        try:
            pipe = self.redis.pipeline()
            for _, promises, *_ in self._fences(team):
                pipe.zrem(promises, promise)
            await pipe.execute()
        except Exception as e:  # noqa: BLE001
            log.warning("a promise was not taken back, it expires by itself: %r", e)
