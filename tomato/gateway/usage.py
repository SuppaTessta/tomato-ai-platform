"""Counting what goes into a request and what comes out, for the limits and for the bill."""

from __future__ import annotations

import json
from typing import Any

CHARS_PER_TOKEN = 3  # about right for Claude. Gemini needs almost five, but a budget should err on the safe side
TOKENS_PER_PICTURE = 1_600  # about what a large picture costs, however many bytes it has
_READ_BY_THE_MODEL = ("tools", "functions", "response_format")  # besides the messages


def what_goes_in(body: dict[str, Any]) -> tuple[int, int]:
    """(characters, pictures) that a model has to read. Not only the messages: the descriptions of
    tools and answer formats are read, and paid for, as well."""
    chars = pictures = 0
    for m in body["messages"]:
        if not isinstance(m, dict):
            continue
        content = m.get("content")
        for part in content if isinstance(content, list) else [{"text": content}]:
            if isinstance(part, dict) and part.get("type") == "image_url":
                pictures += 1
            else:
                chars += (
                    len(part["text"])
                    if isinstance(part, dict) and isinstance(part.get("text"), str)
                    else _as_text(part)
                )
        chars += _as_text(m.get("tool_calls"))
    return chars + sum(_as_text(body.get(field)) for field in _READ_BY_THE_MODEL), pictures


def what_else(body: dict[str, Any]) -> int:
    """Characters that no model reads, but that we have to search and send all the same: metadata, unknown fields.
    Ten megabytes of them kept everybody waiting for eight seconds."""
    rest = {k: v for k, v in body.items() if k not in ("messages", *_READ_BY_THE_MODEL)}
    notes = [{k: v for k, v in m.items() if k not in ("content", "tool_calls")} for m in body["messages"]]
    return _as_text(rest) + _as_text(notes)


def _as_text(data: Any) -> int:
    # ensure_ascii=False keeps Hindi and other scripts as real characters;
    # otherwise each one becomes a 6-character code and inflates the count.
    return len(json.dumps(data, ensure_ascii=False)) if data else 0


def count_tokens(
    usage: dict[str, Any] | None, body: dict[str, Any], reply: dict[str, Any], so_far: dict[str, Any] | None = None
) -> tuple[int, int]:
    """(prompt_tokens, completion_tokens) for billing.

    We always trust the provider's own count when it sends one. It is missing when the client hangs up
    in the middle of a stream, or when we do (cut() in providers/pieces.py), because it comes at the very end.
    The company bills that request all the same, so we estimate. Zero would be an invitation: ask, hang up, never pay.
    `so_far`: what we know in any case. Claude says at the beginning how much it has read.
    """
    if usage and usage.get("prompt_tokens") is not None:
        return int(usage["prompt_tokens"]), int(usage.get("completion_tokens") or 0)
    chars, pictures = what_goes_in(body)
    written = (len(reply.get("content") or "") + _as_text(reply.get("tool_calls"))) // CHARS_PER_TOKEN
    limit = body.get("max_completion_tokens") or body.get("max_tokens") or written
    read = max(1, chars // CHARS_PER_TOKEN + pictures * TOKENS_PER_PICTURE)
    if so_far:
        return so_far["prompt_tokens"] or read, min(written, limit) + so_far["completion_tokens"]
    return read, min(written, limit)


def as_usage(prompt: int, completion: int) -> dict[str, int]:
    return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion}
