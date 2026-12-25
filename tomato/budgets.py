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
    ) -> None:
        """`requests=0` adds the cost of a helper call (topic check, repair) without counting it
        as one more request. `cache` says whether the cache was asked: "hit", "miss" or "off"."""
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
            await pipe.execute()
        except Exception as e:  # noqa: BLE001
            log.error("budget record failed for team %s: %r", team["team_id"], e)

    async def over_budget(self, team: dict) -> str | None:
        """Return a message if the team, or the whole platform, has used up its budget, else None.

        This check happens BEFORE the call, but the cost is only known AFTER
        it. So requests already in flight when the limit is reached can push
        the total slightly over. See DECISIONS.md D27 for why we accept that.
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
