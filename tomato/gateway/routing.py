"""Choosing which model answers a request, and who takes over if it can't.

How the client's "model" field is read:
  * "anthropic/claude-haiku-5-5"  -> exactly that model ("pinned")
  * "claude-haiku-5-5"            -> same thing, if the name is on our menu
  * "auto" or any name we don't know -> the policy decides
"""

from __future__ import annotations

from dataclasses import dataclass

from tomato.catalog import Model, typical_cost
from tomato.providers import Provider


@dataclass(frozen=True)
class Target:
    provider: Provider
    model: str
    pinned: bool = False  # True when the client asked for this model by name

    @property
    def label(self) -> str:
        return f"{self.provider.name}/{self.model}"


def all_models(providers: dict[str, Provider]) -> list[str]:
    return [f"{n}/{m.name}" for n, p in providers.items() for m in p.config.models]


def _rank(policy: str, provider: Provider, model: Model, latency_ms: dict[str, float]) -> tuple:
    """A sort key: the smallest comes first. Ties are broken by price. Spares go to the very end:
    a free model would win "cheapest" every time, and use up its small allowance in a minute."""
    price = typical_cost(provider.name, model.name)
    if policy == "best_quality":
        return (model.spare, -model.quality, price)
    if policy == "fastest":
        # A model we have no recent measurement for counts as 0 ms, so it gets tried
        # next and THEN has a number. If unmeasured models went last instead, the
        # first one we ever measured would win forever.
        return (model.spare, latency_ms.get(f"{provider.name}/{model.name}", 0), price)
    return (model.spare, price)       # "cheapest", also the default


def candidates(requested_model: str, policy: str, providers: dict[str, Provider],
               latency_ms: dict[str, float] | None = None,
               allowed: list[str] | None = None) -> list[Target]:
    """The models to try, best first. The first is our choice; the rest are backups.

    First comes the best model of each company: if Anthropic is down, another Anthropic
    model won't help. Then the companies' other models, because a model can also be busy
    all by itself (each has its own allowance). The very last are the spares.

    `allowed` (from a named route) limits which companies may be used at all.

    A pinned request still gets backups. We chose availability over exactness:
    Tomato's support bot answering with a different model beats it going down. The
    response header X-Tomato-Fallback tells the client when this happened.
    """
    pool = {n: p for n, p in providers.items() if not allowed or n in allowed}
    wanted = (requested_model or "auto").strip()

    pinned: Target | None = None
    # Only models from our menu (catalog.py) can be pinned. For any other we don't know the price,
    # so we couldn't bill it, and a public test key could order the most expensive one there is.
    # Any unknown name is routed by the policy.
    company, _, name = wanted.partition("/")
    for p in pool.values():
        for m in p.config.models:
            if pinned is None and (wanted == m.name or (company, name) == (p.name, m.name)):
                pinned = Target(p, m.name, pinned=True)

    menu = [(p, m) for p in pool.values() for m in p.config.models]
    menu.sort(key=lambda pm: _rank(policy, pm[0], pm[1], latency_ms or {}))

    chain = [pinned] if pinned else []
    others: list[Target] = []
    spares: list[Target] = []
    for provider, model in menu:
        if pinned and (provider.name, model.name) == (pinned.provider.name, pinned.model):
            continue
        if model.spare:
            place = spares
        else:
            place = others if any(t.provider.name == provider.name for t in chain) else chain
        place.append(Target(provider, model.name))
    return chain + others + spares
