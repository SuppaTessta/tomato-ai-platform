"""A fake provider for tests and local development.

It answers instantly, costs nothing and behaves predictably, so tests can check
exact outputs. It is switched off on the live server (MOCK_PROVIDER_ENABLED).
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from collections.abc import AsyncGenerator
from typing import Any

from tomato.providers.base import Provider, ProviderError, error_from_status


def _text_of(message: dict[str, Any]) -> str:
    c = message.get("content")
    return c if isinstance(c, str) else " ".join(p.get("text", "") for p in c or [])


def _last_user_text(body: dict[str, Any]) -> str:
    return next((_text_of(m) for m in reversed(body.get("messages", [])) if m.get("role") == "user"), "")


def _count_tokens(text: str) -> int:
    # Fake tokenizer: one token per word. Real providers count differently,
    # which is exactly why the gateway trusts the provider's own numbers.
    return max(1, len(text.split()))


class MockProvider(Provider):
    """Test-only switches, written anywhere inside a message's text:
        [mock-a:fail=503]   mock-a answers with HTTP 503 (any status works)
        [mock-a:timeout]    mock-a raises a timeout
        [mock-a:slow=300]   mock-a waits 300 ms before answering
        [mock-a:drip=50]    mock-a waits 50 ms between streamed words
        [mock-a:reply]...[/reply]   mock-a answers exactly this. With several of them, the
                            second one is used for the second answer in a conversation.
    Each switch only affects the provider it names.
    """

    async def _maybe_misbehave(self, body: dict[str, Any]) -> None:
        text = json.dumps(body.get("messages", []))
        tag = re.escape(self.name)
        if m := re.search(rf"\[{tag}:slow=(\d+)\]", text):
            await asyncio.sleep(int(m.group(1)) / 1000)
        if re.search(rf"\[{tag}:timeout\]", text):
            raise ProviderError(self.name, "timeout (simulated)", retry_same=False)
        if m := re.search(rf"\[{tag}:fail=(\d+)\]", text):
            raise error_from_status(self.name, int(m.group(1)), "simulated failure")

    def _plan(self, body: dict[str, Any]) -> tuple[str | None, dict | None]:
        """Decide the reply: (text, tool_call). Calls the first tool once, if
        tools were given and no tool result has come back yet."""
        tools = body.get("tools") or []
        already_called = any(m.get("role") == "tool" for m in body.get("messages", []))
        if tools and not already_called and body.get("tool_choice") != "none":
            fn = tools[0]["function"]["name"]
            return None, {
                "id": "call_" + uuid.uuid4().hex[:12],
                "type": "function",
                "function": {"name": fn, "arguments": json.dumps({"query": "mock"})},
            }
        everything = "\n".join(_text_of(m) for m in body.get("messages", []))
        scripted = re.findall(rf"\[{re.escape(self.name)}:reply\](.*?)\[/reply\]", everything, re.DOTALL)
        if scripted:
            turn = sum(m.get("role") == "assistant" for m in body["messages"])
            return scripted[min(turn, len(scripted) - 1)], None
        return f"[{self.name}] You said: {_last_user_text(body)}", None

    def _usage(self, body: dict[str, Any], text: str | None) -> dict[str, int]:
        prompt = sum(_count_tokens(json.dumps(m.get("content") or "")) for m in body.get("messages", []))
        completion = _count_tokens(text or "tool")
        return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion}

    async def chat(self, body: dict[str, Any]) -> dict[str, Any]:
        await self._maybe_misbehave(body)
        text, tool_call = self._plan(body)
        message: dict[str, Any] = {"role": "assistant", "content": text}
        if tool_call:
            message["tool_calls"] = [tool_call]
        return {
            "id": "chatcmpl-" + uuid.uuid4().hex,
            "object": "chat.completion",
            "created": int(time.time()),
            "model": body["model"],
            "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls" if tool_call else "stop"}],
            "usage": self._usage(body, text),
        }

    async def stream(self, body: dict[str, Any]) -> AsyncGenerator[dict[str, Any]]:
        await self._maybe_misbehave(body)
        text, tool_call = self._plan(body)
        cid, created, model = "chatcmpl-" + uuid.uuid4().hex, int(time.time()), body["model"]

        def chunk(delta: dict, finish: str | None = None) -> dict:
            return {
                "id": cid,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            }

        yield chunk({"role": "assistant", "content": ""})
        if tool_call:
            yield chunk(
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": tool_call["id"],
                            "type": "function",
                            "function": {"name": tool_call["function"]["name"], "arguments": ""},
                        }
                    ]
                }
            )
            yield chunk({"tool_calls": [{"index": 0, "function": {"arguments": tool_call["function"]["arguments"]}}]})
            yield chunk({}, "tool_calls")
        else:
            drip = re.search(rf"\[{re.escape(self.name)}:drip=(\d+)\]", text or "")
            for word in (text or "").split(" "):
                if drip:
                    await asyncio.sleep(int(drip.group(1)) / 1000)
                yield chunk({"content": word + " "})
            yield chunk({}, "stop")
        yield {
            "id": cid,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [],
            "usage": self._usage(body, text),
        }
