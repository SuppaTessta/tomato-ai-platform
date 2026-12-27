"""The example teams of the public demo: honest names, small bills, and questions that work."""

import asyncio
import dataclasses
from datetime import datetime

import pytest

from tomato.budgets import IST
from tomato.gateway import form
from tomato.gateway.app import app as gateway_app
from tomato.guardrails.structured import OutputFormat
from tomato.teams import service_key
from tomato.workers import examples
from tomato.workers.examples import TEAMS, ask, body_for, pause_s, questions_of, work

QUESTIONS = [(name, question) for name, team in TEAMS.items() for question in team.questions]


@pytest.mark.parametrize("team, question", QUESTIONS)
def test_every_question_is_a_good_request_from_somebody_who_says_what_he_is(team, question):
    body = body_for(team, question)
    form.check(body)
    OutputFormat.from_request(body)
    assert team.startswith("Example: ") and body["max_tokens"] <= 200
    # Without this, a real model asks "which shop do you mean?" or writes a letter of complaint for the customer.
    job = body["messages"][0]
    assert job["role"] == "system" and "Tomato, a food delivery app" in job["content"]


def test_every_question_has_its_turn_before_any_comes_again():
    """A shadow test wants many DIFFERENT questions. The cache wants some that come twice."""
    team = "Example: customer support"
    everything, asked, twice = set(TEAMS[team].questions), [], 0
    for question in questions_of(team):
        if asked and question == asked[-1]:
            twice += 1
            continue
        if len(asked) == len(everything):
            break
        asked.append(question)
    assert set(asked) == everything and len(everything) > 24 and twice > 0


async def test_they_ask_like_everybody_else(gateway):
    name = "Example: delivery messages"
    key = await service_key(gateway_app.state.pool, name, budget_inr=20, policy=TEAMS[name].policy)
    assert await ask(gateway, name, key, TEAMS[name].questions[0]) == 200
    team = await gateway_app.state.pool.fetchrow("SELECT * FROM teams WHERE name = $1", name)
    assert (team["routing_policy"], team["owner"], float(team["budget_inr"])) == ("fastest", "platform", 20)


def test_about_as_many_as_ordered():
    night, dinner = datetime(2026, 12, 25, 3, tzinfo=IST), datetime(2026, 12, 25, 20, tzinfo=IST)
    average = [sum(pause_s(10, when) for _ in range(2000)) / 2000 for when in (night, dinner)]
    assert average == [pytest.approx(360, rel=0.1), pytest.approx(120, rel=0.1)]


async def test_nobody_asks_anything_unless_it_is_switched_on(monkeypatch):
    async def not_allowed(*_, **__):
        raise AssertionError("it touched the database")

    monkeypatch.setattr(examples, "create_pool", not_allowed)
    off = dataclasses.replace(examples.get_settings(), examples_per_hour=0)
    monkeypatch.setattr(examples, "get_settings", lambda: off)
    stop = asyncio.Event()
    waiting = asyncio.create_task(work(stop))
    await asyncio.sleep(0.05)
    assert not waiting.done()
    stop.set()
    await waiting
