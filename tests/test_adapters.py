"""The real Gemini / Anthropic / OpenRouter adapters, against a fake network.

httpx.MockTransport catches each outgoing request, so we can check exactly what we
WOULD send and answer the way the provider's documentation says it answers.
No internet, no keys, no cost.
"""

import asyncio
import dataclasses
import inspect
import json
import time

import httpx
import pytest

from tomato.catalog import CATALOG
from tomato.config import ProviderConfig
from tomato.gateway.app import app as gateway_app
from tomato.gateway.executor import Executor
from tomato.gateway.lookout import Lookout
from tomato.gateway.routing import Target
from tomato.providers import ADAPTERS, ProviderError

from .test_gateway_basic import auth, parse_sse
from .test_resilience import chat

KINDS = {"anthropic": "anthropic", "gemini": "openai_compat", "openrouter": "openai_compat"}


def make_provider(name: str, answer):
    """A real adapter whose network calls go to `answer(request)`. Requests are kept in
    provider.sent so a test can look at them."""
    provider = ADAPTERS[KINDS[name]](
        ProviderConfig(name, KINDS[name], f"https://{name}.test/api", "secret-key", CATALOG[name])
    )
    provider.sent = []

    async def handler(request: httpx.Request) -> httpx.Response:
        provider.sent.append(json.loads(request.content))
        provider.last_request = request
        reply = answer(request)
        return in_pieces(await reply if inspect.isawaitable(reply) else reply)

    provider.client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url=provider.client.base_url, headers=provider.client.headers
    )
    return provider


def sse(*events: dict, done: bool = False) -> httpx.Response:
    text = "".join(f"event: {e.get('type', 'x')}\ndata: {json.dumps(e)}\n\n" for e in events)
    return httpx.Response(
        200, text=text + ("data: [DONE]\n\n" if done else ""), headers={"content-type": "text/event-stream"}
    )


def in_pieces(reply: httpx.Response) -> httpx.Response:
    """We always ask for a stream. So a test may write down a whole answer, and the pretend company sends it in
    pieces, as the real one would. Errors stay as they are."""
    if reply.status_code != 200 or "json" not in reply.headers.get("content-type", ""):
        return reply
    a = reply.json()
    if "stop_reason" in a:  # Claude
        begin = {"type": "message_start", "message": {"id": a["id"], "usage": {**a["usage"], "output_tokens": 1}}}
        events = [begin]
        for i, block in enumerate(a["content"]):
            if block["type"] == "tool_use":
                delta = {
                    "type": "input_json_delta",
                    "partial_json": json.dumps(block["input"]) if block["input"] else "",
                }
            else:
                delta = {"type": f"{block['type']}_delta", block["type"]: block[block["type"]]}
            events += [
                {"type": "content_block_start", "index": i, "content_block": {**block, "input": {}}},
                {"type": "content_block_delta", "index": i, "delta": delta},
                {"type": "content_block_stop", "index": i},
            ]
        end = {"type": "message_delta", "delta": {"stop_reason": a["stop_reason"]}, "usage": a["usage"]}
        return sse(*events, end, {"type": "message_stop"})
    if "choices" not in a:
        return sse(a)
    head = {k: v for k, v in a.items() if k not in ("choices", "usage", "object")}
    pieces = []
    for choice in a["choices"]:
        delta = {k: v for k, v in choice["message"].items() if v is not None}
        pieces += [
            {**head, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
            {**head, "choices": [{"index": 0, "delta": {}, "finish_reason": choice["finish_reason"]}]},
        ]
    return sse(*pieces, {**head, "choices": [], "usage": a.get("usage")}, done=True)


def claude_reply(_request) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "msg_1",
            "stop_reason": "end_turn",
            "content": [
                {"type": "thinking", "thinking": "", "signature": "abc"},
                {"type": "text", "text": "Hello from Claude"},
            ],
            "usage": {"input_tokens": 12, "output_tokens": 5},
        },
    )


def openai_reply(text: str, usage: dict):
    return lambda _request: httpx.Response(
        200,
        json={
            "id": "x",
            "object": "chat.completion",
            "model": "m",
            "usage": usage,
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": text}}],
        },
    )


