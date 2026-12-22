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


def test_known_price_change_happens_by_itself():
    # Google doubles this price on 1 January 2027, while the live link must stay up.
    def price(day):
        return cost_inr("gemini", "gemini-3.8-flash", M, 0, 1, on=day)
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
    (("gemini", "gemini-3.8-flash"), "xhigh", "high"),
    (("gemini", "gemini-3.8-flash"), "banana", "low"),       # nonsense = the default
    (("anthropic", "a-new-model"), "high", "high"),          # unknown: pass the wish along
])
def test_thinking_level_is_one_the_model_accepts(model, asked, got):
    assert find(*model).effort_for(asked) == got


@pytest.fixture
def everyone():
    return {n: make_provider(n, None) for n in ("gemini", "openrouter", "anthropic")}


@pytest.mark.parametrize("policy, expected", [
    ("cheapest", ["claude-haiku-5-5", "openai/gpt-5-mini", "gemini-3.5-flash-lite"]),
    ("best_quality", ["claude-sonnet-5-6", "gemini-3.8-flash", "openai/gpt-5-mini"]),
])
def test_order_of_models_per_policy(everyone, policy, expected):
    chain = candidates("auto", policy, everyone)
    assert [t.model for t in chain] == expected
    assert len({t.provider.name for t in chain}) == 3        # each company once


def test_pinned_model_goes_first_and_keeps_its_backups(everyone):
    for name in ("gemini/gemini-3.8-flash", "gemini-3.8-flash"):
        chain = candidates(name, "cheapest", everyone)
        assert [t.model for t in chain] == ["gemini-3.8-flash", "claude-haiku-5-5",
                                            "openai/gpt-5-mini"]
        assert chain[0].pinned and not chain[1].pinned
    # OpenRouter's model names contain a slash themselves.
    assert candidates("openai/gpt-5-mini", "cheapest", everyone)[0].provider.name == "openrouter"


def test_route_can_limit_the_companies(everyone):
    chain = candidates("claude-haiku-5-5", "cheapest", everyone, allowed=["gemini"])
    assert {t.provider.name for t in chain} == {"gemini"}
