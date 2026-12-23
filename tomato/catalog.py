"""The model menu: what teams can order, what it costs, and each model's habits.

Prices and habits belong to a MODEL, not to a company: Claude Sonnet costs 20
times more than Claude Haiku. Keeping them all in this one file means the rest
of the code needs no special cases. Adding a model = adding one entry here.

Two habits of modern models matter to us:

THINKING. Many models first "think" (write hidden notes) and then answer. That
improves hard answers, but it is slower, it is billed as output, and it uses up
the client's max_tokens. With a small limit the notes can eat everything and
the reply comes back EMPTY. So we ask each model for the least thinking it can
do, unless the client asks for more with OpenAI's `reasoning_effort` field, and
we add some extra room for the notes (`thinking_room`).

PRICES CHANGE. Each price has a start date, so a known future change takes
effect by itself, even while nobody is watching the server.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

# Thinking levels, least first (OpenAI's names for them).
EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh")


@dataclass(frozen=True)
class Price:
    """US dollars per 1 million tokens."""

    start: date                          # first day this price applies
    usd_in: float
    usd_out: float
    # A few models charge more for the whole request when the prompt is very long.
    long_prompt_over: int | None = None
    long_usd_in: float = 0.0
    long_usd_out: float = 0.0

    def rates(self, prompt_tokens: int) -> tuple[float, float]:
        if self.long_prompt_over is not None and prompt_tokens > self.long_prompt_over:
            return self.long_usd_in, self.long_usd_out
        return self.usd_in, self.usd_out


@dataclass(frozen=True)
class Model:
    name: str                            # exactly as the provider's API expects it
    # 1 (basic) to 5 (best). This is OUR judgement, used by the "best_quality"
    # policy. The eval runner (M6) is how we check it with evidence.
    quality: int
    prices: tuple[Price, ...]
    spare: bool = False                  # always the last one we try, whatever the policy says
    efforts: tuple[str, ...] = ()        # thinking levels it accepts; () = we don't know
    default_effort: str | None = None    # what we ask for when the client doesn't say
    thinking_room: int = 0               # extra output tokens reserved for hidden notes
    can_force_tools: bool = True         # accepts "you MUST use a tool" (tool_choice "required")

    def price_on(self, day: date) -> Price:
        """The newest price that has already started."""
        started = [p for p in self.prices if p.start <= day]
        return max(started, key=lambda p: p.start) if started else self.prices[0]

    def effort_for(self, wanted: str | None) -> str | None:
        """The closest level this model accepts to what the client asked for."""
        if not self.efforts:
            return wanted                # unknown model: pass the client's wish along
        if wanted not in EFFORTS:
            return self.default_effort
        return min(self.efforts, key=lambda e: abs(EFFORTS.index(e) - EFFORTS.index(wanted)))

    def output_limit(self, asked: int, effort: str | None) -> int:
        """The client's max_tokens, plus room for the hidden notes if it thinks."""
        return asked + (0 if effort in (None, "none") else self.thinking_room)


def thinks_hard(effort: str | None) -> bool:
    """At these levels a model may stay silent for a long time before answering."""
    return effort in ("medium", "high", "xhigh")


# Prices checked on 22 Dec 2026:
#   https://platform.claude.com/docs/en/about-claude/pricing
#   https://ai.google.dev/gemini-api/docs/pricing   (paid tier)
#
# Google's bigger Flash models are not on the menu. Measured on 24 Dec 2026 with a free key, five
# questions each: 3.5 and 3.6 took 11 to 16 seconds and failed twice each, 3.7 and 3.8 never answered
# ("high demand"). Both Flash-Lite models answered every time, in about a second.
_2026 = date(2026, 1, 1)
CATALOG: dict[str, tuple[Model, ...]] = {
    "anthropic": (
        Model("claude-haiku-5-5", quality=3,
              prices=(Price(_2026, 0.10, 0.50, long_prompt_over=100_000,
                            long_usd_in=0.50, long_usd_out=2.50),),
              efforts=("none", "low", "medium", "high", "xhigh"), default_effort="none",
              thinking_room=4_000),
        # Always thinks; it can't be switched off.
        Model("claude-sonnet-5-6", quality=5, prices=(Price(_2026, 2.00, 10.00),),
              efforts=("low", "medium", "high", "xhigh"), default_effort="medium",
              thinking_room=8_000, can_force_tools=False),
    ),
    "gemini": (
        # A free key may ask each of them 15 times a minute. Two models, two allowances (rests.py).
        # "minimal" instead of "low" thinking: 40 tokens instead of 170 for a one-sentence answer.
        Model("gemini-3.1-flash-lite", quality=1, prices=(Price(_2026, 0.25, 1.50),),
              efforts=("minimal", "low", "medium", "high"), default_effort="minimal", thinking_room=1_000),
        Model("gemini-3.5-flash-lite", quality=2, prices=(Price(_2026, 0.30, 2.50),),
              efforts=("minimal", "low", "medium", "high"), default_effort="minimal", thinking_room=1_000),
    ),
    "openrouter": (
        # Any free model that is up right now; OpenRouter picks one. Costs nothing, but without
        # credits it allows only 20 requests a minute and 50 a day. So it is our spare.
        Model("openrouter/free", quality=1, prices=(Price(_2026, 0, 0),), spare=True,
              efforts=("low", "medium", "high"), default_effort="low", thinking_room=2_000),
    ),
    # Fake models for tests (see providers/mock.py).
    "mock-a": (Model("mock-a-model", quality=1, prices=(Price(_2026, 0.10, 0.40),)),),
    "mock-b": (Model("mock-b-model", quality=2, prices=(Price(_2026, 0.20, 0.80),)),
               Model("mock-b-pro", quality=5, prices=(Price(_2026, 2.00, 8.00),))),
}

# Embedding models: US dollars per 1 million tokens, input only.
EMBEDDINGS = {"gemini-embedding-2": 0.20, "gemini-embedding-001": 0.15, "mock-embedding": 0.10}


def embedding_cost_inr(model: str, tokens: int, usd_inr: float) -> float:
    return tokens * EMBEDDINGS.get(model, 0.20) / 1_000_000 * usd_inr


# A client may pin a model that isn't on the menu, e.g. "anthropic/claude-opus-5-6".
# We don't know its price, so we bill it like an expensive one: budgets should err
# on the safe side, never let someone overspend unnoticed.
_UNKNOWN_PRICE = (Price(_2026, 10.00, 50.00),)


def find(provider: str, name: str) -> Model:
    for m in CATALOG.get(provider, ()):
        if m.name == name:
            return m
    return Model(name, quality=0, prices=_UNKNOWN_PRICE)


def cost_inr(provider: str, model: str, prompt_tokens: int, completion_tokens: int,
             usd_inr: float, on: date | None = None) -> float:
    usd_in, usd_out = find(provider, model).price_on(on or date.today()).rates(prompt_tokens)
    return (prompt_tokens * usd_in + completion_tokens * usd_out) / 1_000_000 * usd_inr


def typical_cost(provider: str, model: str, on: date | None = None) -> float:
    """What an ordinary request costs (1,000 tokens in, 300 out), to compare models.
    Comparing input prices alone would mislead: output costs several times more."""
    return cost_inr(provider, model, 1_000, 300, usd_inr=1.0, on=on)
