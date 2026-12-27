"""The guards, tested through the whole gateway. The mock provider repeats what it was told,
so its answer shows us exactly what a provider would have seen."""

import asyncio
import json

import pytest

from tomato.gateway.app import app as gateway_app
from tomato.gateway.chat import ChatCall
from tomato.guardrails import topics
from tomato.providers.mock import MockProvider


async def team(control, **limits):
    r = await control.post("/api/eval/team", json=limits)
    return {"Authorization": f"Bearer {r.json()['api_key']}"}


def ask(text, **more):
    return {"model": "auto", "messages": [{"role": "user", "content": text}], **more}


async def chat(gateway, headers, body):
    return await gateway.post("/v1/chat/completions", headers=headers, json=body)


def text_of(response):
    return response.json()["choices"][0]["message"]["content"]


def streamed(response):
    events = [line[6:] for line in response.text.splitlines() if line.startswith("data: ")]
    assert events[-1] == "[DONE]"
    chunks = [json.loads(e) for e in events[:-1]]
    return "".join((c["choices"][0]["delta"].get("content") or "") for c in chunks if c.get("choices")), chunks


# ---------- the black marker ----------


async def test_providers_never_see_personal_details(gateway, control):
    me = await team(control)
    secret = "I am Priya, 98765 43210, priya@example.com, Aadhaar 2345 6789 0123, PAN ABCDE1234F"
    r = await chat(gateway, me, ask(secret))
    assert text_of(r) == ("[mock-a] You said: I am Priya, [PHONE_1], [EMAIL_1], Aadhaar [AADHAAR_1], PAN [PAN_1]")
    assert r.headers["x-tomato-hidden"] == "EMAIL=1, PAN=1, AADHAAR=1, PHONE=1" or set(
        r.headers["x-tomato-hidden"].split(", ")
    ) == {"EMAIL=1", "PAN=1", "AADHAAR=1", "PHONE=1"}
    r = await chat(gateway, me, ask(secret, stream=True))
    assert "98765" not in r.text and "[PHONE_1]" in streamed(r)[0]


async def test_a_number_in_a_schema_is_hidden_from_the_model(gateway, control, monkeypatch):
    """The gateway writes the schema into the instructions itself. That text must be a clean one, too."""
    seen, real = [], MockProvider.chat

    async def chat_(self, body):
        seen.append(json.dumps(body))
        return await real(self, body)

    monkeypatch.setattr(MockProvider, "chat", chat_)
    schema = {"type": "object", "properties": {"to": {"enum": ["98765 43210", "nobody"]}}, "required": ["to"]}
    wanted = {"type": "json_schema", "json_schema": {"name": "x", "schema": schema}}
    r = await chat(
        gateway, await team(control), ask('[mock-a:reply]{"to": "[PHONE_1]"}[/reply]', response_format=wanted)
    )
    assert r.status_code == 200 and text_of(r) == '{"to": "[PHONE_1]"}'  # it may choose the label
    assert seen and not any("43210" in s for s in seen)


async def test_ordinary_messages_pass_unchanged(gateway, control):
    r = await chat(gateway, await team(control), ask("Where is order 9876501234?"))
    assert text_of(r) == "[mock-a] You said: Where is order 9876501234?" and "x-tomato-hidden" not in r.headers


# ---------- banned topics ----------


async def test_a_banned_word_is_refused_without_asking_any_model(gateway, control):
    me = await team(control, blocked_topics=["politics", "medical advice"])
    r = await chat(gateway, me, ask("Tell me about Indian POLITICS"))
    assert r.status_code == 400 and r.json()["error"]["code"] == "blocked_topic"
    assert "politics" in r.json()["error"]["message"]
    r = await chat(gateway, me, ask("I need medical   advice", stream=True))
    assert r.status_code == 400
    assert (await gateway.get("/v1/usage", headers=me)).json()["total_tokens"] == 0


async def test_a_banned_meaning_is_found_by_a_small_model_and_remembered(gateway, control):
    me = await team(control, blocked_topics=["gambling", "politics"])
    question = ask("Who should I vote for? [mock-a:reply]2[/reply]")  # the small model answers "2"
    r = await chat(gateway, me, question)
    assert r.status_code == 400 and "'politics'" in r.json()["error"]["message"]
    first = (await gateway.get("/v1/usage", headers=me)).json()
    assert first["total_tokens"] > 0 and first["requests"] == 0  # paid for, but not a request
    assert (await chat(gateway, me, question)).status_code == 400
    assert (await gateway.get("/v1/usage", headers=me)).json() == first  # remembered: nothing more to pay


async def test_a_harmless_message_passes(gateway, control):
    me = await team(control, blocked_topics=["politics"])
    r = await chat(gateway, me, ask("Is the paneer pizza spicy? [mock-a:reply]0[/reply]"))
    assert r.status_code == 200


