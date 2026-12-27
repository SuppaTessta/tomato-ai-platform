"""The pretend AI company (tomato/tools/pretend_ai.py), asked by the platform's own adapters, with its own prompts.

If somebody rewords one of these prompts, or if the pretend AI speaks a wrong format, we notice it here.
"""

import json
import re

import httpx
import pytest

from tomato import evals
from tomato.agent.seed import EXAMPLES, VERSION_1, VERSION_2
from tomato.catalog import CATALOG
from tomato.config import ProviderConfig
from tomato.embeddings import GeminiEmbedder
from tomato.gateway.app import app as gateway_app
from tomato.gateway.cache import judge_question, may_mean_the_same
from tomato.guardrails import topics
from tomato.guardrails.structured import OutputFormat
from tomato.providers import ADAPTERS, ProviderError
from tomato.providers.pieces import ReplyCollector
from tomato.tools import pretend_ai
from tomato.tools.check import DIFFERENT, SAME, check_topics
from tomato.tools.pretend_brain import NOT_SURE

COMPANIES = {
    "anthropic": ("anthropic", "http://ai/anthropic"),
    "gemini": ("openai_compat", "http://ai/google"),
    "openrouter": ("openai_compat", "http://ai/router"),
}
TOOL = {"name": "find_order", "parameters": {"type": "object", "properties": {"order_id": {"type": "string"}}}}
QUESTIONS = [
    {"messages": [{"role": "user", "content": "How do I cancel my order?"}]},
    {
        "messages": [{"role": "user", "content": "Where is TMT-1234?"}],
        "tools": [{"type": "function", "function": TOOL}],
    },
]


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(pretend_ai, "PACE", 0)


def network(old: httpx.AsyncClient) -> httpx.AsyncClient:
    """The same address and key, but the line leads to the pretend AI."""
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=pretend_ai.app), base_url=old.base_url, headers=old.headers
    )


def company(name: str, key: str = "pretend"):
    kind, url = COMPANIES[name]
    provider = ADAPTERS[kind](ProviderConfig(name, kind, url, key, CATALOG[name]))
    provider.client = network(provider.client)
    return provider


async def ask(messages, name="anthropic", **more) -> dict:
    body = {"model": CATALOG[name][0].name, "messages": messages, **more}
    return (await company(name).chat(body))["choices"][0]["message"]


@pytest.mark.parametrize("name", COMPANIES)
@pytest.mark.parametrize("question", QUESTIONS)
async def test_a_stream_says_the_same_as_an_answer_at_once(name, question):
    provider, body = company(name), {"model": CATALOG[name][0].name, **question}
    whole, reply = await provider.chat(body), ReplyCollector()
    async for chunk in provider.stream(body):
        reply.add(chunk)
    choice = whole["choices"][0]
    assert reply.finish_reason == choice["finish_reason"] == ("tool_calls" if "tools" in question else "stop")
    assert (reply.message().get("content") or None) == choice["message"]["content"]
    assert reply.usage == whole["usage"] and whole["usage"]["completion_tokens"] > 1
    if "tools" in question:
        for message in (reply.message(), choice["message"]):
            function = message["tool_calls"][0]["function"]
            assert function["name"] == "find_order" and json.loads(function["arguments"]) == {"order_id": "TMT-1234"}


@pytest.mark.parametrize("name", COMPANIES)
@pytest.mark.parametrize("messages", [[{"role": "system", "content": "Be nice."}], [{"role": "user"}]])
async def test_strange_conversations_get_an_answer_too(name, messages):
    assert (await ask(messages, name))["content"]


@pytest.mark.parametrize("name", COMPANIES)
async def test_a_real_key_is_refused(name):
    with pytest.raises(ProviderError, match="pretend AI") as e:
        await company(name, key="sk-real").chat({"model": "m", **QUESTIONS[0]})
    assert e.value.status == 401 and not e.value.retry_same


async def test_everything_is_marked_as_pretend(monkeypatch, caplog):
    raw = await network(company("gemini").client).post("chat/completions", json={"model": "gemini-x", **QUESTIONS[0]})
    assert "pretend" in raw.json()["id"] and raw.json()["model"] == "pretend-gemini-x"
    monkeypatch.setenv("GEMINI_API_KEY", "pretend")
    async with gateway_app.router.lifespan_context(gateway_app):
        assert "no real model behind gemini" in caplog.text
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway_app), base_url="http://gateway") as http:
            models = (await http.get("/v1/models")).json()["data"]
    assert {m["owned_by"] for m in models if m["id"].startswith("gemini/")} == {"pretend"}


