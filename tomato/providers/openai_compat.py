"""Adapter for providers that already speak the OpenAI format: Gemini (through
Google's OpenAI-compatible address) and OpenRouter.

"Compatible" is never 100%. This adapter smooths over the differences, so that an app can't tell
who has answered. All of these we have seen with the real Gemini (last checked on 25 Dec 2026):

  * It refuses fields that it doesn't know, even harmless ones like "metadata".
  * It signs its tool calls and wants to see the signature again (see _sign_tool_calls).
  * Its streams say "assistant" with every piece, don't number their tool calls, and end with "stop"
    although a tool was called. OpenAI's own library stumbles over all three.
  * Its hidden thinking uses up the client's max_tokens, and is missing in completion_tokens.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Any

from tomato import catalog
from tomato.providers.base import HttpProvider, ProviderError

# Everything else gets a "400 Unknown name" from Gemini. We leave it out: an answer without the special
# wish is more useful than no answer, above all when Gemini is standing in for somebody else.
GEMINI_KNOWS = {"model", "messages", "max_tokens", "max_completion_tokens", "temperature", "top_p", "stop", "stream",
                "stream_options", "tools", "tool_choice", "parallel_tool_calls", "reasoning_effort", "user"}


def _sign_tool_calls(messages: list[Any]) -> list[Any]:
    """When a conversation with tools goes on, Gemini wants to see the "thought signature" that it gave to
    its tool call, or it refuses. But maybe another company's model made this call and is down now, or the
    app has thrown the signature away. For these cases Google has an official way out: this text."""
    out = []
    for m in messages:
        calls = m.get("tool_calls") if isinstance(m, dict) else None
        if calls and not calls[0].get("extra_content"):
            skip = {"google": {"thought_signature": "skip_thought_signature_validator"}}
            m = {**m, "tool_calls": [{**calls[0], "extra_content": skip}, *calls[1:]]}
        out.append(m)
    return out


class _StreamTidier:
    """Puts the pieces of one stream into the shape that OpenAI's library expects."""

    def __init__(self) -> None:
        self.started = False
        self.calls = 0                    # how many tool calls we have seen

    def tidy(self, chunk: dict[str, Any]) -> dict[str, Any]:
        for choice in chunk.get("choices") or []:
            delta = choice.get("delta") or {}
            delta.pop("extra_content", None)
            if self.started:
                delta.pop("role", None)   # once is enough
            self.started = True
            for call in delta.get("tool_calls") or []:
                call.setdefault("index", self.calls)          # without a number: a new call, complete in one piece
                self.calls = max(self.calls, call["index"] + 1)
            if self.calls and choice.get("finish_reason") == "stop":
                choice["finish_reason"] = "tool_calls"
        return chunk


class OpenAICompatProvider(HttpProvider):
    def __init__(self, config):
        super().__init__(config, headers={"Authorization": f"Bearer {config.api_key}"})

    def _prepare(self, body: dict[str, Any]) -> dict[str, Any]:
        """The client's request, adjusted to this model's habits (see catalog.py)."""
        spec = catalog.find(self.name, body["model"])
        out = dict(body)
        if self.name == "gemini":
            out = {k: v for k, v in body.items() if k in GEMINI_KNOWS and v is not None}
            out["messages"] = _sign_tool_calls(body["messages"])
        effort = spec.effort_for(out.pop("reasoning_effort", None))
        if effort and self.name == "openrouter":
            out["reasoning"] = {"effort": effort}
        elif effort:
            out["reasoning_effort"] = effort
        for field in ("max_tokens", "max_completion_tokens"):
            if out.get(field):
                out[field] = spec.output_limit(out[field], effort)
        return out

    def _check(self, data: dict[str, Any]) -> dict[str, Any]:
        """Catch errors that arrive with a "200 OK", and fix up the token counts."""
        if data.get("error"):
            err = data["error"] if isinstance(data["error"], dict) else {"message": data["error"]}
            code = err.get("code")
            raise ProviderError(self.name, f"error in reply: {err.get('message')}",
                                status=code if isinstance(code, int) else None)
        usage = data.get("usage")
        if usage and usage.get("total_tokens"):
            # Gemini leaves its thinking tokens out of completion_tokens but includes them
            # in the total, and charges for them. OpenAI's rule is prompt + completion =
            # total, so we restore that. Otherwise budgets would miss real cost.
            prompt, answer = usage.get("prompt_tokens") or 0, usage.get("completion_tokens") or 0
            hidden = usage["total_tokens"] - prompt - answer
            if hidden > 0:
                usage["completion_tokens"] = answer + hidden
                usage.setdefault("completion_tokens_details", {})["reasoning_tokens"] = hidden
        return data

    async def chat(self, body: dict[str, Any]) -> dict[str, Any]:
        data = self._check(await self._post("chat/completions",
                                            {**self._prepare(body), "stream": False}))
        if not data.get("choices"):
            raise ProviderError(self.name, "reply has no choices")
        for choice in data["choices"]:
            message = choice.get("message") or {}
            message.pop("extra_content", None)
            if message.get("tool_calls") and choice.get("finish_reason") == "stop":
                choice["finish_reason"] = "tool_calls"
        return data

    async def stream(self, body: dict[str, Any]) -> AsyncGenerator[dict[str, Any]]:
        # include_usage asks the provider to send its token counts.
        payload = {**self._prepare(body), "stream": True, "stream_options": {"include_usage": True}}
        tidier = _StreamTidier()
        async for chunk in self._post_stream("chat/completions", payload):
            yield tidier.tidy(self._check(chunk))
