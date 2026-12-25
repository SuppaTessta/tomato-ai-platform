"""Unit tests for the OpenAI <-> Anthropic translation (no network needed)."""

import json

from tomato.providers.anthropic import StreamTranslator, to_anthropic_request
from tomato.providers.pieces import ReplyCollector


def test_request_moves_system_and_converts_tools():
    body = {
        "model": "claude-x",
        "messages": [
            {"role": "system", "content": "Be brief."},
            {"role": "user", "content": "Refund order 42"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": "call_1", "type": "function", "function": {"name": "get_order", "arguments": '{"id": 42}'}}
                ],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": '{"status": "delivered"}'},
        ],
        "tools": [
            {"type": "function", "function": {"name": "get_order", "parameters": {"type": "object", "properties": {}}}}
        ],
        "tool_choice": "required",
    }
    req = to_anthropic_request(body)
    assert req["system"] == "Be brief."
    assert req["max_tokens"] == 4096
    assert [m["role"] for m in req["messages"]] == ["user", "assistant", "user"]
    assert req["messages"][1]["content"][0] == {
        "type": "tool_use",
        "id": "call_1",
        "name": "get_order",
        "input": {"id": 42},
    }
    assert req["messages"][2]["content"][0]["type"] == "tool_result"
    assert req["tools"][0]["input_schema"] == {"type": "object", "properties": {}}
    assert req["tool_choice"] == {"type": "any"}


def test_consecutive_tool_results_merge_into_one_user_message():
    body = {
        "model": "m",
        "messages": [
            {"role": "user", "content": "go"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": "a", "type": "function", "function": {"name": "f", "arguments": "{}"}},
                    {"id": "b", "type": "function", "function": {"name": "g", "arguments": "{}"}},
                ],
            },
            {"role": "tool", "tool_call_id": "a", "content": "1"},
            {"role": "tool", "tool_call_id": "b", "content": "2"},
        ],
    }
    req = to_anthropic_request(body)
    assert len(req["messages"]) == 3
    assert len(req["messages"][2]["content"]) == 2


def test_a_tool_without_arguments_gets_empty_ones():
    """Claude then sends no arguments at all. OpenAI's way is "{}", and apps read it as JSON."""
    t, whole = StreamTranslator("claude-x"), ReplyCollector()
    block = {"type": "tool_use", "id": "toolu_1", "name": "list_orders", "input": {}}
    for event in [
        {"type": "message_start", "message": {"usage": {"input_tokens": 100, "output_tokens": 1}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Checking."}},
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1, "content_block": block},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": ""}},
        {"type": "content_block_stop", "index": 1},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 20}},
        {"type": "message_stop"},
    ]:
        for chunk in t.handle(event):
            whole.add(chunk)
    out = whole.whole()
    call = {"id": "toolu_1", "type": "function", "function": {"name": "list_orders", "arguments": "{}"}}
    message = {"role": "assistant", "content": "Checking.", "tool_calls": [call]}
    assert out["choices"] == [{"index": 0, "message": message, "finish_reason": "tool_calls"}]
    assert out["usage"] == {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}
    assert out["object"] == "chat.completion" and out["model"] == "claude-x"


def test_stream_translation_text_and_tool_and_usage():
    # Event sequence copied from the shape of Anthropic's own SDK test fixture.
    events = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 377, "output_tokens": 1}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "ping"},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hi"}},
        {"type": "content_block_stop", "index": 0},
        {
            "type": "content_block_start",
            "index": 1,
            "content_block": {"type": "tool_use", "id": "toolu_1", "name": "get_weather", "input": {}},
        },
        {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": '{"loc'}},
        {
            "type": "content_block_delta",
            "index": 1,
            "delta": {"type": "input_json_delta", "partial_json": '": "Paris"}'},
        },
        {"type": "content_block_stop", "index": 1},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 65}},
        {"type": "message_stop"},
    ]
    t = StreamTranslator("claude-x")
    chunks = [c for e in events for c in t.handle(e)]
    assert chunks[0]["choices"][0]["delta"]["role"] == "assistant"
    text = "".join(c["choices"][0]["delta"].get("content") or "" for c in chunks if c["choices"])
    assert text == "Hi"
    args = "".join(
        tc["function"].get("arguments", "")
        for c in chunks
        if c["choices"]
        for tc in c["choices"][0]["delta"].get("tool_calls", [])
    )
    assert json.loads(args) == {"loc": "Paris"}
    assert chunks[-2]["choices"][0]["finish_reason"] == "tool_calls"
    assert chunks[-1]["usage"] == {"prompt_tokens": 377, "completion_tokens": 65, "total_tokens": 442}


def test_a_model_that_cant_be_forced_to_use_a_tool_is_asked_in_words():
    body = {
        "messages": [{"role": "system", "content": "Be brief."}, {"role": "user", "content": "Refund me"}],
        "tools": [{"type": "function", "function": {"name": "refund"}}],
        "tool_choice": {"type": "function", "function": {"name": "refund"}},
    }
    haiku = to_anthropic_request({**body, "model": "claude-haiku-5-5"})
    assert haiku["tool_choice"] == {"type": "tool", "name": "refund"} and haiku["system"] == "Be brief."
    sonnet = to_anthropic_request({**body, "model": "claude-sonnet-5-6"})
    assert sonnet["tool_choice"] == {"type": "auto"}
    assert sonnet["system"] == "Be brief.\n\nYour next answer must be a call of the tool 'refund'."
    anyone = to_anthropic_request({**body, "model": "claude-sonnet-5-6", "tool_choice": "required"})
    assert "one of the tools" in anyone["system"]


def test_one_tool_at_a_time_if_the_app_asks_for_it():
    tool = {"type": "function", "function": {"name": "find"}}
    body = {
        "model": "m",
        "messages": [{"role": "user", "content": "go"}],
        "tools": [tool],
        "parallel_tool_calls": False,
    }
    assert to_anthropic_request(body)["tool_choice"] == {"type": "auto", "disable_parallel_tool_use": True}
    assert to_anthropic_request({**body, "tool_choice": "required"})["tool_choice"] == {
        "type": "any",
        "disable_parallel_tool_use": True,
    }
    assert to_anthropic_request({**body, "tool_choice": "none"})["tool_choice"] == {"type": "none"}


def test_claude_refuses_blank_stop_words():
    body = {"model": "m", "messages": [{"role": "user", "content": "go"}]}
    assert to_anthropic_request({**body, "stop": ["\n\n", "END"]})["stop_sequences"] == ["END"]
    assert to_anthropic_request({**body, "stop": "END"})["stop_sequences"] == ["END"]
    assert "stop_sequences" not in to_anthropic_request({**body, "stop": "\n"})