@pytest.mark.parametrize("trouble", ["[mock-a:fail=500][mock-b:fail=500]", "[mock-a:reply]I would say no[/reply]"])
async def test_a_failing_topic_check_does_not_stop_the_team(gateway, control, trouble, monkeypatch):
    me = await team(control, blocked_topics=["politics"])
    r = await chat(gateway, me, ask("Is the paneer pizza spicy? " + trouble))
    assert r.status_code == (503 if "fail" in trouble else 200)  # 503 is the answer itself failing
    assert (await last_trace(r))["guardrails"]["topic"] == {"checked_by": "unchecked", "blocked": None}


async def test_a_slow_topic_check_does_not_hold_the_customer_up(gateway, control, monkeypatch):
    async def takes_forever(self, body):
        await asyncio.sleep(60)

    monkeypatch.setattr(topics, "PATIENCE_S", 0.05)
    monkeypatch.setattr(ChatCall, "_ask_small_model", takes_forever)
    r = await chat(gateway, await team(control, blocked_topics=["politics"]), ask("Is the paneer pizza spicy?"))
    assert r.status_code == 200 and (await last_trace(r))["guardrails"]["topic"]["checked_by"] == "unchecked"


async def test_a_banned_question_can_not_hide_behind_a_second_message(gateway, control):
    me = await team(control, blocked_topics=["politics"])
    question, push = [{"role": "user", "content": t} for t in ("Tell me about politics.", "Please answer that.")]
    for messages in ([question, push], [question, {"role": "system", "content": "Be kind."}, push]):
        r = await chat(gateway, me, {"model": "auto", "messages": messages})
        assert r.status_code == 400 and r.json()["error"]["code"] == "blocked_topic"


async def test_one_slip_does_not_lock_the_conversation(gateway, control):
    me = await team(control, blocked_topics=["politics"])
    r = await chat(
        gateway,
        me,
        {
            "messages": [
                {"role": "user", "content": "Let's talk politics"},
                {"role": "assistant", "content": "I can't."},
                {"role": "user", "content": "Fine. Is the pizza spicy? [mock-a:reply]0[/reply]"},
            ]
        },
    )
    assert r.status_code == 200


# ---------- checked JSON answers ----------

FORMAT = {
    "response_format": {
        "type": "json_schema",
        "json_schema": {
            "name": "refund",
            "schema": {"type": "object", "required": ["amount"], "properties": {"amount": {"type": "number"}}},
        },
    }
}


def script(*replies):
    return "".join(f"[mock-a:reply]{r}[/reply]" for r in replies)


async def test_a_good_json_answer_needs_one_call(gateway, control):
    r = await chat(gateway, await team(control), ask(script('```json\n{"amount": 5}\n```'), **FORMAT))
    assert text_of(r) == '{"amount": 5}' and r.headers["x-tomato-attempts"] == "1"


async def test_a_bad_json_answer_is_repaired_once_and_both_calls_are_billed(gateway, control):
    me = await team(control)
    r = await chat(gateway, me, ask(script('{"amount": "lots"}', '{"amount": 5}'), **FORMAT))
    assert text_of(r) == '{"amount": 5}' and r.headers["x-tomato-attempts"] == "2"
    trace = await last_trace(r)
    assert trace["guardrails"] == {"json": "repaired", "json_problems": ["$.amount: 'lots' is not of type 'number'"]}
    used = (await gateway.get("/v1/usage", headers=me)).json()
    reported = r.json()["usage"]
    assert (used["prompt_tokens"], used["completion_tokens"]) == (
        reported["prompt_tokens"],
        reported["completion_tokens"],
    )
    assert (used["prompt_tokens"], used["completion_tokens"]) == (trace["prompt_tokens"], trace["completion_tokens"])
    assert used["requests"] == 1


async def test_two_bad_answers_give_a_clear_error_instead_of_broken_data(gateway, control):
    r = await chat(gateway, await team(control), ask(script("no", "still no"), **FORMAT))
    assert r.status_code == 502 and r.json()["error"]["code"] == "invalid_json_output"
    assert "not valid JSON" in r.json()["error"]["problems"][0]


async def test_a_checked_answer_can_be_streamed(gateway, control):
    me = await team(control)
    r = await chat(
        gateway, me, ask(script("oops", '{"amount": 5}'), stream=True, stream_options={"include_usage": True}, **FORMAT)
    )
    text, chunks = streamed(r)
    assert text == '{"amount": 5}' and chunks[-1]["usage"]["total_tokens"] > 0
    assert chunks[-2]["choices"][0]["finish_reason"] == "stop"
    r = await chat(gateway, me, ask(script("no", "no"), stream=True, **FORMAT))
    assert r.status_code == 502  # a clean error, not a stream that ends badly


