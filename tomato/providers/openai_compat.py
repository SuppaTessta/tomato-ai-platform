"""Adapter for providers that already speak the OpenAI format: Gemini (through
Google's OpenAI-compatible address) and OpenRouter.

"Compatible" is never 100%. This adapter smooths over three differences:
  * how you ask for more or less thinking,
  * hidden thinking using up the client's max_tokens,
  * Gemini not mentioning its thinking tokens in completion_tokens.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Any

from tomato import catalog
from tomato.providers.base import HttpProvider, ProviderError


class OpenAICompatProvider(HttpProvider):
    def __init__(self, config):
        super().__init__(config, headers={"Authorization": f"Bearer {config.api_key}"})

    def _prepare(self, body: dict[str, Any]) -> dict[str, Any]:
        """The client's request, adjusted to this model's habits (see catalog.py)."""
        spec = catalog.find(self.name, body["model"])
        out = dict(body)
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
        return data

    async def stream(self, body: dict[str, Any]) -> AsyncGenerator[dict[str, Any]]:
        # include_usage asks the provider to send its token counts in a final chunk.
        payload = {**self._prepare(body), "stream": True, "stream_options": {"include_usage": True}}
        async for chunk in self._post_stream("chat/completions", payload):
            yield self._check(chunk)