HI = [{"role": "user", "content": "hi"}]


# ---------- Anthropic ----------


async def test_claude_never_receives_settings_it_refuses():
    p = make_provider("anthropic", claude_reply)
    out = await p.chat({"model": "claude-haiku-5-5", "messages": HI, "temperature": 0, "top_p": 0.9, "max_tokens": 50})
    sent = p.sent[0]
    assert "temperature" not in sent and "top_p" not in sent
    assert sent["thinking"] == {"type": "disabled"} and sent["max_tokens"] == 50
    assert p.last_request.headers["x-api-key"] == "secret-key"
    assert str(p.last_request.url) == "https://anthropic.test/api/v1/messages"
    # The hidden "thinking" block is not mistaken for the answer.
    assert out["choices"][0]["message"]["content"] == "Hello from Claude"


async def test_model_that_always_thinks_gets_extra_room():
    # Hidden notes count towards max_tokens. Without extra room, a limit of 50 could be
    # used up by the notes and the answer would come back empty.
    p = make_provider("anthropic", claude_reply)
    await p.chat({"model": "claude-sonnet-5-6", "messages": HI, "max_tokens": 50})
    assert "thinking" not in p.sent[0]  # it refuses "disabled"
    assert p.sent[0]["output_config"] == {"effort": "medium"}
    assert p.sent[0]["max_tokens"] == 8050


async def test_client_can_ask_claude_to_think():
    p = make_provider("anthropic", claude_reply)
    await p.chat({"model": "claude-haiku-5-5", "messages": HI, "reasoning_effort": "high"})
    assert p.sent[0]["output_config"] == {"effort": "high"} and "thinking" not in p.sent[0]


async def test_conversation_always_ends_with_a_user_message():
    p = make_provider("anthropic", claude_reply)
    await p.chat({"model": "claude-haiku-5-5", "messages": [*HI, {"role": "assistant", "content": "Once upon a"}]})
    assert p.sent[0]["messages"][-1]["role"] == "user"


@pytest.mark.parametrize(
    "messages",
    [
        [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "http://x/y.png"}}]}],
        [*HI, {"role": "tool", "content": "no tool_call_id"}],
        ["not a message at all"],
    ],
)
async def test_untranslatable_request_is_a_400_and_never_leaves_the_building(messages):
    p = make_provider("anthropic", claude_reply)
    with pytest.raises(ProviderError) as e:
        await p.chat({"model": "claude-haiku-5-5", "messages": messages})
    assert e.value.status == 400 and not e.value.counts_against_provider
    assert p.sent == []


async def test_claude_stream_hides_thinking():
    p = make_provider(
        "anthropic",
        lambda _r: sse(
            {"type": "message_start", "message": {"usage": {"input_tokens": 9, "output_tokens": 1}}},
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "thinking", "thinking": "", "signature": ""},
            },
            {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "abc"}},
            {"type": "content_block_stop", "index": 0},
            {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "Hi!"}},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 40}},
            {"type": "message_stop"},
        ),
    )
    chunks = [c async for c in p.stream({"model": "claude-haiku-5-5", "messages": HI})]
    text = "".join(c["choices"][0]["delta"].get("content") or "" for c in chunks if c["choices"])
    assert text == "Hi!" and p.sent[0]["stream"] is True
    assert chunks[-1]["usage"]["completion_tokens"] == 40  # thinking is billed, so it's counted


async def test_our_own_account_problems_are_not_blamed_on_the_client():
    p = make_provider(
        "anthropic",
        lambda _r: httpx.Response(
            400, json={"error": {"message": "Your credit balance is too low to access the Anthropic API."}}
        ),
    )
    with pytest.raises(ProviderError) as e:
        await p.chat({"model": "claude-haiku-5-5", "messages": HI})
    assert not e.value.is_client_error and e.value.counts_against_provider


# ---------- Gemini and OpenRouter ----------


