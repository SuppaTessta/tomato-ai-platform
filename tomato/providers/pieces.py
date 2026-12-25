"""The pieces of a streamed answer: is there something in them yet, and put together again."""

from __future__ import annotations

from typing import Any


def has_words(chunk: dict[str, Any]) -> bool:
    """Does this piece carry anything besides "the assistant is about to speak"?"""
    if chunk.get("usage"):
        return True
    return any(
        choice.get("finish_reason") or any(v for k, v in (choice.get("delta") or {}).items() if k != "role")
        for choice in chunk.get("choices") or []
    )


class ReplyCollector:
    """Puts a streamed answer back together, piece by piece."""

    def __init__(self) -> None:
        self._text: list[str] = []
        self._tools: dict[int, dict[str, Any]] = {}
        self._head: dict[str, Any] = {}
        self.finish_reason: str | None = None
        self.usage: dict[str, Any] | None = None

    def add(self, chunk: dict[str, Any]) -> None:
        self._head = self._head or {k: chunk[k] for k in ("id", "created", "model") if k in chunk}
        self.usage = chunk.get("usage") or self.usage
        for choice in chunk.get("choices") or []:
            if choice.get("index", 0) != 0:
                continue
            self.finish_reason = choice.get("finish_reason") or self.finish_reason
            delta = choice.get("delta") or {}
            if delta.get("content"):
                self._text.append(delta["content"])
            for part in delta.get("tool_calls") or []:
                call = self._tools.setdefault(
                    part.get("index", 0), {"id": None, "type": "function", "function": {"name": "", "arguments": ""}}
                )
                call["id"] = part.get("id") or call["id"]
                fn = part.get("function") or {}
                call["function"]["name"] += fn.get("name") or ""
                call["function"]["arguments"] += fn.get("arguments") or ""

    def message(self) -> dict[str, Any]:
        out: dict[str, Any] = {"role": "assistant", "content": "".join(self._text) or None}
        if self._tools:
            out["tool_calls"] = [self._tools[i] for i in sorted(self._tools)]
        return out

    def whole(self) -> dict[str, Any]:
        """The answer in the shape that OpenAI sends to somebody who doesn't want a stream."""
        choice = {"index": 0, "message": self.message(), "finish_reason": self.finish_reason}
        usage = {"usage": self.usage} if self.usage else {}
        return {"object": "chat.completion", **self._head, "choices": [choice], **usage}