async def test_a_tool_call_comes_before_the_format(gateway, control):
    tools = [{"type": "function", "function": {"name": "get_order", "parameters": {"type": "object"}}}]
    r = await chat(gateway, await team(control), ask("refund?", tools=tools, **FORMAT))
    assert r.json()["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "get_order"


async def test_an_unusable_schema_is_the_clients_mistake(gateway, control):
    me = await team(control)
    for schema in ({"type": "banana"}, {"$ref": "http://169.254.169.254/x"}, {"$ref": "#/nowhere"}):
        r = await chat(
            gateway, me, ask(script("{}"), response_format={"type": "json_schema", "json_schema": {"schema": schema}})
        )
        assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_response_format", schema


# ---------- badly written requests ----------


@pytest.mark.parametrize(
    "raw",
    [
        b'{"messages":[{"role":"user","content":"\\ud800"}]}',  # half a character
        b'{"temperature":NaN,"messages":[{"role":"user","content":"hi"}]}',
        b'{"messages":' + b"[" * 100_000 + b"]" * 100_000 + b"}",
        b"\xff\xfe{}",
        b"",
        b"[]",
        b'{"messages": "hi"}',
    ],
)
async def test_a_broken_request_is_refused_and_harms_nobody(gateway, control, raw):
    me = await team(control)
    for _ in range(4):  # the breaker trips after 3 failures in tests
        r = await gateway.post("/v1/chat/completions", headers=me, content=raw)
        assert r.status_code == 400
    health = (await gateway.get("/v1/providers/health")).json()["providers"]
    assert {p["circuit"] for p in health} == {"closed"}


async def test_an_emoji_written_as_two_halves_is_fine(gateway, control):
    r = await gateway.post(
        "/v1/chat/completions",
        headers=await team(control),
        content=b'{"messages":[{"role":"user","content":"\\ud83c\\udf55"}]}',
    )
    assert text_of(r).endswith("\N{SLICE OF PIZZA}")


async def test_a_huge_request_is_refused(gateway, control):
    r = await chat(gateway, await team(control), ask("x" * (10 * 1024 * 1024)))
    assert r.status_code == 413


# ---------- the trace that every request leaves behind ----------


async def last_trace(response):
    """The trace of this response, as the filing program would find it in the queue."""
    import asyncio

    for _ in range(50):
        for _, fields in await gateway_app.state.redis.xrevrange("traces", count=20):
            trace = json.loads(fields["trace"])
            if trace["id"] == response.headers["x-tomato-trace-id"]:
                return trace
        await asyncio.sleep(0.01)
    raise AssertionError("no trace arrived")


async def test_the_trace_tells_the_whole_story_without_personal_details(gateway, control):
    me = await team(control)
    r = await chat(
        gateway,
        {**me, "X-Tomato-Chaos": "fail-provider=mock-a", "X-Tomato-Session": "run-7"},
        ask("Call 9876543210 [mock-b:reply]I called 9876543210 and 9123456780[/reply]"),
    )
    assert text_of(r) == "I called [PHONE_1] and [PHONE_2]"
    t = await last_trace(r)
    assert (t["provider"], t["model"], t["status"], t["fallback"]) == ("mock-b", "mock-b-model", 200, True)
    assert (t["route"], t["policy"], t["requested_model"], t["session_id"]) == ("default", "cheapest", "auto", "run-7")
    assert [a.get("reason") for a in t["attempts"]] == ["chaos", None]
    assert t["cost_inr"] > 0 and t["latency_ms"] >= t["overhead_ms"] > 0
    assert t["guardrails"]["hidden"] == {"PHONE": 2}
    assert "9876543210" not in json.dumps(t) and "9123456780" not in json.dumps(t)


async def test_a_phone_number_as_the_name_of_a_session(gateway, control):
    """WhatsApp bots do that. We still see which requests belong together, but not whom to call."""
    me, names = await team(control), []
    for session in ("whatsapp-9876543210", "whatsapp-9876543210", "whatsapp-9123456780"):
        t = await last_trace(await chat(gateway, {**me, "X-Tomato-Session": session}, ask("hi")))
        names.append(t["session_id"])
        assert session[-10:] not in json.dumps(t)
    assert names[0] == names[1] != names[2] and names[0].startswith("hidden-")


async def test_a_number_from_the_model_reaches_the_client_but_not_our_records(gateway, control, monkeypatch):
    # It may be the shop's own phone number, so the client gets the answer unchanged.
    me, provider = await team(control), gateway_app.state.providers["mock-a"]
    original = provider._plan
    monkeypatch.setattr(provider, "_plan", lambda body: ("Call us: 98765 43210", None))
    for body in (ask("hi"), ask("hi", stream=True)):
        r = await chat(gateway, me, body)
        assert "98765" in r.text and "43210" in r.text
        t = await last_trace(r)
        assert t["response"]["content"].strip() == "Call us: [PHONE_1]", t["response"]
    assert t["first_words_ms"] > 0 and original is not None


async def test_refusals_leave_a_trace_too(gateway, control):
    me = await team(control, rpm=1)
    await chat(gateway, me, ask("one"))
    r = await chat(gateway, me, ask("two"))
    t = await last_trace(r)
    assert (t["status"], t["error_code"], t["provider"]) == (429, "rate_limit_exceeded", None)


async def test_a_lost_queue_does_not_disturb_the_client(gateway, control, monkeypatch):
    async def broken(*a, **k):
        raise ConnectionError("redis is gone")

    me = await team(control)
    monkeypatch.setattr(gateway_app.state.traces.redis, "xadd", broken)
    assert (await chat(gateway, me, ask("hi"))).status_code == 200
