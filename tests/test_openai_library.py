"""An app comes to us by changing one line: the address in OpenAI's own library. So this file asks through
that library, and behind the gateway are Claude and Gemini as they really answer (pretend network, no cost).

Gemini's part is copied from the real one, 25 Dec 2026. "OpenAI-compatible" it was only almost: before our
adapter tidied up, OpenAI's library crashed on its tool calls and put "assistantassistant" together."""

import json

import httpx
import openai
import pytest
from pydantic import BaseModel

from .test_adapters import (  # noqa: F401  (a fixture)
    real_adapters,
    sse,
)

QUESTION = [{"role": "user", "content": "Where is my order?"}]
TOOLS = [
    {
        "type": "function",
        "function": {"name": name, "description": "", "parameters": {"type": "object", "properties": {}}},
    }
    for name in ("get_order", "get_user")
]
SIGNED = {"extra_content": {"google": {"thought_signature": "abc"}}}
USAGE = {"prompt_tokens": 9, "completion_tokens": 4, "total_tokens": 13}
GEMINI_REFUSES = {
    "seed",
    "metadata",
    "store",
    "presence_penalty",
    "frequency_penalty",
    "logprobs",
    "logit_bias",
    "n",
    "unknown",
}


def gemini(request: httpx.Request) -> httpx.Response:
    """Answers like the real Gemini: two tool calls first, and a text once it has seen their results."""
    body = json.loads(request.content)
    wants_tools = "tools" in body and body["messages"][-1]["role"] != "tool"
    problem = next((f'Unknown name "{field}": Cannot find field.' for field in GEMINI_REFUSES & set(body)), "")
    if any(m.get("tool_calls") and "extra_content" not in m["tool_calls"][0] for m in body["messages"]):
        problem = "Function call is missing a thought_signature in functionCall parts."
    if {"max_tokens", "max_completion_tokens"} <= set(body):
        problem = "max_tokens and max_completion_tokens cannot both be set"
    if problem:
        return httpx.Response(400, json=[{"error": {"code": 400, "message": problem, "status": "INVALID_ARGUMENT"}}])
    calls = [
        {
            "id": f"call{i}",
            "type": "function",
            "function": {"name": t["function"]["name"], "arguments": "{}"},
            **(SIGNED if i == 0 else {}),
        }
        for i, t in enumerate(TOOLS)
    ]
    if not body.get("stream"):
        message = (
            {"role": "assistant", "tool_calls": calls}
            if wants_tools
            else {"role": "assistant", "content": "On its way.", **SIGNED}
        )
        return httpx.Response(
            200,
            json={
                "id": "xyz",
                "object": "chat.completion",
                "created": 1,
                "model": "gemini",
                "usage": USAGE,
                "choices": [{"index": 0, "finish_reason": "stop", "message": message}],
            },
        )
    pieces = (
        [{"tool_calls": [c]} for c in calls] if wants_tools else [{"content": "On its "}, {"content": "way.", **SIGNED}]
    )
    return sse(
        *(
            {
                "id": "xyz",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": "gemini",
                "usage": USAGE,
                "choices": [
                    {
                        "index": 0,
                        "delta": {"role": "assistant", **piece},
                        **({"finish_reason": "stop"} if piece is pieces[-1] else {}),
                    }
                ],
            }
            for piece in pieces
        ),
        done=True,
    )


