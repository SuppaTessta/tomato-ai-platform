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
from collections.abc import Iterator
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
            "I got somebody else's order. What now?",
            "The app says delivered, but nothing has arrived.",
            "Can I cancel? The restaurant hasn't started cooking yet.",
            "My coupon doesn't work. It says it has expired.",
            "The dosa was cold and the chutney was missing.",
            "How long does a refund take to reach my bank?",
            "Mera payment fail ho gaya, par paise kat gaye.",
            "Can I order now and get it at 9 tonight?",
            "I'm allergic to peanuts. How do I tell the restaurant?",
            "The driver was very friendly. How can I give a tip?",
            "Can I pay in cash?",
            "I forgot to ask for no onions. Can I still change that?",
            "खाना ठंडा था। मैं शिकायत कैसे करूँ?",
            "How do I delete my account?",
            "The bill is higher than the price in the app. Why?",
            "Can two of us order from different restaurants at once?",
            "The paneer smelled bad, so I didn't eat it.",
            "I can't log in. The code never arrives on my phone.",
            "How do I get a bill with the GST number of my company?",
            "Somebody else has ordered with my account!",
            "Do you deliver to the railway station?",
            "The driver asked me for extra money. Is that allowed?",
            "I ordered the wrong size. Can I swap it?",
            "Bhaiya, order kahan tak pahuncha?",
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
            "Something light, please. I ate too much at lunch.",
            "A birthday dinner for six people. Two of them are vegan.",
            "What goes well with butter chicken?",
            "बच्चों के लिए कुछ कम तीखा बताइए।",
            "Which South Indian breakfast is good when I have no time?",
            "What can I eat on a fasting day?",
            "A good snack for a cricket evening?",
            "Which rice dish is the least oily?",
            "Kuch naya try karna hai, Bengali style.",
            "A healthy lunch for the office, please.",
        ],
    ),
    "Example: menu writer": Example(
        "cheapest",
        "You write the menus of the restaurants on Tomato, a food delivery app. One short, tasty line for each dish.",
        {"response_format": {"type": "json_schema", "json_schema": {"name": "dish", "schema": DISH}}},
        [
            f"Write a menu entry for {dish}."
            for dish in (
                *("paneer tikka", "chole bhature", "filter coffee", "fish curry", "masala dosa", "mutton biryani"),
                *("gulab jamun", "pav bhaji", "rajma chawal", "mango lassi", "vada pav", "dal makhani"),
            )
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
                "the driver is on the way",
                "the rain makes everything slower tonight",
                "the kitchen has just started cooking",
                "the restaurant had to close early, so the order was cancelled",
                "the refund of ₹240 is on its way",
                "the driver is waiting at the gate",
                "the food leaves the kitchen in two minutes",
                "the address has no house number",
            )
        ],
    ),
}


def body_for(team: str, question: str) -> dict[str, Any]:
    messages = [{"role": "system", "content": TEAMS[team].job}, {"role": "user", "content": question}]
    return {"model": "auto", "messages": messages, "max_tokens": 200, **TEAMS[team].more}


def questions_of(team: str) -> Iterator[str]:
    """Like a pack of cards: every question has its turn before any comes again. Only now and then somebody asks
    the last one once more, as real customers do. So the cache has something to do."""
    while True:
        for question in random.sample(TEAMS[team].questions, len(TEAMS[team].questions)):
            yield question
            if random.random() < 0.3:
                yield question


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
    packs = {name: questions_of(name) for name in TEAMS}
    async with httpx.AsyncClient(base_url=settings.gateway_url, timeout=90) as gateway:
        while not stop.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), pause_s(settings.examples_per_hour, datetime.now(IST)))
                return
            team = random.choice(list(TEAMS))
            try:
                await ask(gateway, team, keys[team], next(packs[team]))
            except httpx.HTTPError as e:
                log.warning("nobody at the gateway: %r", e)
