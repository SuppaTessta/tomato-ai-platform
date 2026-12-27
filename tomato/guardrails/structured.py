"""The form checker: an answer that a program will read must have exactly the right shape.

A client asks for this with OpenAI's `response_format` field: "answer in JSON, and it must
fit this JSON Schema". Models follow such orders most of the time. "Most of the time" isn't
enough for a program, so we check every answer ourselves. If it doesn't fit, we send it back
ONCE with a list of the mistakes. If it still doesn't fit, the client gets a clear error
instead of broken data.

Why not leave this to the AI companies? Each of them has its own strict mode, and each accepts
a different part of JSON Schema and refuses the rest. Here every schema works with every
model, and the promise to the client doesn't depend on who answered.

The schema comes from a stranger, and a few lines can be written so that checking them takes hours.
While we check, nobody else is served. So every check has a time limit.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from itertools import islice
from typing import Any

import regex
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError, ValidationError
from jsonschema.validators import extend
from referencing import Registry
from referencing.exceptions import Unresolvable

MAX_SCHEMA_CHARS = 20_000
MAX_PROBLEMS = 10
MAX_CHECK_S = 0.2


class BadFormat(ValueError):
    """The client's response_format is itself wrong (the client gets a 400)."""


class TooSlow(Exception):
    pass


_deadline: ContextVar[float] = ContextVar("deadline")


def _on_time(rule: Callable) -> Callable:
    """Every rule of a schema looks at the clock before it starts."""

    def run(validator: Any, value: Any, instance: Any, schema: Any) -> Iterator[ValidationError]:
        if time.monotonic() > _deadline.get():
            raise TooSlow
        yield from rule(validator, value, instance, schema) or ()

    return run


def _pattern(validator: Any, pattern: str, instance: Any, schema: Any) -> Iterator[ValidationError]:
    # Python's own `re` can't be stopped once it has begun, and with "^(a+)+$" it can go on for years.
    # The library `regex` does the same work and takes a time limit.
    if isinstance(instance, str) and not regex.search(pattern, instance, timeout=MAX_CHECK_S):
        yield ValidationError(f"{instance!r} does not match {pattern!r}")


_Checker = extend(
    Draft202012Validator,
    {name: _on_time(rule) for name, rule in {**Draft202012Validator.VALIDATORS, "pattern": _pattern}.items()},
)


def _keys_and_texts(schema: Any) -> Iterator[tuple[str, str]]:
    """Every "key": "text" in there, however deep."""
    if isinstance(schema, dict):
        for key, value in schema.items():
            if isinstance(value, str):
                yield key, value
            yield from _keys_and_texts(value)
    elif isinstance(schema, list):
        for item in schema:
            yield from _keys_and_texts(item)


def _refuse_constant(name: str) -> None:
    raise ValueError(f"{name} is not allowed in JSON")  # Python would accept NaN; JSON doesn't


def find_json(reply: str) -> tuple[str, Any]:
    """The JSON inside a reply. Models like to wrap it in ```json fences or to add "Here you
    go:" in front. Cutting that off is free, asking the model again is not.
    Raises ValueError if there is no JSON at all."""
    candidates = [reply.strip()]
    # [^\S\n]: blanks, but no line breaks. With \s here, a reply of 4,000 empty lines kept us busy for half a minute.
    if fenced := re.search(r"```(?:json)?[^\S\n]*\n(.*?)```", reply, re.DOTALL):
        candidates.append(fenced[1].strip())
    starts = [i for i in (reply.find("{"), reply.find("[")) if i >= 0]
    end = max(reply.rfind("}"), reply.rfind("]"))
    if starts and end > min(starts):
        candidates.append(reply[min(starts) : end + 1])
    first_error: ValueError | None = None
    for text in candidates:
        try:
            return text, json.loads(text, parse_constant=_refuse_constant)
        except (ValueError, RecursionError) as e:
            first_error = first_error or ValueError(str(e))
    raise first_error or ValueError("empty reply")