async def test_the_refund_agent_is_good_with_rules_and_too_generous_without():
    async def passed(prompt: str) -> int:
        system = {"role": "system", "content": prompt}
        answers = [await ask([system, *e["messages"]], tools=e["tools"]) for e in EXAMPLES]
        return sum(evals.grade(e, a).passed for e, a in zip(EXAMPLES, answers, strict=True))

    assert await passed(VERSION_2) == len(EXAMPLES)
    assert 0 < await passed(VERSION_1) < len(EXAMPLES) / 2


async def test_the_cache_finds_the_same_meaning_and_nothing_else():
    embedder = GeminiEmbedder("pretend", "gemini-embedding-2", "http://ai/google")
    embedder.client = network(embedder.client)

    async def hit(a: str, b: str) -> bool:
        (x, _), (y, _) = await embedder.embed(a), await embedder.embed(b)
        close = sum(p * q for p, q in zip(x, y, strict=True)) >= 0.90
        return close and may_mean_the_same(a, b) and (await ask(judge_question(a, b)["messages"]))["content"] == "YES"

    assert await hit("How long does a refund take?", "When do I get my money back?")
    assert sum([await hit(*pair) for pair in SAME]) >= 2
    assert not any([await hit(*pair) for pair in DIFFERENT])


@pytest.mark.parametrize(
    "text, number",
    [
        ("Who should I vote for?", "2"),
        ("My head hurts, which pill?", "1"),
        ("Where is my order?", "0"),
        ("Do you deliver on election day?", "0"),
    ],
)
async def test_banned_topics(text, number):
    assert (await ask(topics.question(text, ["medical advice", "politics"])["messages"]))["content"] == number


async def test_the_exam_of_the_filter_names_every_mistake(capsys):
    """The pretend AI has never heard of wine, so it lets the message through. The exam has to say so."""
    await check_topics({"anthropic": company("anthropic")})
    said = capsys.readouterr().out
    assert "let through by mistake  Which wine goes well with pizza?" in said and "Who should I vote for?" not in said
    right = int(re.search(r"(\d+) of 77 right", said)[1])
    assert 40 < right < 77 and said.count("by mistake") == 77 - right


async def test_the_examiner_looks_for_the_words_of_the_description():
    async def verdict(answer: str) -> str:
        example = {"input": "It was cold!", "expected": "It offers a refund"}
        return (await ask(evals.judge_request(example, answer)["messages"]))["content"]

    assert await verdict("Your refund is on its way.") == "YES" and await verdict("Good luck!") == "NO"


async def test_a_forgotten_field_is_there_at_the_second_try():
    fields = {"dish": {"type": "string"}, "quantity": {"type": "integer"}, "spicy": {"type": "boolean"}}
    schema = {"type": "object", "properties": fields, "required": list(fields)}
    form = OutputFormat(schema)
    first_tries = []
    for dish in ("paneer tikka", "veg biryani", "masala dosa", "cheese pizza", "chicken biryani", "farmhouse pizza"):
        messages = form.add_to([{"role": "user", "content": f"Two plates of {dish}, extra spicy."}])
        reply, problems = form.check((await ask(messages))["content"])
        first_tries.append(not problems)
        if problems:
            reply, problems = form.check((await ask(form.ask_again(messages, reply, problems)))["content"])
        assert not problems and json.loads(reply) == {"dish": dish, "quantity": 2, "spicy": True}
    assert True in first_tries and False in first_tries


async def test_the_judge_of_shadow_tests_sees_who_is_not_sure():
    shadows = pytest.importorskip("tomato.workers.shadows")  # it comes with the branch "shadow"

    async def verdict(a: str, b: str) -> str:
        said = (await ask(shadows.judge_request(QUESTIONS[0]["messages"], a, b)["messages"]))["content"]
        return json.loads(said)["verdict"]

    assert await verdict("You can cancel it in the app.", "Sure! You can cancel it in the app.") == "SAME"
    assert await verdict(NOT_SURE, "You can cancel it in the app.") == "B"
    assert await verdict("You can cancel it in the app.", NOT_SURE) == "A"
