"""The form checker: an answer that a program will read must have exactly the right shape.

A client asks for this with OpenAI's `response_format` field: "answer in JSON, and it must
fit this JSON Schema". Models follow such orders most of the time. "Most of the time" isn't
enough for a program, so we check every answer ourselves. If it doesn't fit, we send it back
ONCE with a list of the mistakes. If it still doesn't fit, the client gets a clear error
instead of broken data.

Why not leave this to the AI companies? Each of them has its own strict mode, and each accepts
a different part of JSON Schema and refuses the rest. Here every schema works with every
model, and the promise to the client doesn't depend on who answered.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from itertools import islice
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from referencing import Registry
from referencing.exceptions import Unresolvable

MAX_SCHEMA_CHARS = 50_000
MAX_PROBLEMS = 10


class BadFormat(ValueError):
    """The client's response_format is itself wrong (the client gets a 400)."""


def _references(schema: Any) -> Iterator[str]:
    if isinstance(schema, dict):
        for key, value in schema.items():
            if key in ("$ref", "$dynamicRef") and isinstance(value, str):
                yield value
            else:
                yield from _references(value)
    elif isinstance(schema, list):
        for item in schema:
            yield from _references(item)


def _refuse_constant(name: str) -> None:
    raise ValueError(f"{name} is not allowed in JSON")       # Python would accept NaN; JSON doesn't


def find_json(reply: str) -> tuple[str, Any]:
    """The JSON inside a reply. Models like to wrap it in ```json fences or to add "Here you
    go:" in front. Cutting that off is free, asking the model again is not.
    Raises ValueError if there is no JSON at all."""
    candidates = [reply.strip()]
    if fenced := re.search(r"```(?:json)?\s*\n(.*?)\n?\s*```", reply, re.DOTALL):
        candidates.append(fenced[1].strip())
    starts = [i for i in (reply.find("{"), reply.find("[")) if i >= 0]
    end = max(reply.rfind("}"), reply.rfind("]"))
    if starts and end > min(starts):
        candidates.append(reply[min(starts):end + 1])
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
        self._validator = Draft202012Validator(schema, registry=Registry())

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
        if any(not ref.startswith("#") for ref in _references(schema)):
            raise BadFormat("A '$ref' may only point to a place inside the same schema.")
        try:
            Draft202012Validator.check_schema(schema)
        except SchemaError as e:
            raise BadFormat(f"The JSON Schema is not valid: {e.message[:300]}") from None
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
        return [*messages, {"role": "assistant", "content": reply or "(empty)"}, {"role": "user", "content":
                "Your reply does not have the required format. Problems:\n- " + "\n- ".join(problems) +
                "\nSend the corrected JSON, complete, and nothing else."}]

    # ---- the check ----

    def check(self, reply: str | None) -> tuple[str, list[str]]:
        """(the clean JSON text, the problems found). No problems means the answer fits."""
        try:
            text, data = find_json(reply or "")
        except ValueError as e:
            return reply or "", [f"This is not valid JSON: {e}"]
        try:
            errors = list(islice(self._validator.iter_errors(data), MAX_PROBLEMS))
        except (Unresolvable, RecursionError) as e:
            raise BadFormat(f"The JSON Schema can't be used: {type(e).__name__}") from None
        return text, [f"{e.json_path}: {e.message[:200]}" for e in errors]