def claude(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    last = body["messages"][-1]["content"][-1]
    if "tools" in body and last["type"] != "tool_result":
        blocks = [
            {"type": "tool_use", "id": f"toolu_{i}", "name": t["name"], "input": {}}
            for i, t in enumerate(body["tools"])
        ]
    else:
        blocks = [{"type": "text", "text": "On its way."}]
    reason = "tool_use" if blocks[0]["type"] == "tool_use" else "end_turn"
    if not body.get("stream"):
        return httpx.Response(
            200,
            json={
                "id": "msg_1",
                "stop_reason": reason,
                "content": blocks,
                "usage": {"input_tokens": 9, "output_tokens": 4},
            },
        )
    events: list[dict] = [{"type": "message_start", "message": {"usage": {"input_tokens": 9, "output_tokens": 1}}}]
    for i, b in enumerate(blocks):
        start = {**b, "text": ""} if b["type"] == "text" else {**b, "input": {}}
        delta = (
            {"type": "text_delta", "text": b["text"]}
            if b["type"] == "text"
            else {"type": "input_json_delta", "partial_json": "{}"}
        )
        events += [
            {"type": "content_block_start", "index": i, "content_block": start},
            {"type": "content_block_delta", "index": i, "delta": delta},
        ]
    return sse(
        *events,
        {"type": "message_delta", "delta": {"stop_reason": reason}, "usage": {"output_tokens": 4}},
        {"type": "message_stop"},
    )


@pytest.fixture
def client(gateway, api_key, real_adapters):  # noqa: F811
    real_adapters(anthropic=claude, gemini=gemini)
    return openai.AsyncOpenAI(api_key=api_key, base_url="http://gateway/v1", http_client=gateway, max_retries=0)


both = pytest.mark.parametrize("down", ["gemini", "anthropic"])


def shut(company: str) -> dict[str, str]:
    return {"X-Tomato-Chaos": f"fail-provider={company}"}


@both
async def test_an_answer(client, down):
    r = await client.chat.completions.create(model="auto", messages=QUESTION, extra_headers=shut(down))
    assert r.choices[0].message.content == "On its way." and r.usage.total_tokens == 13
    assert r.id.startswith("chatcmpl-") and r._request_id  # apps write this into their logs. With it, we find the trace


@both
async def test_a_stream(client, down):
    stream = await client.chat.completions.create(
        model="auto", messages=QUESTION, stream=True, extra_headers=shut(down)
    )
    chunks = [c async for c in stream]
    assert "".join(c.choices[0].delta.content or "" for c in chunks) == "On its way."
    assert [c.choices[0].delta.role for c in chunks if c.choices[0].delta.role] == [
        "assistant"
    ]  # once, not in every piece
    assert not any(c.usage for c in chunks) and len({c.id for c in chunks}) == 1


@both
async def test_a_stream_with_token_counts(client, down):
    stream = await client.chat.completions.create(
        model="auto", messages=QUESTION, stream=True, extra_headers=shut(down), stream_options={"include_usage": True}
    )
    *chunks, last = [c async for c in stream]
    assert last.choices == [] and last.usage.total_tokens == 13 and not any(c.usage for c in chunks)  # once, at the end


@pytest.mark.parametrize(
    "first, second",
    [("gemini", "gemini"), ("anthropic", "anthropic"), ("gemini", "anthropic"), ("anthropic", "gemini")],
)
@pytest.mark.parametrize("streaming", [False, True])
async def test_a_conversation_with_tools(client, first, second, streaming):
    """Also if the first company goes down in the middle of the conversation, and the other one goes on."""

    async def ask(messages, down):
        if streaming:
            async with client.chat.completions.stream(
                model="auto", messages=messages, tools=TOOLS, extra_headers=shut(down)
            ) as s:
                return (await s.get_final_completion()).choices[0]
        return (
            await client.chat.completions.create(model="auto", messages=messages, tools=TOOLS, extra_headers=shut(down))
        ).choices[0]

    choice = await ask(QUESTION, down=second)
    calls = choice.message.tool_calls
    assert choice.finish_reason == "tool_calls" and [c.function.name for c in calls] == ["get_order", "get_user"]
    results = [{"role": "tool", "tool_call_id": c.id, "content": "found"} for c in calls]
    answer = await ask([*QUESTION, choice.message.model_dump(exclude_none=True), *results], down=first)
    assert answer.message.content == "On its way." and answer.finish_reason == "stop"


@both
@pytest.mark.parametrize(
    "wish",
    [
        {"seed": 7},
        {"user": "u1"},
        {"metadata": {"a": "b"}},
        {"store": False},
        {"presence_penalty": 0.5},
        {"stop": ["\n\n"]},
        {"logprobs": True},
        {"max_completion_tokens": 50},
        {"service_tier": "auto"},
        {"extra_body": {"unknown": 1}},
    ],
    ids=str,
)
async def test_special_wishes_never_break_a_request(client, down, wish):
    r = await client.chat.completions.create(model="auto", messages=QUESTION, extra_headers=shut(down), **wish)
    assert r.choices[0].message.content == "On its way."


async def test_a_checked_answer_as_a_python_object(gateway, api_key):
    class Order(BaseModel):
        dish: str
        quantity: int

    client = openai.AsyncOpenAI(api_key=api_key, base_url="http://gateway/v1", http_client=gateway, max_retries=0)
    question = [{"role": "user", "content": '[mock-a:reply]Here you go: {"dish": "Biryani", "quantity": 2}[/reply]'}]
    r = await client.chat.completions.parse(model="auto", messages=question, response_format=Order)
    assert r.choices[0].message.parsed == Order(dish="Biryani", quantity=2)


async def test_the_menu(client):
    names = [m.id async for m in client.models.list()]
    assert names[0] == "auto" and "anthropic/claude-haiku-5-5" in names
    assert all([(await client.models.retrieve(name)).id == name for name in names])
    with pytest.raises(openai.NotFoundError) as e:
        await client.models.retrieve("gpt-9")
    assert e.value.code == "model_not_found"


async def test_errors_become_the_right_exceptions(client, gateway, control):
    with pytest.raises(openai.BadRequestError) as bad:
        await client.chat.completions.create(model="auto", messages=QUESTION, n=2)
    assert bad.value.param == "n"
    with pytest.raises(openai.AuthenticationError) as wrong_key:
        await client.with_options(api_key="tmt_wrong").chat.completions.create(model="auto", messages=QUESTION)
    assert wrong_key.value.code == "invalid_api_key"
    broke = (await control.post("/api/eval/team", json={"budget_inr": 0})).json()["api_key"]
    with pytest.raises(openai.RateLimitError) as no_money:
        await client.with_options(api_key=broke).chat.completions.create(model="auto", messages=QUESTION)
    # The library would send it again, two times. This header tells it that nothing will change until next month.
    assert no_money.value.code == "budget_exceeded" and no_money.value.response.headers["x-should-retry"] == "false"
