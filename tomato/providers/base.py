"""The common shape every provider adapter follows.

Inside the platform we speak ONE language: the OpenAI chat-completions format.
Every adapter's job is to translate between that format and its provider's own
API. That way the rest of the code (routing, caching, budgets) never needs to
know which company actually answered.
"""

from __future__ import annotations

import asyncio
import json
import re
from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import aclosing, asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import Any

import httpx
from httpx_aiohttp import AiohttpTransport

from tomato import catalog
from tomato.config import ProviderConfig
from tomato.providers.pieces import ReplyCollector, cut, has_words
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

    def __init__(
        self,
        provider: str,
        message: str,
        status: int | None = None,
        retry_same: bool = True,
        retry_after_s: float | None = None,
        is_crowded: bool = False,
        is_silent: bool = False,
        is_thinking: bool = False,
    ):
        super().__init__(f"[{provider}] {message}")
        self.provider = provider
        self.status = status
        self.retry_same = retry_same
        self.retry_after_s = retry_after_s
        # Too many of our questions at the same MOMENT (see slots.py), not too many per minute.
        self.is_crowded = is_crowded
        self.is_silent = is_silent  # our patience was over before its first or its last words came
        self.is_thinking = is_thinking  # it has begun to work, and we asked it to think. We only didn't want to wait
        self.rests_s = 0.0  # set by the executor: how long we leave this model alone

    @property
    def is_client_error(self) -> bool:
        return self.status in CLIENT_ERROR_STATUSES

    @property
    def is_busy(self) -> bool:
        """Our allowance for this one model is used up. The company itself is fine."""
        return self.status == 429 and not self.is_crowded

    @property
    def only_this_model(self) -> bool:
        """Could another model of the same company do better? Yes, if this one is busy, overloaded,
        silent or doesn't exist. No, if the company is down, full or doesn't like our key."""
        return self.is_silent or (self.status in (404, 429, 503, 529) and not self.is_crowded)

    @property
    def counts_against_provider(self) -> bool:
        """Is this a sign that the provider is unhealthy? A bad request, a misspelled model
        name or a used-up allowance is not. If those counted, one team's buggy app could open
        the circuit breaker and take a healthy provider away from all 40 teams. Five hard questions could, too."""
        return not self.is_client_error and self.status not in (404, 429) and not self.is_thinking


# Google doesn't send a Retry-After header, but writes "Please retry in 34.07s." into its answer.
_WAIT = re.compile(r'(?:"retryDelay"\s*:\s*"|retry in )((?:[\d.]+(?:ms|h|m|s))+)', re.IGNORECASE)
_SECONDS = {"h": 3600, "m": 60, "s": 1, "ms": 0.001}


def _parse_retry_after(header: str | None, body: str) -> float | None:
    """How many seconds does the provider want us to wait? None if it doesn't say so clearly."""
    if header is not None:
        try:
            return float(header)
        except ValueError:
            return None  # the other allowed form, a date: nobody uses it here
    found = _WAIT.search(body)
    if not found:
        return None
    parts = re.findall(r"(\d+(?:\.\d+)?)(ms|h|m|s)", found.group(1), re.IGNORECASE)
    return sum(float(number) * _SECONDS[unit.lower()] for number, unit in parts)


def error_from_status(provider: str, status: int, body: str, retry_after: str | None = None) -> ProviderError:
    message = f"HTTP {status}: {body[:600]}"
    if status == 400 and any(p in body.lower() for p in _OUR_ACCOUNT_PHRASES):
        status = 403
    return ProviderError(
        provider,
        message,
        status=status,
        retry_same=status in RETRY_SAME_STATUSES or status >= 500,
        retry_after_s=_parse_retry_after(retry_after, body),
        is_crowded=status == 429 and "concurrent" in body.lower(),
    )


class Provider(ABC):
    def __init__(self, config: ProviderConfig):
        self.config = config
        self.name = config.name

    @abstractmethod
    def stream(self, body: dict[str, Any]) -> AsyncGenerator[dict[str, Any]]:
        """Ask, and yield the answer as OpenAI-format chunk dicts. The last chunk carries "usage"."""

    async def chat(self, body: dict[str, Any]) -> dict[str, Any]:
        """Ask, and return the whole answer in OpenAI's format, with its "usage".

        We ask the company for a stream in this case, too. Without one, a long answer that is being written and a
        company that hangs look the same for a whole minute: silence."""
        reply, silent = ReplyCollector(), True
        async with aclosing(self.stream(body)) as chunks:
            async for chunk in chunks:
                reply.add(chunk)
                if silent and has_words(chunk):
                    silent = False
                    progress.get()("begun")
        if not reply.finish_reason:
            raise ProviderError(self.name, "the answer broke off in the middle")
        return reply.whole()

    def longest_queue_s(self) -> float:
        """How long a question may wait at our door before it is sent."""
        return 0.0

    async def aclose(self) -> None:  # noqa: B027  (not every company needs it)
        """Release network connections (called when the service shuts down)."""


