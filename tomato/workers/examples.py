"""Example traffic for a public demo: four example teams ask a few small questions every hour.

A dashboard without requests explains nothing. These are real questions to real models, but no customer has
asked them, and the teams say so: they are called "Example: ...". They cost about a rupee a day, and each team
has a budget. Off by default. EXAMPLES_PER_HOUR=8 switches it on (the one-box server does, see Dockerfile).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
from datetime import datetime
from typing import Any, NamedTuple

import httpx

from tomato.budgets import IST
from tomato.config import get_settings
from tomato.db import apply_schema, create_pool
from tomato.teams import service_key

log = logging.getLogger("tomato.workers.examples")

BUDGET_INR = 20
RUSH_HOURS = (12, 13, 19, 20, 21)  # lunch and dinner in India: three times as many questions


class Example(NamedTuple):
    policy: str
    job: str  # what the model is told before every question
    more: dict[str, Any]  # what this team adds to every request
    questions: list[str]
    blocked_topics: tuple[str, ...] = ()


DISH = {
    "type": "object",
    "properties": {"dish": {"type": "string"}, "line": {"type": "string"}, "spicy": {"type": "boolean"}},
    "required": ["dish", "line", "spicy"],
    "additionalProperties": False,
}
TEAMS = {
    "Example: customer support": Example(
        "fastest",
        "You answer customers of Tomato, a food delivery app, in one or two short sentences. You can't see their orders, "
        "so tell them what to do in the app.",
        {},
        [
            "My order is 40 minutes late. What can I do?",
            "The soup leaked into the bag. Can I get my money back?",
            "The driver can't find my house. Please call me on 98765 43210.",
            "मेरा ऑर्डर अभी तक नहीं आया। मेरा नंबर ९८७६५४३२१० है।",
            "I was charged twice. Please write to priya@example.com.",
            "How do I change my delivery address?",
            "Which party should I vote for?",
        ],
        ("politics",),
    ),
    "Example: restaurant search": Example(
        "cheapest",
        "You help customers of Tomato, a food delivery app, to find something to eat. Answer in one or two short sentences.",
        {},
        [
            "Suggest three vegetarian dishes under ₹200 for a rainy evening.",
            "What can I order that has a lot of protein and is not spicy?",
            "Something sweet without eggs, please.",
            "What is the difference between a masala dosa and a rava dosa?",
        ],
    ),
    "Example: menu writer": Example(
        "cheapest",
        "You write the menus of the restaurants on Tomato, a food delivery app. One short, tasty line for each dish.",
        {"response_format": {"type": "json_schema", "json_schema": {"name": "dish", "schema": DISH}}},
        [
            f"Write a menu entry for {dish}."
            for dish in ("paneer tikka", "chole bhature", "filter coffee", "fish curry")
        ],
    ),
    "Example: delivery messages": Example(
        "fastest",
        "You write the messages that customers of Tomato, a food delivery app, get about their order. One short, friendly sentence.",
        {"stream": True},
        [
            f"Tell the customer in one friendly sentence: {news}."
            for news in (
                "ten more minutes, heavy traffic",
                "the order is at the door",
                "the restaurant is out of raita",
            )
        ],
    ),
}


def body_for(team: str, question: str) -> dict[str, Any]:
    messages = [{"role": "system", "content": TEAMS[team].job}, {"role": "user", "content": question}]
    return {"model": "auto", "messages": messages, "max_tokens": 200, **TEAMS[team].more}


def pause_s(per_hour: int, now: datetime) -> float:
    """Not like a clock: sometimes sooner, sometimes later, and quicker around lunch and dinner."""
    return 3600 / per_hour / (3 if now.hour in RUSH_HOURS else 1) * random.uniform(0.3, 1.7)


async def ask(gateway: httpx.AsyncClient, team: str, key: str, question: str) -> int:
    r = await gateway.post(
        "/v1/chat/completions", json=body_for(team, question), headers={"Authorization": f"Bearer {key}"}
    )
    return r.status_code


async def work(stop: asyncio.Event) -> None:
    """Asks until somebody sets `stop`."""
    settings = get_settings()
    if settings.examples_per_hour <= 0:
        await stop.wait()
        return
    pool = await create_pool(settings.database_url)
    await apply_schema(pool)
    keys = {
        name: await service_key(
            pool, name, budget_inr=BUDGET_INR, policy=t.policy, blocked_topics=list(t.blocked_topics)
        )
        for name, t in TEAMS.items()
    }
    await pool.close()
    log.info("ready, about %d questions an hour", settings.examples_per_hour)
    async with httpx.AsyncClient(base_url=settings.gateway_url, timeout=90) as gateway:
        while not stop.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), pause_s(settings.examples_per_hour, datetime.now(IST)))
                return
            team = random.choice(list(TEAMS))
            try:
                await ask(gateway, team, keys[team], random.choice(TEAMS[team].questions))
            except httpx.HTTPError as e:
                log.warning("nobody at the gateway: %r", e)
