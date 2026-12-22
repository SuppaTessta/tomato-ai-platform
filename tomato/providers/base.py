"""The common shape every provider adapter follows.

Inside the platform we speak ONE language: the OpenAI chat-completions format.
Every adapter's job is to translate between that format and its provider's own
API. That way the rest of the code (routing, caching, budgets) never needs to
know which company actually answered.
"""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from contextlib import contextmanager
from typing import Any, AsyncIterator

import httpx

from tomato.config import ProviderConfig

# ---------- What went wrong, and what should we do about it? ----------
#
# 1. "Busy or hiccup": try the SAME provider again after a short wait.
#    429 = rate limited, 5xx = their server broke, 529 = Anthropic "overloaded".
RETRY_SAME_STATUSES = {408, 409, 425, 429, 500, 502, 503, 504, 529}
# 2. "I can't accept this request": 400 = bad request, 413 = too large, 422 = invalid.
#    Usually the client's mistake, but sometimes just this provider being picky, so the
#    executor asks one other provider before blaming the client.
CLIENT_ERROR_STATUSES = {400, 413, 422}
# 3. Anything else (401/403 = OUR key is wrong, 404 = no such model): retrying the same
#    provider can't help, so go straight to the next one.

# Some providers say "400 bad request" when the real problem is OUR account.
_OUR_ACCOUNT_PHRASES = ("api key", "credit balance")


class ProviderError(Exception):
    """Raised when a provider call fails. The executor reads the properties below to
    decide what to do next."""

    def __init__(self, provider: str, message: str, status: int | None = None,
                 retry_same: bool = True, retry_after_s: float | None = None):
        super().__init__(f"[{provider}] {message}")
        self.provider = provider
        self.status = status
        self.retry_same = retry_same
        self.retry_after_s = retry_after_s

    @property
    def is_client_error(self) -> bool:
        return self.status in CLIENT_ERROR_STATUSES

    @property
    def counts_against_provider(self) -> bool:
        """Is this a sign that the provider is unhealthy? A bad request or a misspelled
        model name is not. If those counted, one team's buggy app could open the circuit
        breaker and take a healthy provider away from all 40 teams."""
        return not self.is_client_error and self.status != 404


def _parse_retry_after(value: str | None) -> float | None:
    """Providers sometimes say how long to wait ('Retry-After: 2'). We only
    understand the plain-seconds form; anything else is ignored."""
    try:
        return float(value) if value is not None else None
    except ValueError:
        return None


def error_from_status(provider: str, status: int, body: str,
                      retry_after: str | None = None) -> ProviderError:
    message = f"HTTP {status}: {body[:300]}"
    if status == 400 and any(p in body.lower() for p in _OUR_ACCOUNT_PHRASES):
        status = 403
    return ProviderError(provider, message, status=status,
                         retry_same=status in RETRY_SAME_STATUSES or status >= 500,
                         retry_after_s=_parse_retry_after(retry_after))


class Provider(ABC):
    def __init__(self, config: ProviderConfig):
        self.config = config
        self.name = config.name

    @abstractmethod
    async def chat(self, body: dict[str, Any]) -> dict[str, Any]:
        """Send a non-streaming request. Return an OpenAI-format response dict
        that includes a "usage" field."""

    @abstractmethod
    def stream(self, body: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        """Send a streaming request. Yield OpenAI-format chunk dicts. The last
        chunk carries "usage"."""

    async def aclose(self) -> None:
        """Release network connections (called when the service shuts down)."""


class HttpProvider(Provider):
    """Shared plumbing for providers we reach over HTTP."""

    # Longest silence we accept in the MIDDLE of a stream. (How long to wait for an
    # answer to start is decided by the executor.)
    STREAM_SILENCE_S = 60.0

    def __init__(self, config: ProviderConfig, headers: dict[str, str]):
        super().__init__(config)
        # One client per provider, reused for every request. It keeps connections open
        # ("keep-alive"), which saves setting up a new encrypted connection each time.
        self.client = httpx.AsyncClient(
            base_url=config.base_url.rstrip("/") + "/", headers=headers,
            timeout=httpx.Timeout(None, connect=5.0),
            limits=httpx.Limits(max_connections=200, max_keepalive_connections=50))

    @contextmanager
    def _network_errors(self):
        """Turn network trouble into a ProviderError."""
        try:
            yield
        except httpx.TimeoutException as e:
            # We have already waited long enough: next provider, not the same one again.
            raise ProviderError(self.name, f"timeout: {e!r}", retry_same=False) from e
        except httpx.TransportError as e:
            raise ProviderError(self.name, f"network error: {e!r}") from e

    async def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        with self._network_errors():
            resp = await self.client.post(path, json=payload)
        if resp.status_code >= 400:
            raise error_from_status(self.name, resp.status_code, resp.text,
                                    resp.headers.get("retry-after"))
        return resp.json()

    async def _post_stream(self, path: str, payload: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        """Yield each event of a streamed reply.

        Server-Sent Events are plain text lines like  data: {...}
        with "data: [DONE]" at the end (OpenAI style).
        """
        request = self.client.build_request(
            "POST", path, json=payload, timeout=httpx.Timeout(self.STREAM_SILENCE_S, connect=5.0))
        with self._network_errors():
            resp = await self.client.send(request, stream=True)
            try:
                if resp.status_code >= 400:
                    text = (await resp.aread()).decode(errors="replace")
                    raise error_from_status(self.name, resp.status_code, text,
                                            resp.headers.get("retry-after"))
                async for line in resp.aiter_lines():
                    data = line[5:].strip() if line.startswith("data:") else ""
                    if data == "[DONE]":
                        return
                    if data:
                        yield json.loads(data)
            finally:
                await resp.aclose()

    async def aclose(self) -> None:
        await self.client.aclose()