QUEUE_S = 10.0  # who hasn't got a place by then is sent to the next company
# How long the last request of this task waited for a free place. The executor writes it down.
queue_time_s: ContextVar[float] = ContextVar("queue_time_s", default=0.0)
# Hears how far a question of this task has come: "queued" at our own door, "sent" to the company, "accepted" when it
# starts to work, "begun" when the first words are here. With that, the executor decides how long the company may take.
progress: ContextVar[Callable[[str], None]] = ContextVar("progress", default=lambda step: None)


class HttpProvider(Provider):
    """Shared plumbing for providers we reach over HTTP."""

    # Longest silence we accept in the MIDDLE of a stream. (How long to wait for an
    # answer to start is decided by the executor.)
    STREAM_SILENCE_S = 60.0

    def __init__(self, config: ProviderConfig, headers: dict[str, str]):
        super().__init__(config)
        # One client per provider, reused for every request. It keeps connections open for a minute
        # ("keep-alive"), which saves the next request a long handshake. httpx is what we talk to;
        # its engine underneath is aiohttp, because with 50 streams at once httpx' own engine
        # (httpcore) needs twice the computing time.
        self.client = httpx.AsyncClient(
            base_url=config.base_url.rstrip("/") + "/",
            headers=headers,
            timeout=httpx.Timeout(None, connect=5.0),
            transport=AiohttpTransport(limits=httpx.Limits(max_connections=200, keepalive_expiry=60)),
        )
        self.slots = Slots()

    def longest_queue_s(self) -> float:
        return QUEUE_S

    def _ask(self, body: dict[str, Any]) -> AsyncGenerator[dict[str, Any]]:
        """What is different at every company: how to ask, and how to read the answer."""
        raise NotImplementedError

    def stream(self, body: dict[str, Any]) -> AsyncGenerator[dict[str, Any]]:
        """A company stops an answer at the app's max_tokens. But a model that thinks got more room than that, for its notes
        (see catalog.py), and it may fill it with words. Then nobody but us can stop it."""
        answer, spec = self._ask(body), catalog.find(self.name, body["model"])
        limit = body.get("max_completion_tokens") or body.get("max_tokens")
        if limit and spec.output_limit(limit, spec.effort_for(body.get("reasoning_effort"))) > limit:
            return cut(answer, limit * spec.letters_per_token)
        return answer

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
                try:
                    if refused > 1:
                        await asyncio.sleep(0.1 * 2 ** (refused - 2))
                    await self.slots.take(at_the_front=refused > 0)
                except asyncio.CancelledError:
                    self.slots.invite()  # we give up. Now it is the turn of the next one in the queue
                    raise
        except TimeoutError:
            raise ProviderError(
                self.name, f"no free place within {QUEUE_S:g} s", status=429, retry_same=False, is_crowded=True
            ) from None

    @asynccontextmanager
    async def _send(self, path: str, payload: dict[str, Any]) -> AsyncIterator[httpx.Response]:
        """Waits for a free place at the company, sends, and hands out the reply once it begins.
        The place is ours until the end of the `async with`: until the whole answer is read."""
        clock = asyncio.get_running_loop().time
        started, refused = clock(), 0
        while True:
            progress.get()("queued")
            await self._wait_for_a_place(started + QUEUE_S, refused)
            queue_time_s.set(clock() - started)
            progress.get()("sent")
            try:
                with self._network_errors():
                    resp = await self.client.send(
                        self.client.build_request(
                            "POST", path, json=payload, timeout=httpx.Timeout(self.STREAM_SILENCE_S, connect=5.0)
                        ),
                        stream=True,
                    )
                    if resp.status_code < 400:
                        break
                    text = (await resp.aread()).decode(errors="replace")
                error = error_from_status(self.name, resp.status_code, text, resp.headers.get("retry-after"))
                if not error.is_crowded:
                    raise error
            except BaseException:
                self.slots.give_back()
                raise
            self.slots.sent_away()  # now we know how many places there are
            refused += 1
        try:
            yield resp
        finally:
            await resp.aclose()
            self.slots.give_back()

    async def _post_stream(self, path: str, payload: dict[str, Any]) -> AsyncGenerator[dict[str, Any]]:
        """Yield each event of a streamed reply.

        Server-Sent Events are plain text lines like  data: {...}
        with "data: [DONE]" at the end (OpenAI style).
        """
        async with self._send(path, payload) as resp:
            accepted = False
            with self._network_errors():
                async for line in resp.aiter_lines():
                    data = line[5:].strip() if line.startswith("data:") else ""
                    if data == "[DONE]":
                        return
                    if data:
                        if not accepted:
                            accepted = True
                            progress.get()("accepted")
                        yield json.loads(data)

    async def aclose(self) -> None:
        await self.client.aclose()