async def test_gemini_hidden_thinking_is_counted():
    # Numbers from a real report: 15 in, 18 visible, 175 in total, so 142 hidden.
    p = make_provider("gemini", openai_reply("ok", {"prompt_tokens": 15, "completion_tokens": 18, "total_tokens": 175}))
    out = await p.chat({"model": "gemini-3.5-flash-lite", "messages": HI, "max_tokens": 50, "temperature": 0})
    assert out["usage"]["completion_tokens"] == 160
    assert out["usage"]["completion_tokens_details"] == {"reasoning_tokens": 142}
    assert p.sent[0]["reasoning_effort"] == "minimal"  # the least this model can do
    assert p.sent[0]["max_tokens"] == 1050 and p.sent[0]["temperature"] == 0


async def test_gemini_is_not_asked_for_a_level_it_refuses():
    p = make_provider("gemini", openai_reply("ok", {}))
    await p.chat({"model": "gemini-3.5-flash-lite", "messages": HI, "reasoning_effort": "none"})
    assert p.sent[0]["reasoning_effort"] == "minimal"


async def test_openrouter_has_its_own_name_for_thinking():
    p = make_provider("openrouter", openai_reply("ok", {}))
    await p.chat({"model": "openrouter/free", "messages": HI})
    assert p.sent[0]["reasoning"] == {"effort": "low"}
    assert "reasoning_effort" not in p.sent[0]


async def test_error_hidden_inside_a_200_reply_is_noticed():
    p = make_provider(
        "openrouter", lambda _r: httpx.Response(200, json={"error": {"code": 502, "message": "upstream is down"}})
    )
    with pytest.raises(ProviderError) as e:
        await p.chat({"model": "openrouter/free", "messages": HI})
    assert e.value.status == 502


# ---------- everything together, through the gateway ----------


@pytest.fixture
def real_adapters(gateway):
    """Swap the gateway's mock providers for real adapters on the fake network."""

    def install(**answers):
        gateway_app.state.providers = {n: make_provider(n, a) for n, a in answers.items()}
        gateway_app.state.lookout = Lookout(gateway_app.state.redis, gateway_app.state.providers)
        return gateway_app.state.providers

    return install  # the next test starts the gateway anew, with its mocks


GEMINI_OK = openai_reply("Hello from Gemini", {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8})


async def test_auto_uses_the_cheapest_and_chaos_moves_on(gateway, api_key, real_adapters):
    real_adapters(gemini=GEMINI_OK, anthropic=claude_reply)
    body = chat("hi", temperature=0, max_tokens=20)
    r = await gateway.post("/v1/chat/completions", json=body, headers=auth(api_key))
    assert r.headers["x-tomato-model"] == "claude-haiku-5-5"
    r = await gateway.post(
        "/v1/chat/completions", json=body, headers={**auth(api_key), "X-Tomato-Chaos": "fail-provider=anthropic"}
    )
    assert r.status_code == 200 and r.headers["x-tomato-model"] == "gemini-3.1-flash-lite"


def writes(*words: str, pause_s: float, then: float = 0):
    """Claude writes an answer, one word after the other. `then`: how long it sleeps after the last one."""

    async def pieces():
        yield b'data: {"type": "message_start", "message": {"usage": {"input_tokens": 5}}}\n\n'
        for word in words:
            await asyncio.sleep(pause_s)
            delta = {"type": "text_delta", "text": word}
            yield f"data: {json.dumps({'type': 'content_block_delta', 'index': 0, 'delta': delta})}\n\n".encode()
        await asyncio.sleep(then)
        yield b'data: {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 9}}\n\n'
        yield b'data: {"type": "message_stop"}\n\n'

    return lambda _request: httpx.Response(200, content=pieces(), headers={"content-type": "text/event-stream"})


