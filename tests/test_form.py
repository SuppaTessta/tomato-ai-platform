"""Requests that are filled in wrongly. Every one of them gets a 400 that names the field: none may crash
us, and none may look as if a provider had failed."""

import pytest

from tomato.gateway import form

from .test_gateway_basic import auth
from .test_resilience import chat

CALL = {"id": "c1", "type": "function", "function": {"name": "find", "arguments": "{}"}}
TOOL = {"type": "function", "function": {"name": "find"}}


@pytest.mark.parametrize(
    "field, bad, good",
    [
        ("model", [5, ["auto"]], ["auto", "gpt-4o", None]),
        ("stream", ["yes", 1], [True, False, None]),
        ("stream_options", ["x", True, []], [{}, {"include_usage": True}, None]),
        ("max_tokens", [0, -5, "100", 1.5, True], [1, 5000, None]),
        ("max_completion_tokens", [0, "100"], [1, None]),
        ("n", [2, 0, "1", True], [1, None]),
        ("temperature", [3, -0.1, "0", True, [0]], [0, 0.7, 2, None]),
        ("top_p", [1.1, "1"], [0, 1, 0.5]),
        ("stop", [5, [5], ["a"] * 5, {"a": 1}], ["END", ["a", "b"], [], None]),
        ("functions", [[{"name": "f"}]], [None]),
        ("function_call", ["auto"], [None]),
        ("tools", ["x", ["x"], [{"type": "function"}], [{"type": "function", "function": "x"}]], [[TOOL], [], None]),
        ("tool_choice", [5, ["auto"]], ["auto", {"type": "function", "function": {"name": "find"}}, None]),
        ("parallel_tool_calls", ["no", 0], [False, None]),
        ("reasoning_effort", [1, {}], ["low", "banana", None]),
    ],
)
def test_every_field_that_we_use_is_checked(field, bad, good):
    for value in good:
        form.check({"messages": [{"role": "user", "content": "hi"}], field: value})
    for value in bad:
        with pytest.raises(form.BadForm) as e:
            form.check({"messages": [{"role": "user", "content": "hi"}], field: value})
        assert e.value.field == field and f"'{field}'" in str(e.value)


@pytest.mark.parametrize(
    "message",
    [
        "hi",
        {"content": "x"},
        {"role": "robot", "content": "x"},
        {"role": "user"},
        {"role": "user", "content": None},
        {"role": "user", "content": 5},
        {"role": "user", "content": [{"text": "no type"}]},
        {"role": "user", "content": [{"type": "text"}]},
        {"role": "tool", "content": "42"},
        {"role": "assistant", "tool_calls": "x"},
        {"role": "assistant", "tool_calls": [{"id": "c1"}]},
        {"role": "assistant", "tool_calls": [{**CALL, "function": {"name": "f", "arguments": {"not": "a text"}}}]},
    ],
)
def test_bad_messages_are_named_by_their_place(message):
    with pytest.raises(form.BadForm) as e:
        form.check({"messages": [{"role": "user", "content": "hi"}, message]})
    assert e.value.field == "messages[1]"


def test_good_messages():
    form.check(
        {
            "messages": [
                {"role": "developer", "content": "Be kind."},
                {"role": "user", "content": [{"type": "text", "text": "hi"}, {"type": "image_url"}]},
                {"role": "assistant", "content": None, "tool_calls": [CALL]},
                {"role": "tool", "tool_call_id": "c1", "content": "42"},
                {"role": "assistant", "content": None},
            ]
        }
    )


@pytest.mark.parametrize(
    "raw", [b"", b"hello", b"[]", b"null", b'{"a": NaN}', b'{"a": "\\ud800"}', b"\xff", b"[" * 100_000]
)
def test_things_that_are_not_a_json_object(raw):
    with pytest.raises(form.BadForm):
        form.read_json(raw)


async def test_the_client_sees_which_field_is_wrong(gateway, api_key):
    r = await gateway.post("/v1/chat/completions", json=chat("hi", temperature="hot"), headers=auth(api_key))
    assert r.status_code == 400 and r.json()["error"] == {
        "message": "'temperature' must be a number from 0 to 2.",
        "type": "invalid_request_error",
        "param": "temperature",
        "code": None,
    }


async def test_a_wrong_field_of_one_team_shuts_no_provider_for_the_others(gateway, api_key):
    for _ in range(5):
        r = await gateway.post(
            "/v1/chat/completions", json=chat("hi", stream=True, stream_options="x"), headers=auth(api_key)
        )
        assert r.status_code == 400
    health = (await gateway.get("/v1/providers/health")).json()["providers"]
    assert {p["circuit"] for p in health} == {"closed"}


@pytest.mark.parametrize(
    "method, path, status",
    [("GET", "/v1/chat/completions", 405), ("POST", "/v1/embeddings", 404), ("GET", "/v1/x", 404)],
)
async def test_wrong_addresses_are_answered_like_everything_else(gateway, method, path, status):
    r = await gateway.request(method, path)
    assert (
        r.status_code == status and r.json()["error"]["code"] == "unknown_url" and path in r.json()["error"]["message"]
    )


async def test_our_own_mistakes_come_with_a_number(gateway, api_key, monkeypatch, caplog):
    from tomato.gateway import chat as chat_module

    monkeypatch.setattr(chat_module, "candidates", lambda *_: 1 / 0)
    r = await gateway.post("/v1/chat/completions", json=chat("hi"), headers=auth(api_key))
    assert r.status_code == 500 and r.json()["error"]["code"] == "internal_error"
    assert (
        "ZeroDivisionError" not in r.text and r.headers["x-tomato-trace-id"] in caplog.text
    )  # the details are in our log
