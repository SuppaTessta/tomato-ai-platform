"""Is the form filled in correctly? Reads the body of a chat request and checks every field that we use.

Why so strict? A wrong type would crash something later: our own code (a "500"), or a company's answer,
which would then look as if the COMPANY had failed. Eight streams with a nonsense setting were enough to
open Claude's circuit for all 40 teams. So nonsense ends here, with a 400 that names the field.
"""

from __future__ import annotations

import json
from typing import Any

ROLES = ("system", "developer", "user", "assistant", "tool")


class BadForm(ValueError):
    """The client gets a 400. `field` says where to look."""

    def __init__(self, message: str, field: str | None = None):
        super().__init__(message)
        self.field = field


def read_json(raw: bytes) -> dict[str, Any]:
    """JSON from the client, strictly.

    Python's reader is more generous than the JSON standard: it accepts NaN and halves of
    characters ("\\ud800"). Neither can be sent on to a provider. If we let them in, every
    provider call would crash on OUR side.
    """

    def refuse(name: str) -> None:
        raise ValueError(f"{name} is not allowed in JSON")

    try:
        data = json.loads(raw, parse_constant=refuse)
        if b"\\ud" in raw.lower():
            json.dumps(data, ensure_ascii=False).encode("utf-8")  # raises if a half character is in there
    except (ValueError, RecursionError):  # UnicodeEncodeError is a ValueError, too
        raise BadForm("Request body must be valid JSON.") from None
    if not isinstance(data, dict):
        raise BadForm("Request body must be a JSON object.")
    return data


def _number(low: float, high: float):
    def check(value: Any) -> str | None:
        fine = type(value) in (int, float) and low <= value <= high
        return None if fine else f"must be a number from {low:g} to {high:g}"

    return check


def _is(kind: type, name: str):
    return lambda value: None if isinstance(value, kind) else f"must be {name}"


def _whole(value: Any) -> str | None:
    return None if type(value) is int and value >= 1 else "must be a whole number, 1 or more"


def _one(value: Any) -> str | None:
    return None if type(value) is int and value == 1 else "must be 1: this gateway gives one answer per request"


def _old(value: Any) -> str | None:
    return "is OpenAI's old way to call functions, and not every company knows it. Please use 'tools'"


def _stop_words(value: Any) -> str | None:
    words = [value] if isinstance(value, str) else value
    fine = isinstance(words, list) and len(words) <= 4 and all(isinstance(w, str) for w in words)
    return None if fine else "must be a text, or a list of up to 4 texts"


def _tools(value: Any) -> str | None:
    fine = isinstance(value, list) and all(
        isinstance(t, dict) and isinstance(t.get("function"), dict) and isinstance(t["function"].get("name"), str)
        for t in value
    )
    return (
        None if fine else 'must be a list like [{"type": "function", "function": {"name": "...", "parameters": {...}}}]'
    )


# Fields that may be missing (or null). Everything that isn't listed here we don't touch.
OPTIONAL = {
    "model": _is(str, "a text"),
    "stream": _is(bool, "true or false"),
    "stream_options": _is(dict, "an object"),
    "max_tokens": _whole,
    "max_completion_tokens": _whole,
    "n": _one,
    "stop": _stop_words,
    "temperature": _number(0, 2),
    "top_p": _number(0, 1),
    "tools": _tools,
    "functions": _old,
    "function_call": _old,
    "tool_choice": _is((str, dict), "a text or an object"),  # type: ignore[arg-type]
    "parallel_tool_calls": _is(bool, "true or false"),
    "reasoning_effort": _is(str, "a text"),
}


def check(body: dict[str, Any]) -> None:
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise BadForm("'messages' must be a non-empty list.", "messages")
    for i, message in enumerate(messages):
        if problem := _problem_in(message):
            raise BadForm(f"'messages[{i}]' {problem}.", f"messages[{i}]")
    for field, problem_with in OPTIONAL.items():
        if body.get(field) is not None and (problem := problem_with(body[field])):
            raise BadForm(f"'{field}' {problem}.", field)


def _problem_in(message: Any) -> str | None:
    if not isinstance(message, dict):
        return "must be an object with 'role' and 'content'"
    role, content, calls = message.get("role"), message.get("content"), message.get("tool_calls")
    if role == "function":
        return "is a result in OpenAI's old way. Please use 'tools', and the role \"tool\" for results"
    if role not in ROLES:
        return f"has the role {json.dumps(role)}. Known roles: {', '.join(ROLES)}"
    if isinstance(content, list):
        for part in content:
            if not isinstance(part, dict) or not isinstance(part.get("type"), str):
                return "has a part without a 'type'"
            if part["type"] == "text" and not isinstance(part.get("text"), str):
                return "has a text part without 'text'"
    elif content is not None and not isinstance(content, str):
        return "has a 'content' that is neither a text nor a list of parts"
    elif content is None and role != "assistant":
        return "has no 'content'"
    if role == "tool" and not isinstance(message.get("tool_call_id"), str):
        return "is a tool's result, but has no 'tool_call_id'"
    if calls is not None and not (isinstance(calls, list) and all(_is_a_call(c) for c in calls)):
        return 'has \'tool_calls\' that are not like {"id": "...", "function": {"name": "...", "arguments": "{...}"}}'
    return None


def _is_a_call(call: Any) -> bool:
    function = call.get("function") if isinstance(call, dict) else None
    return (
        isinstance(function, dict)
        and isinstance(call.get("id"), str)
        and isinstance(function.get("name"), str)
        and isinstance(function.get("arguments", ""), str)
    )
