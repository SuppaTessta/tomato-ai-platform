"""The prompt registry: named instructions with versions and variables.

An app doesn't carry its instructions in its own code any more. It says "use refund-agent":

    {"model": "auto",
     "prompt": {"id": "refund-agent", "variables": {"city": "Kolkata"}},
     "messages": [{"role": "user", "content": "My food is cold"}]}

and the gateway puts the live version in front of the messages. Changing the instructions, or
going back to the old ones, is then one click and no deploy. (The shape is the one OpenAI uses
for stored prompts in its Responses API.)
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any

import asyncpg

NAME = r"^[a-z0-9][a-z0-9._-]{0,63}$"
_VARIABLE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")


class PromptError(Exception):
    def __init__(self, message: str, code: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Prompt:
    name: str
    version: int
    template: str

    def fill(self, values: dict[str, Any]) -> str:
        """Put the values into the text.

        One single pass: if a customer's name is "{{secret}}", it stays exactly that. We don't use
        a template language like Jinja, because those can run code, and values come from outside.
        """
        missing = [v for v in variables_in(self.template) if v not in values]
        if missing:
            raise PromptError(
                f"Prompt '{self.name}' version {self.version} needs these variables: {', '.join(missing)}.",
                "prompt_variable_missing",
            )
        return _VARIABLE.sub(lambda m: str(values[m[1]]), self.template)


def is_name(text: str) -> bool:
    return re.fullmatch(NAME, text) is not None


def variables_in(template: str) -> list[str]:
    return list(dict.fromkeys(_VARIABLE.findall(template)))  # each name once, in order


def in_test_group(prompt: str, conversation: str, percent: int) -> bool:
    """A/B test: does this conversation belong to the share that gets the new version?

    The conversation's id is turned into a number from 0 to 99. The same id always gives the same
    number, so nobody sees two versions in one conversation, and nothing needs to be remembered.
    """
    number = int(hashlib.sha256(f"{prompt}:{conversation}".encode()).hexdigest()[:8], 16) % 100
    return number < percent


def read_request(wish: Any) -> tuple[str, int | None, dict[str, Any]]:
    """Check the "prompt" field of a request: (name, version or None, variables)."""
    if not isinstance(wish, dict) or not isinstance(wish.get("id"), str):
        raise PromptError('\'prompt\' must look like {"id": "name", "variables": {...}}.', "invalid_prompt")
    values = wish.get("variables") or {}
    if not isinstance(values, dict) or not all(isinstance(v, (str, int, float)) for v in values.values()):
        raise PromptError("'prompt.variables' must be an object with texts or numbers.", "invalid_prompt")
    version = wish.get("version")
    if version is not None and not (isinstance(version, (int, str)) and re.fullmatch(r"\d{1,6}", str(version))):
        raise PromptError("'prompt.version' must be a number.", "invalid_prompt")
    return wish["id"], int(version) if version is not None else None, values


async def find(pool: asyncpg.Pool, name: str, version: int | None, conversation: str) -> Prompt:
    """The wanted version, or the live one. Read from the database on every request (about one
    millisecond), so a new version counts from the very next request on, in every gateway process."""
    row = await pool.fetchrow("SELECT live_version, test_version, test_percent FROM prompts WHERE name = $1", name)
    if row is None:
        raise PromptError(f"There is no prompt '{name[:80]}'.", "unknown_prompt")
    if version is None:
        testing = row["test_version"] is not None and in_test_group(name, conversation, row["test_percent"])
        version = row["test_version"] if testing else row["live_version"]
    template = await pool.fetchval(
        "SELECT template FROM prompt_versions WHERE prompt = $1 AND version = $2", name, version
    )
    if template is None:
        raise PromptError(f"Prompt '{name}' has no version {version}.", "unknown_prompt")
    return Prompt(name, version, template)
