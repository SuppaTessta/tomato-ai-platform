"""End-to-end tests of the gateway's OpenAI-compatible API (milestone M1)."""

import json


def auth(key: str) -> dict:
    return {"Authorization": f"Bearer {key}"}


def parse_sse(text: str) -> list:
    """Turn an SSE body into a list of JSON events (and the final '[DONE]')."""
    events = []
    for line in text.splitlines():
        if line.startswith("data: "):
            data = line[6:]
            events.append(data if data == "[DONE]" else json.loads(data))
    return events


async def test_eval_hooks_create_team_and_list_providers(control):
    r = await control.post("/api/eval/team", json={"rpm": 5, "budget_inr": 100, "blocked_topics": ["politics"]})
    assert r.status_code == 200
    assert r.json()["api_key"].startswith("tmt_")

    r = await control.get("/api/eval/providers")
    assert r.status_code == 200
    assert set(r.json()["providers"]) == {"mock-a", "mock-b"}


async def test_eval_team_accepts_empty_body(control):
    r = await control.post("/api/eval/team")
    assert r.status_code == 200 and "api_key" in r.json()


async def test_rejects_missing_or_wrong_key(gateway):
    body = {"model": "auto", "messages": [{"role": "user", "content": "hi"}]}
    r = await gateway.post("/v1/chat/completions", json=body)
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "invalid_api_key"
    r = await gateway.post("/v1/chat/completions", json=body, headers=auth("tmt_wrong"))
    assert r.status_code == 401


async def test_rejects_empty_messages(gateway, api_key):
    r = await gateway.post("/v1/chat/completions", json={"model": "auto", "messages": []}, headers=auth(api_key))
    assert r.status_code == 400


async def test_non_streaming_chat(gateway, api_key):
    body = {"model": "auto", "messages": [{"role": "user", "content": "hello tomato"}]}
    r = await gateway.post("/v1/chat/completions", json=body, headers=auth(api_key))
    assert r.status_code == 200
    data = r.json()
    assert data["object"] == "chat.completion"
    assert "hello tomato" in data["choices"][0]["message"]["content"]
    assert data["usage"]["total_tokens"] > 0
    # "auto" with the default "cheapest" policy picks the cheaper mock.
    assert r.headers["x-tomato-provider"] == "mock-a"


async def test_pinned_model_goes_to_that_provider(gateway, api_key):
    body = {"model": "mock-b/mock-b-model", "messages": [{"role": "user", "content": "hi"}]}
    r = await gateway.post("/v1/chat/completions", json=body, headers=auth(api_key))
    assert r.status_code == 200
    assert r.headers["x-tomato-provider"] == "mock-b"


async def test_streaming_chat(gateway, api_key):
    body = {"model": "auto", "stream": True, "messages": [{"role": "user", "content": "stream please"}]}
    r = await gateway.post("/v1/chat/completions", json=body, headers=auth(api_key))
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    events = parse_sse(r.text)
    assert events[-1] == "[DONE]"
    chunks = events[:-1]
    assert chunks[0]["choices"][0]["delta"]["role"] == "assistant"
    text = "".join(c["choices"][0]["delta"].get("content") or "" for c in chunks if c["choices"])
    assert "stream please" in text
    # The client did not ask for usage, so no usage-only chunk is sent.
    assert all(c["choices"] for c in chunks)


async def test_streaming_usage_when_asked(gateway, api_key):
    body = {
        "model": "auto",
        "stream": True,
        "stream_options": {"include_usage": True},
        "messages": [{"role": "user", "content": "count me"}],
    }
    r = await gateway.post("/v1/chat/completions", json=body, headers=auth(api_key))
    chunks = parse_sse(r.text)[:-1]
    assert chunks[-1]["choices"] == [] and chunks[-1]["usage"]["total_tokens"] > 0


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "lookup_order",
            "description": "Find an order",
            "parameters": {"type": "object", "properties": {"query": {"type": "string"}}},
        },
    }
]


async def test_tool_calls_non_streaming(gateway, api_key):
    body = {"model": "auto", "tools": TOOLS, "messages": [{"role": "user", "content": "where is my order?"}]}
    r = await gateway.post("/v1/chat/completions", json=body, headers=auth(api_key))
    choice = r.json()["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    call = choice["message"]["tool_calls"][0]
    assert call["function"]["name"] == "lookup_order"
    assert json.loads(call["function"]["arguments"]) == {"query": "mock"}


async def test_tool_calls_streaming(gateway, api_key):
    body = {
        "model": "auto",
        "stream": True,
        "tools": TOOLS,
        "messages": [{"role": "user", "content": "where is my order?"}],
    }
    r = await gateway.post("/v1/chat/completions", json=body, headers=auth(api_key))
    chunks = [c for c in parse_sse(r.text)[:-1] if c["choices"]]
    args = "".join(
        tc["function"].get("arguments", "") for c in chunks for tc in c["choices"][0]["delta"].get("tool_calls", [])
    )
    assert json.loads(args) == {"query": "mock"}
    assert chunks[-1]["choices"][0]["finish_reason"] == "tool_calls"


async def test_models_list(gateway):
    r = await gateway.get("/v1/models")
    ids = [m["id"] for m in r.json()["data"]]
    assert "auto" in ids and "mock-a/mock-a-model" in ids
