"""Adapter for providers that already speak the OpenAI format.

Gemini (through Google's OpenAI-compatible endpoint) and OpenRouter both accept
OpenAI-style requests, so this adapter mostly passes the request through and
reads the reply.
"""

from __future__ import annotations

import json
from typing import Any, AsyncIterator

import httpx

from tomato.providers.base import Provider, ProviderError, error_from_status


class OpenAICompatProvider(Provider):
    def __init__(self, config, timeout_s):
        super().__init__(config, timeout_s)
        # One shared HTTP client per provider. It keeps connections open
        # ("keep-alive"), which saves a TLS handshake on every request.
        self.client = httpx.AsyncClient(
            base_url=config.base_url.rstrip("/") + "/",
            headers={"Authorization": f"Bearer {config.api_key}"},
            timeout=httpx.Timeout(timeout_s, connect=5.0),
        )

    async def chat(self, body: dict[str, Any]) -> dict[str, Any]:
        payload = {**body, "stream": False}
        try:
            resp = await self.client.post("chat/completions", json=payload)
        except httpx.TimeoutException as e:
            raise ProviderError(self.name, f"timeout: {e!r}", retry_same=True) from e
        except httpx.TransportError as e:
            raise ProviderError(self.name, f"network error: {e!r}", retry_same=True) from e
        if resp.status_code >= 400:
            raise error_from_status(self.name, resp.status_code, resp.text,
                                    resp.headers.get("retry-after"))
        return resp.json()

    async def stream(self, body: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        # include_usage asks the provider to send token counts in a final chunk.
        payload = {**body, "stream": True, "stream_options": {"include_usage": True}}
        request = self.client.build_request("POST", "chat/completions", json=payload)
        try:
            resp = await self.client.send(request, stream=True)
        except httpx.TimeoutException as e:
            raise ProviderError(self.name, f"timeout: {e!r}", retry_same=True) from e
        except httpx.TransportError as e:
            raise ProviderError(self.name, f"network error: {e!r}", retry_same=True) from e

        try:
            if resp.status_code >= 400:
                text = (await resp.aread()).decode(errors="replace")
                raise error_from_status(self.name, resp.status_code, text,
                                        resp.headers.get("retry-after"))
            # Server-Sent Events: the body is lines like "data: {...}".
            # A blank line separates events, and "data: [DONE]" ends the stream.
            async for line in resp.aiter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                if data:
                    yield json.loads(data)
        except httpx.TimeoutException as e:
            raise ProviderError(self.name, f"timeout mid-stream: {e!r}", retry_same=True) from e
        finally:
            await resp.aclose()

    async def aclose(self) -> None:
        await self.client.aclose()
