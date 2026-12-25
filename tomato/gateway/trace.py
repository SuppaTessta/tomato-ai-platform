"""A trace is the life story of one request: who asked, who answered, how long it took,
what it cost, and what went wrong on the way.

The gateway fills it in while it works. When the request is over, it drops the trace into a
Redis Stream, which is a queue: a paper tray that other programs can take notes from. A
separate program (workers/traces.py) files them in Postgres. So no customer ever waits for
paperwork, and a slow or broken database can't slow down a single LLM call.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from datetime import UTC, datetime
from typing import Any

log = logging.getLogger("tomato.trace")

STREAM = "traces"
# If the filing program is down, notes pile up in Redis. Beyond this many, Redis throws the
# OLDEST away. A lost note is a pity; a Redis without memory would stop everything. The one on
# our small server has 64 MB, and 2,000 notes of the biggest size are 40 MB.
MAX_WAITING = 2_000
MAX_NOTE = 20_000  # bytes
MAX_ITEMS = 40  # of a long conversation we keep the newest messages
TEXT_SIZES = (4_000, 1_000, 200)  # longer texts are cut. If the note is still too big, they are cut again


class Trace:
    def __init__(self) -> None:
        self.id = uuid.uuid4()
        self.created_at = datetime.now(UTC)
        self._started = time.perf_counter()
        # Who asked, and for what
        self.team: dict[str, Any] | None = None
        self.session_id: str | None = None  # groups the many calls of one agent run
        self.route: str | None = None
        self.policy: str | None = None
        self.requested_model: str | None = None
        self.stream = False
        self.prompt: str | None = None  # from the prompt registry, and which version it was
        self.prompt_version: int | None = None
        # What happened
        self.provider: str | None = None
        self.model: str | None = None
        self.attempts: list[dict[str, Any]] = []
        self.cache = "off"  # off, miss, hit
        self.cache_info: dict[str, Any] | None = None  # how it was found, or why we didn't look
        self.saved_inr = 0.0  # what a cached answer would have cost again
        self.guardrails: dict[str, Any] = {}
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.cost_inr = 0.0
        # How it ended
        self.status = 0
        self.error_code: str | None = None
        self.latency_ms = 0.0
        self.first_words_ms: float | None = None  # streams: when the client saw something
        self.overhead_ms: float | None = None  # our own share of the time, without the providers
        # The texts, with personal details already hidden
        self.request: Any = None
        self.response: Any = None

    @property
    def fallback(self) -> bool:
        """Did somebody else than our first choice give the answer?"""
        first = self.attempts[0] if self.attempts else {}
        return (
            self.cache != "hit"
            and self.model is not None
            and (first.get("provider"), first.get("model")) != (self.provider, self.model)
        )

    def elapsed_ms(self) -> float:
        return (time.perf_counter() - self._started) * 1000

    def as_dict(self, longest_text: int = TEXT_SIZES[0]) -> dict[str, Any]:
        team = self.team or {}
        return {
            "id": str(self.id),
            "created_at": self.created_at.isoformat(),
            "team_id": str(team.get("team_id")),
            "team_name": team.get("team_name"),
            "key_id": str(team.get("key_id")),
            "session_id": self.session_id,
            "route": self.route,
            "policy": self.policy,
            "requested_model": self.requested_model,
            "prompt": self.prompt,
            "prompt_version": self.prompt_version,
            "stream": self.stream,
            "provider": self.provider,
            "model": self.model,
            "status": self.status,
            "error_code": self.error_code,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "cost_inr": round(self.cost_inr, 6),
            "latency_ms": round(self.latency_ms, 1),
            "first_words_ms": None if self.first_words_ms is None else round(self.first_words_ms, 1),
            "overhead_ms": None if self.overhead_ms is None else round(self.overhead_ms, 2),
            "cache": self.cache,
            "cache_info": self.cache_info,
            "saved_inr": round(self.saved_inr, 6),
            "fallback": self.fallback,
            "attempts": self.attempts,
            "guardrails": self.guardrails,
            "request": shorten(self.request, longest_text),
            "response": shorten(self.response, longest_text),
        }


def shorten(value: Any, longest: int = TEXT_SIZES[0]) -> Any:
    """Keep a trace small, and free of characters that Postgres can't store."""
    if isinstance(value, str):
        value = value.replace("\x00", "").encode("utf-8", "replace").decode()
        if len(value) > longest:
            return f"{value[:longest]}… ({len(value) - longest} more characters)"
        return value
    if isinstance(value, list):
        return [shorten(v, longest) for v in value[-MAX_ITEMS:]]
    if isinstance(value, dict):
        return {str(k): shorten(v, longest) for k, v in value.items()}
    return value


def written(trace: Trace) -> bytes:
    """The note for the filing program, never bigger than MAX_NOTE."""
    for longest in TEXT_SIZES:
        note = json.dumps(trace.as_dict(longest), ensure_ascii=False).encode()
        if len(note) <= MAX_NOTE:
            return note
    return json.dumps(
        {**trace.as_dict(), "request": {"left_out": f"more than {MAX_NOTE:,} bytes"}, "response": None}
    ).encode()


class TraceSink:
    def __init__(self, redis):
        self.redis = redis

    async def send(self, trace: Trace) -> None:
        """Runs as its own task, after the client has been served. Never raises: a request
        must not fail because its paperwork did."""
        try:
            await self.redis.xadd(STREAM, {"trace": written(trace)}, maxlen=MAX_WAITING, approximate=True)
        except Exception as e:  # noqa: BLE001
            log.warning("a trace was lost: %r", e)


class ReplyCollector:
    """Puts a streamed answer back together, piece by piece."""

    def __init__(self) -> None:
        self._text: list[str] = []
        self._tools: dict[int, dict[str, Any]] = {}
        self.finish_reason: str | None = None
        self.usage: dict[str, Any] | None = None

    def add(self, chunk: dict[str, Any]) -> None:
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
