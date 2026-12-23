"""Prices, model habits, and the order in which models are tried."""

from datetime import date

import pytest

from tomato import catalog
from tomato.catalog import cost_inr, find, typical_cost
from tomato.gateway.routing import candidates

from .test_adapters import make_provider

M = 1_000_000


def test_cost_formula():
    # mock-a-model costs $0.10 in / $0.40 out per million tokens; 100 rupees per dollar.
    assert cost_inr("mock-a", "mock-a-model", M, 0, 100) == pytest.approx(10)
    assert cost_inr("mock-a", "mock-a-model", 0, M, 100) == pytest.approx(40)
    assert cost_inr("mock-a", "mock-a-model", M // 2, M // 4, 100) == pytest.approx(15)


def test_known_price_change_happens_by_itself(monkeypatch):
    # Google doubles a price like this on 1 January 2027, while the live link must stay up.
    changing = catalog.Model("changing", quality=1, prices=(
        catalog.Price(date(2026, 1, 1), 0.75, 3.75), catalog.Price(date(2027, 1, 1), 1.50, 7.50)))
    monkeypatch.setitem(catalog.CATALOG, "gemini", (changing,))

    def price(day):
        return cost_inr("gemini", "changing", M, 0, 1, on=day)
    assert price(date(2026, 12, 31)) == pytest.approx(0.75)
    assert price(date(2027, 1, 1)) == pytest.approx(1.50)


def test_very_long_prompts_cost_more():
    haiku = ("anthropic", "claude-haiku-5-5")
    assert cost_inr(*haiku, 100_000, 0, 1) == pytest.approx(0.01)      # $0.10 per million
    assert cost_inr(*haiku, 100_001, 0, 1) == pytest.approx(0.05, rel=0.01)   # $0.50


def test_unknown_model_is_billed_like_an_expensive_one():
    every_known = [typical_cost(p, m.name) for p, ms in catalog.CATALOG.items() for m in ms]
    assert typical_cost("anthropic", "some-model-we-never-heard-of") > max(every_known)


@pytest.mark.parametrize("model, asked, got", [
    (("anthropic", "claude-haiku-5-5"), None, "none"),       # cheapest and fastest by default
    (("anthropic", "claude-haiku-5-5"), "minimal", "none"),  # nearest level it has
    (("anthropic", "claude-sonnet-5-6"), "none", "low"),     # can't stop thinking entirely
    (("gemini", "gemini-3.5-flash-lite"), "xhigh", "high"),
    (("gemini", "gemini-3.5-flash-lite"), "banana", "minimal"),  # nonsense = the default
    (("anthropic", "a-new-model"), "high", "high"),          # unknown: pass the wish along
])
def test_thinking_level_is_one_the_model_accepts(model, asked, got):
    assert find(*model).effort_for(asked) == got


@pytest.fixture
def everyone():
    return {n: make_provider(n, None) for n in ("gemini", "openrouter", "anthropic")}


HAIKU, SONNET, OLD, NEW, SPARE = ("claude-haiku-5-5", "claude-sonnet-5-6", "gemini-3.1-flash-lite",
                                  "gemini-3.5-flash-lite", "openrouter/free")


@pytest.mark.parametrize("policy, expected", [
    ("cheapest", [HAIKU, OLD, NEW, SONNET, SPARE]),
    ("best_quality", [SONNET, NEW, HAIKU, OLD, SPARE]),
    ("fastest", [OLD, SONNET, NEW, HAIKU, SPARE]),
])
def test_order_of_models_per_policy(everyone, policy, expected):
    # First the best model of each company, then their other models. The spare comes last under
    # every policy, although it costs nothing and nobody has timed it yet.
    speed = {f"gemini/{OLD}": 650, f"gemini/{NEW}": 700, f"anthropic/{SONNET}": 800, f"anthropic/{HAIKU}": 900}
    assert [t.model for t in candidates("auto", policy, everyone, speed)] == expected


def test_pinned_model_goes_first_and_keeps_its_backups(everyone):
    for name in ("gemini/gemini-3.5-flash-lite", "gemini-3.5-flash-lite"):
        chain = candidates(name, "cheapest", everyone)
        assert [t.model for t in chain] == [NEW, HAIKU, OLD, SONNET, SPARE]
        assert chain[0].pinned and not chain[1].pinned
    # OpenRouter's model names contain a slash themselves.
    for name in ("openrouter/free", "openrouter/openrouter/free"):
        chain = candidates(name, "cheapest", everyone)
        assert (chain[0].provider.name, chain[0].model) == ("openrouter", SPARE)
        assert [t.model for t in chain].count(SPARE) == 1


def test_the_spare_costs_nothing():
    assert typical_cost("openrouter", "openrouter/free") == 0


def test_route_can_limit_the_companies(everyone):
    chain = candidates("claude-haiku-5-5", "cheapest", everyone, allowed=["gemini"])
    assert {t.provider.name for t in chain} == {"gemini"}
