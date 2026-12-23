"""The form checker on its own (no gateway, no model)."""

import pytest

from tomato.guardrails.structured import BadFormat, OutputFormat

REFUND = {"type": "object", "additionalProperties": False, "required": ["amount", "reason"],
          "properties": {"amount": {"type": "number", "minimum": 0}, "reason": {"enum": ["late", "cold", "wrong"]}}}


def fmt(schema=REFUND):
    return OutputFormat.from_request({"response_format": {"type": "json_schema", "json_schema": {
        "name": "refund", "schema": schema}}})


@pytest.mark.parametrize("reply", [
    '{"amount": 240, "reason": "cold"}',
    '  {"amount": 240, "reason": "cold"}\n',
    '```json\n{"amount": 240, "reason": "cold"}\n```',
    'Here you go:\n{"amount": 240, "reason": "cold"}\nAnything else?',
])
def test_good_answers_come_out_as_clean_json(reply):
    text, problems = fmt().check(reply)
    assert problems == [] and text == '{"amount": 240, "reason": "cold"}'


@pytest.mark.parametrize("reply, expected", [
    ('{"amount": -5, "reason": "cold"}', "$.amount: -5 is less than the minimum of 0"),
    ('{"amount": 5}', "$: 'reason' is a required property"),
    ('{"amount": "lots", "reason": "cold"}', "$.amount: 'lots' is not of type 'number'"),
    ('{"amount": 5, "reason": "cold"', "not valid JSON"),
    ('{"amount": NaN, "reason": "cold"}', "NaN is not allowed"),
    ("Sorry, I can't.", "not valid JSON"),
    (None, "not valid JSON"),
])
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


@pytest.mark.parametrize("response_format, message", [
    ("json", "must be text"),
    ({"type": "xml"}, "must be text"),
    ({"type": "json_schema"}, "must be a JSON Schema object"),
    ({"type": "json_schema", "json_schema": {"schema": {"type": "banana"}}}, "not valid"),
    # Would make our server open an address inside our own network:
    ({"type": "json_schema", "json_schema": {"schema": {"$ref": "http://169.254.169.254/latest/meta-data"}}}, "inside the same"),
    ({"type": "json_schema", "json_schema": {"schema": {"properties": {"a": {"$ref": "file:///etc/passwd"}}}}}, "inside the same"),
    ({"type": "json_schema", "json_schema": {"schema": {"description": "x" * 60_000}}}, "too long"),
])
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
