"""The form checker on its own (no gateway, no model)."""

import time

import pytest

from tomato.guardrails.structured import BadFormat, OutputFormat, find_json

REFUND = {
    "type": "object",
    "additionalProperties": False,
    "required": ["amount", "reason"],
    "properties": {"amount": {"type": "number", "minimum": 0}, "reason": {"enum": ["late", "cold", "wrong"]}},
}


def fmt(schema=REFUND):
    return OutputFormat.from_request(
        {"response_format": {"type": "json_schema", "json_schema": {"name": "refund", "schema": schema}}}
    )


@pytest.mark.parametrize(
    "reply",
    [
        '{"amount": 240, "reason": "cold"}',
        '  {"amount": 240, "reason": "cold"}\n',
        '```json\n{"amount": 240, "reason": "cold"}\n```',
        'Here you go:\n{"amount": 240, "reason": "cold"}\nAnything else?',
    ],
)
def test_good_answers_come_out_as_clean_json(reply):
    text, problems = fmt().check(reply)
    assert problems == [] and text == '{"amount": 240, "reason": "cold"}'


@pytest.mark.parametrize(
    "reply, expected",
    [
        ('{"amount": -5, "reason": "cold"}', "$.amount: -5 is less than the minimum of 0"),
        ('{"amount": 5}', "$: 'reason' is a required property"),
        ('{"amount": "lots", "reason": "cold"}', "$.amount: 'lots' is not of type 'number'"),
        ('{"amount": 5, "reason": "cold"', "not valid JSON"),
        ('{"amount": NaN, "reason": "cold"}', "NaN is not allowed"),
        ("Sorry, I can't.", "not valid JSON"),
        (None, "not valid JSON"),
    ],
)
def test_bad_answers_come_with_a_reason(reply, expected):
    _, problems = fmt().check(reply)
    assert expected in problems[0]


def test_json_object_accepts_any_object_but_nothing_else():
    f = OutputFormat.from_request({"response_format": {"type": "json_object"}})
    assert f.check('{"a": 1}')[1] == []
    assert f.check("[1, 2]")[1]


def test_no_format_asked():
    assert OutputFormat.from_request({}) is None
    assert OutputFormat.from_request({"response_format": {"type": "text"}}) is None


@pytest.mark.parametrize(
    "response_format, message",
    [
        ("json", "must be text"),
        ({"type": "xml"}, "must be text"),
        ({"type": "json_schema"}, "must be a JSON Schema object"),
        ({"type": "json_schema", "json_schema": {"schema": {"type": "banana"}}}, "not valid"),
        # Would make our server open an address inside our own network:
        (
            {"type": "json_schema", "json_schema": {"schema": {"$ref": "http://169.254.169.254/latest/meta-data"}}},
            "inside the same",
        ),
        (
            {"type": "json_schema", "json_schema": {"schema": {"properties": {"a": {"$ref": "file:///etc/passwd"}}}}},
            "inside the same",
        ),
        ({"type": "json_schema", "json_schema": {"schema": {"description": "x" * 60_000}}}, "too long"),
    ],
)
def test_bad_requests_are_explained(response_format, message):
    with pytest.raises(BadFormat, match=message):
        OutputFormat.from_request({"response_format": response_format})


@pytest.mark.parametrize("schema", [{"$ref": "#/nowhere"}, {"$ref": "#"}])
def test_schemas_that_only_fail_when_used(schema):
    with pytest.raises(BadFormat, match="can't be used"):
        fmt(schema).check("{}")


def test_instruction_joins_an_existing_system_message():
    f = fmt()
    joined = f.add_to([{"role": "system", "content": "Be kind."}, {"role": "user", "content": "hi"}])
    assert len(joined) == 2 and joined[0]["content"].startswith("Be kind.\n\nReply with JSON only")
    assert f.add_to([{"role": "user", "content": "hi"}])[0]["role"] == "system"


def nested(levels):
    """A few lines that grow like the grains on the chessboard: every level is checked twice as often as the one above."""
    defs = {"d0": {"type": "object"}}
    for i in range(1, levels + 1):
        defs[f"d{i}"] = {"allOf": [{"$ref": f"#/$defs/d{i - 1}"}] * 2}
    return {"$defs": defs, "$ref": f"#/$defs/d{levels}"}


@pytest.mark.parametrize(
    "schema, reply",
    [
        (nested(30), "{}"),  # would take hours
        ({"type": "string", "pattern": "^(([a-z])+.)+[A-Z]([a-z])+$"}, f'"{"a" * 5000}"'),  # would take years
    ],
)
def test_nobody_can_stop_the_gateway_with_a_clever_schema(schema, reply):
    started = time.perf_counter()
    with pytest.raises(BadFormat, match="too long"):
        fmt(schema).check(reply)
    assert time.perf_counter() - started < 1


def test_patterns_are_checked():
    pin = fmt({"type": "object", "properties": {"pin": {"type": "string", "pattern": r"^\d{6}$"}}})
    assert pin.check('{"pin": "700001"}')[1] == []
    assert "does not match" in pin.check('{"pin": "70001"}')[1][0]
    assert fmt(nested(3)).check("{}")[1] == []  # harmless ones still work


@pytest.mark.parametrize(
    "schema, message",
    [
        ({"type": "string", "pattern": "("}, "not valid"),
        ({"patternProperties": {"^a": {}}}, "not supported"),
    ],
)
def test_schemas_that_can_not_be_checked_are_refused_at_once(schema, message):
    with pytest.raises(BadFormat, match=message):
        fmt(schema)


def test_a_reply_of_empty_lines_does_not_block_everybody():
    """4,000 line breaks after "```json" kept the whole gateway busy for more than 25 seconds."""
    started = time.perf_counter()
    for reply in ("```json" + "\n" * 50_000, "```json" + " \n" * 50_000, "```json\n" * 5_000):
        with pytest.raises(ValueError):
            find_json(reply)
    assert time.perf_counter() - started < 0.5