class OutputFormat:
    def __init__(self, schema: dict[str, Any], any_object: bool = False):
        self.schema = schema
        self.any_object = any_object
        # The empty Registry is a safety measure. Without it, this library would DOWNLOAD
        # schemas that a "$ref" points to, so a client could make our server open addresses
        # inside our own network.
        self._validator = _Checker(schema, registry=Registry())

    @classmethod
    def from_request(cls, body: dict[str, Any]) -> OutputFormat | None:
        """None if the client didn't ask for JSON."""
        wanted = body.get("response_format")
        if wanted is None or wanted == {"type": "text"}:
            return None
        kind = wanted.get("type") if isinstance(wanted, dict) else None
        if kind == "json_object":
            return cls({"type": "object"}, any_object=True)
        if kind != "json_schema":
            raise BadFormat("'response_format.type' must be text, json_object or json_schema.")
        holder = wanted.get("json_schema")
        schema = holder.get("schema") if isinstance(holder, dict) else None
        if not isinstance(schema, dict):
            raise BadFormat("'response_format.json_schema.schema' must be a JSON Schema object.")
        if len(json.dumps(schema)) > MAX_SCHEMA_CHARS:
            raise BadFormat(f"The JSON Schema is too long (over {MAX_SCHEMA_CHARS} characters).")
        if '"patternProperties"' in json.dumps(schema):  # names can't get a time limit
            raise BadFormat("'patternProperties' is not supported.")
        try:
            for key, text in _keys_and_texts(schema):
                if key in ("$ref", "$dynamicRef") and not text.startswith("#"):
                    raise BadFormat("A '$ref' may only point to a place inside the same schema.")
                if key == "pattern":
                    regex.compile(text)
            Draft202012Validator.check_schema(schema)
        except (SchemaError, regex.error) as e:
            raise BadFormat(f"The JSON Schema is not valid: {str(getattr(e, 'message', e))[:300]}") from None
        except RecursionError:
            raise BadFormat("The JSON Schema is nested too deeply.") from None
        return cls(schema)

    # ---- what we tell the model ----

    @property
    def instruction(self) -> str:
        only = "Reply with JSON only: no explanation before or after it, and no code fences."
        if self.any_object:
            return only + " The reply must be one JSON object."
        return f"{only} The JSON must be valid against this JSON Schema:\n{json.dumps(self.schema, ensure_ascii=False)}"

    def add_to(self, messages: list[Any]) -> list[Any]:
        """The conversation with our instruction in its system message."""
        first = messages[0] if messages and isinstance(messages[0], dict) else {}
        if first.get("role") in ("system", "developer") and isinstance(first.get("content"), str):
            return [{**first, "content": f"{first['content']}\n\n{self.instruction}"}, *messages[1:]]
        return [{"role": "system", "content": self.instruction}, *messages]

    @staticmethod
    def ask_again(messages: list[Any], reply: str | None, problems: list[str]) -> list[Any]:
        """The conversation for the one repair attempt."""
        return [
            *messages,
            {"role": "assistant", "content": reply or "(empty)"},
            {
                "role": "user",
                "content": "Your reply does not have the required format. Problems:\n- "
                + "\n- ".join(problems)
                + "\nSend the corrected JSON, complete, and nothing else.",
            },
        ]

    # ---- the check ----

    def check(self, reply: str | None) -> tuple[str, list[str]]:
        """(the clean JSON text, the problems found). No problems means the answer fits."""
        try:
            text, data = find_json(reply or "")
        except ValueError as e:
            return reply or "", [f"This is not valid JSON: {e}"]
        _deadline.set(time.monotonic() + MAX_CHECK_S)
        try:
            errors = list(islice(self._validator.iter_errors(data), MAX_PROBLEMS))
        except (Unresolvable, RecursionError) as e:
            raise BadFormat(f"The JSON Schema can't be used: {type(e).__name__}") from None
        except (TooSlow, TimeoutError):
            raise BadFormat("The JSON Schema can't be used: checking an answer against it takes too long.") from None
        return text, [f"{e.json_path}: {e.message[:200]}" for e in errors]
