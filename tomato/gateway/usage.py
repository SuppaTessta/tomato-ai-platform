"""Counting tokens for the bill."""

from __future__ import annotations

import json
from typing import Any


def _prompt_length(messages: list[Any]) -> int:
    # ensure_ascii=False keeps Hindi and other scripts as real characters;
    # otherwise each one becomes a 6-character code and inflates the count.
    return sum(len(json.dumps(m.get("content") or "", ensure_ascii=False))
               for m in messages if isinstance(m, dict))


def text_length(messages: list[Any]) -> int:
    """Characters of plain text, without pictures (those are counted differently)."""
    total = 0
    for m in messages:
        content = m.get("content") if isinstance(m, dict) else None
        parts = content if isinstance(content, list) else [{"text": content}]
        total += sum(len(p["text"]) for p in parts if isinstance(p, dict) and isinstance(p.get("text"), str))
    return total


def _message_length(message: dict[str, Any]) -> int:
    """Characters the model wrote: text plus tool-call arguments."""
    return len(message.get("content") or "") + sum(
        len((c.get("function") or {}).get("arguments") or "") for c in message.get("tool_calls") or [])


def count_tokens(usage: dict[str, Any] | None, messages: list[Any], reply: dict[str, Any]) -> tuple[int, int]:
    """(prompt_tokens, completion_tokens) for billing.

    We always trust the provider's own count when it sends one. Only if it is
    missing (e.g. the client hung up mid-stream, so the final usage chunk never
    came) do we estimate, with the common rule of thumb: 1 token is about 4
    characters. An estimate is fairer than recording zero.
    """
    if usage and usage.get("prompt_tokens") is not None:
        return int(usage["prompt_tokens"]), int(usage.get("completion_tokens") or 0)
    return max(1, _prompt_length(messages) // 4), _message_length(reply) // 4
