"""The common shape every provider adapter follows.

Inside the platform we speak ONE language: the OpenAI chat-completions format.
Every adapter's job is to translate between that format and its provider's own
API. That way the rest of the code (routing, caching, budgets) never needs to
know which company actually answered.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import re
from abc import ABC, abstractmethod
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import Any, AsyncIterator

import httpx

from tomato.config import ProviderConfig
from tomato.providers.slots import Slots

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

    def __init__(self, provider: str, message: str, status: int | None = None, retry_same: bool = True,
                 retry_after_s: float | None = None, is_crowded: bool = False):
        super().__init__(f"[{provider}] {message}")
        self.provider = provider
        self.status = status
        self.retry_same = retry_same
        self.retry_after_s = retry_after_s
        # Too many of our questions at the same MOMENT (see slots.py), not too many per minute.
        self.is_crowded = is_crowded

    @property
    def is_client_error(self) -> bool:
        return self.status in CLIENT_ERROR_STATUSES

    @property
    def is_busy(self) -> bool:
        """Our allowance for this one model is used up. The company itself is fine."""
        return self.status == 429 and not self.is_crowded

    @property
    def only_this_model(self) -> bool:
        """Could another model of the same company do better? Yes, if this one is busy,
        overloaded or doesn't exist. No, if the company is down, full or doesn't like our key."""
        return self.status in (404, 429, 503, 529) and not self.is_crowded

    @property
    def counts_against_provider(self) -> bool:
        """Is this a sign that the provider is unhealthy? A bad request, a misspelled model
        name or a used-up allowance is not. If those counted, one team's buggy app could open
        the circuit breaker and take a healthy provider away from all 40 teams."""
        return not self.is_client_error and self.status not in (404, 429)


# Google doesn't send a Retry-After header, but writes "Please retry in 34.07s." into its answer.
_WAIT = re.compile(r'(?:"retryDelay"\s*:\s*"|retry in )((?:[\d.]+(?:ms|h|m|s))+)', re.IGNORECASE)
_SECONDS = {"h": 3600, "m": 60, "s": 1, "ms": 0.001}


def _parse_retry_after(header: str | None, body: str) -> float | None:
    """How many seconds does the provider want us to wait? None if it doesn't say so clearly."""
    if header is not None:
        try:
            return float(header)
        except ValueError:
            return None                      # the other allowed form, a date: nobody uses it here
    found = _WAIT.search(body)
    if not found:
        return None
    parts = re.findall(r"(\d+(?:\.\d+)?)(ms|h|m|s)", found.group(1), re.IGNORECASE)
    return sum(float(number) * _SECONDS[unit.lower()] for number, unit in parts)


def error_from_status(provider: str, status: int, body: str,
                      retry_after: str | None = None) -> ProviderError:
    message = f"HTTP {status}: {body[:600]}"
    if status == 400 and any(p in body.lower() for p in _OUR_ACCOUNT_PHRASES):
        status = 403
    return ProviderError(provider, message, status=status,
                         retry_same=status in RETRY_SAME_STATUSES or status >= 500,
                         retry_after_s=_parse_retry_after(retry_after, body),
                         is_crowded=status == 429 and "concurrent" in body.lower())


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


class SpreadTransport(httpx.AsyncBaseTransport):
    """Several small pools of open connections instead of one big one.

    httpcore, the library below httpx, looks through its pool several times per request, and for every
    idle connection it counts all the others again. With 50 connections that was 40% of all our
    computing time (measured on 24 Dec 2026, httpcore 1.0.9). In pools of a handful it is nothing."""

    def __init__(self, pools: int = 8, connections: int = 200):
        ssl = httpx.create_ssl_context()         # loading the certificates once is enough
        # An open connection saves the next request a long handshake, so we keep them for a minute.
        limits = httpx.Limits(max_connections=connections // pools, max_keepalive_connections=None, keepalive_expiry=60)
        self._pools = [httpx.AsyncHTTPTransport(verify=ssl, limits=limits) for _ in range(pools)]
        self._turn = itertools.cycle(self._pools)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return await next(self._turn).handle_async_request(request)

    async def aclose(self) -> None:
        for pool in self._pools:
            await pool.aclose()


QUEUE_S = 10.0         # who hasn't got a place by then is sent to the next company
# How long the last request of this task waited for a free place. The executor writes it down.
queue_time_s: ContextVar[float] = ContextVar("queue_time_s", default=0.0)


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
            timeout=httpx.Timeout(None, connect=5.0), transport=SpreadTransport())
        self.slots = Slots()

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

    async def _wait_for_a_place(self, deadline: float, refused: int) -> None:
        """Who was sent away goes to the front of the queue: they have waited longest. But if that
        happens again and again, strangers fill the place, and we knock less and less often."""
        try:
            async with asyncio.timeout_at(deadline):
                if refused > 1:
                    await asyncio.sleep(0.1 * 2 ** (refused - 2))
                await self.slots.take(at_the_front=refused > 0)
        except TimeoutError:
            raise ProviderError(self.name, f"no free place within {QUEUE_S:g} s", status=429,
                                retry_same=False, is_crowded=True) from None

    @asynccontextmanager
    async def _send(self, path: str, payload: dict[str, Any], silence_s: float | None) -> AsyncIterator[httpx.Response]:
        """Waits for a free place at the company, sends, and hands out the reply once it begins.
        The place is ours until the end of the `async with`: until the whole answer is read."""
        clock = asyncio.get_running_loop().time
        started, refused = clock(), 0
        while True:
            await self._wait_for_a_place(started + QUEUE_S, refused)
            queue_time_s.set(clock() - started)
            try:
                with self._network_errors():
                    resp = await self.client.send(self.client.build_request(
                        "POST", path, json=payload, timeout=httpx.Timeout(silence_s, connect=5.0)), stream=True)
                    if resp.status_code < 400:
                        break
                    text = (await resp.aread()).decode(errors="replace")
                error = error_from_status(self.name, resp.status_code, text, resp.headers.get("retry-after"))
                if not error.is_crowded:
                    raise error
            except BaseException:
                self.slots.give_back()
                raise
            self.slots.sent_away()               # now we know how many places there are
            refused += 1
        try:
            yield resp
        finally:
            await resp.aclose()
            self.slots.give_back()

    async def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        async with self._send(path, payload, None) as resp:
            with self._network_errors():
                return json.loads(await resp.aread())

    async def _post_stream(self, path: str, payload: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        """Yield each event of a streamed reply.

        Server-Sent Events are plain text lines like  data: {...}
        with "data: [DONE]" at the end (OpenAI style).
        """
        async with self._send(path, payload, self.STREAM_SILENCE_S) as resp:
            with self._network_errors():
                async for line in resp.aiter_lines():
                    data = line[5:].strip() if line.startswith("data:") else ""
                    if data == "[DONE]":
                        return
                    if data:
                        yield json.loads(data)

    async def aclose(self) -> None:
        await self.client.aclose()