@pytest.mark.parametrize(
    ("claude", "who", "why"),
    [
        (writes(pause_s=0, then=30), "gemini", "no words within 0.2s"),
        (writes(*["One", "word", "after", "the", "other", "takes", "time"], pause_s=0.08), "anthropic", None),
        (writes(*["on and "] * 40, pause_s=0.08), "gemini", "no whole answer within 0.9s"),
    ],
    ids=["hangs", "writes slowly", "never comes to an end"],
)
async def test_a_company_that_hangs_is_not_one_that_writes_slowly(real_adapters, claude, who, why):
    """Found on the live server on 25 Dec 2026: Gemini said nothing at all, and the customer waited for 60 seconds
    until the next company was asked. A customer who wants no stream must not wait longer than one who does."""
    real_adapters(
        anthropic=claude, gemini=openai_reply("Hello from Gemini", {"prompt_tokens": 5, "completion_tokens": 3})
    )
    s = gateway_app.state
    s.settings = dataclasses.replace(s.settings, first_chunk_timeout_s=0.2, provider_timeout_s=0.9)
    models = [Target(p, p.config.models[0].name) for p in s.providers.values()]
    started = time.monotonic()
    target, answer, attempts = await Executor(s).chat(models, set(), {"messages": HI})
    assert target.provider.name == who and time.monotonic() - started < 2
    assert [a.error for a in attempts if not a.ok] == ([f"[anthropic] {why}"] if why else [])
    assert why or answer["choices"][0]["message"]["content"] == "Onewordaftertheothertakestime"


@pytest.mark.parametrize("stream", [False, True])
async def test_a_silent_model_does_not_speak_for_its_company(gateway, api_key, real_adapters, stream):
    """The same evening: gemini-3.1-flash-lite said nothing in one of six cases, and gemini-3.5-flash-lite answered
    every time. The spare company behind them allows only 50 questions a day."""

    async def gemini(request):
        if json.loads(request.content)["model"] == "gemini-3.1-flash-lite":
            await asyncio.sleep(30)
        return GEMINI_OK(request)

    real_adapters(anthropic=claude_reply, gemini=gemini, openrouter=GEMINI_OK)
    s = gateway_app.state
    s.settings = dataclasses.replace(s.settings, first_chunk_timeout_s=0.2)
    drill = {**auth(api_key), "X-Tomato-Chaos": "fail-provider=anthropic"}
    r = await gateway.post("/v1/chat/completions", json=chat("hi", stream=stream), headers=drill)
    assert r.status_code == 200 and r.headers["x-tomato-model"] == "gemini-3.5-flash-lite"


async def test_stream_that_dies_before_its_first_word_falls_back(gateway, api_key, real_adapters):
    # Anthropic says "I'm starting" and THEN "overloaded". The client has seen nothing
    # yet, so it should simply get Gemini's answer.
    providers = real_adapters(
        anthropic=lambda _r: sse(
            {"type": "message_start", "message": {"usage": {"input_tokens": 9}}},
            {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}},
        ),
        gemini=lambda _r: sse(
            {"choices": [{"index": 0, "delta": {"role": "assistant", "content": "Hello"}}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            {"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6}},
            done=True,
        ),
    )
    r = await gateway.post("/v1/chat/completions", json=chat("hi", stream=True), headers=auth(api_key))
    assert r.status_code == 200 and r.headers["x-tomato-provider"] == "gemini"
    assert "Hello" in r.text and "error" not in r.text
    assert len(providers["anthropic"].sent) == 2  # it did get one retry


async def test_stream_that_dies_half_way_says_so(gateway, api_key, real_adapters):
    real_adapters(
        anthropic=lambda _r: sse(
            {"type": "message_start", "message": {"usage": {"input_tokens": 9}}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Half an ans"}},
            {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}},
        )
    )
    r = await gateway.post("/v1/chat/completions", json=chat("hi", stream=True), headers=auth(api_key))
    events = parse_sse(r.text)
    assert "Half an ans" in r.text and "error" in events[-2] and events[-1] == "[DONE]"


async def test_picture_goes_to_a_provider_that_can_see(gateway, api_key, real_adapters):
    providers = real_adapters(anthropic=claude_reply, gemini=GEMINI_OK)
    body = {
        "model": "auto",
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "what is this?"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
                ],
            }
        ],
    }
    r = await gateway.post("/v1/chat/completions", json=body, headers=auth(api_key))
    assert r.status_code == 200 and r.headers["x-tomato-provider"] == "gemini"
    assert providers["anthropic"].sent == []


@pytest.mark.parametrize("bad", [0, -5, "100", 1.5, True])
async def test_nonsense_max_tokens_is_refused_clearly(gateway, api_key, bad):
    r = await gateway.post("/v1/chat/completions", json=chat("hi", max_tokens=bad), headers=auth(api_key))
    assert r.status_code == 400 and "max_tokens" in r.json()["error"]["message"]
