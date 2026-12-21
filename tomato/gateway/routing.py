"""Choosing which provider and model answer a request.

Day 1 version: pick ONE provider. Fallbacks, retries and the circuit breaker
come in the next step, built on top of `candidates()` below.

How the client's "model" field is read:
  * "anthropic/claude-haiku-5-5" -> that provider, that exact model (pinned).
  * a provider's default model name, e.g. "gemini-3.8-flash" -> that provider.
  * "auto" or any name we don't know -> the team's routing policy decides.
"""

from __future__ import annotations

from dataclasses import dataclass

from tomato.providers import Provider

POLICIES = ("cheapest", "fastest", "best_quality")


@dataclass(frozen=True)
class Target:
    provider: Provider
    model: str
    pinned: bool  # True when the client named this provider explicitly


def _price(p: Provider) -> float:
    # Weighted towards output tokens, which usually cost more and dominate replies.
    return p.config.input_inr_per_m + 3 * p.config.output_inr_per_m


def rank_by_policy(policy: str, providers: list[Provider],
                   latency_ms: dict[str, float] | None = None) -> list[Provider]:
    """Order providers best-first for a policy. The order matters because the
    fallback step will try them one after another."""
    if policy == "best_quality":
        return sorted(providers, key=lambda p: (-p.config.quality, _price(p)))
    if policy == "fastest":
        lat = latency_ms or {}
        # Providers we have no measurement for go last but keep a stable order.
        return sorted(providers, key=lambda p: (lat.get(p.name, float("inf")), _price(p)))
    return sorted(providers, key=_price)  # "cheapest" is the default


def candidates(requested_model: str, policy: str, providers: dict[str, Provider],
               latency_ms: dict[str, float] | None = None,
               allowed: list[str] | None = None) -> list[Target]:
    """Return the ordered list of (provider, model) pairs to try.

    The first item is the preferred choice; the rest are the fallback chain.
    `allowed` (from a named route) limits which providers may be used at all.

    A pinned request ("anthropic/...") still gets fallbacks after the pinned
    provider. We chose availability over exactness: Tomato's support bot
    answering with a different model beats it going down. The response header
    X-Tomato-Fallback tells the client this happened.
    """
    pool = {n: p for n, p in providers.items() if not allowed or n in allowed}
    model = (requested_model or "auto").strip()

    pinned: Target | None = None
    if "/" in model:
        prefix, rest = model.split("/", 1)
        if prefix in pool:
            pinned = Target(pool[prefix], rest, pinned=True)
    if pinned is None:
        for p in pool.values():
            if model == p.config.default_model:
                pinned = Target(p, model, pinned=True)
                break

    ranked = rank_by_policy(policy, list(pool.values()), latency_ms)
    chain = [Target(p, p.config.default_model, pinned=False) for p in ranked]
    if pinned:
        chain = [pinned] + [t for t in chain if t.provider.name != pinned.provider.name]
    return chain
