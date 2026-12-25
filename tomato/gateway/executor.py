"""Calling providers with retries, backoff, fallback and the circuit breaker.

For each model in the chain (best first; see routing.py):

  1. Chaos header names it?      -> pretend it failed, move on.
  2. Asked for a break?          -> skip it instantly, move on (see rests.py).
  3. Circuit breaker open?       -> skip it instantly, move on.
  4. Call it. What happened?
       success                   -> done.
       busy (429)                -> let this MODEL rest as long as it asks, move on. Only if
                                    it asks for a moment, wait and try the same one again.
       broken (5xx)              -> wait a little (backoff), try the SAME one once
                                    more, then move on.
       timeout                   -> move on (we have waited long enough already).
       "bad request" (400)       -> get ONE second opinion from the next provider. If
                                    it refuses too, the request really is bad: stop
                                    and tell the client.
       anything else             -> move on.
     "Move on" also skips the company's other models, unless only this one was the problem.

If nobody was left, there are two last resorts, because failing without having tried is worse:
the providers whose breaker was open, and a short nap until the first resting model is back.

Every step is written down as an `Attempt`. Those become the trace (M7) and
the X-Tomato-Attempts / X-Tomato-Fallback response headers.
"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any, TypeVar

from tomato import catalog
from tomato.config import Settings
from tomato.gateway.background import start_task
from tomato.gateway.breaker import CircuitBreaker
from tomato.gateway.latency import LatencyTracker
from tomato.gateway.lookout import Look, Lookout
from tomato.gateway.rests import RestingModels
from tomato.gateway.routing import Target
from tomato.providers import ProviderError
from tomato.providers.base import queue_time_s

T = TypeVar("T")

# What we saw at the kitchens is good for the first call. After a failed one, we look again.
LOOK_AGAIN_S = 0.1

# A model asked to think hard may stay silent for a while without being broken.
THINKING_PATIENCE = 4


@dataclass
class Attempt:
    provider: str
    model: str
    ok: bool
    latency_ms: int = 0
    status: int | None = None
    error: str | None = None
    reason: str | None = None  # "chaos", "resting", "circuit_open", "last_resort"
    queued_ms: int | None = None  # part of latency_ms: the wait for a free place (slots.py)
    then_waited_ms: int | None = None  # the pause before trying the same provider again

    def as_dict(self) -> dict[str, Any]:
        return {k: v for k, v in self.__dict__.items() if v is not None}


class ClientRequestError(Exception):
    """The request itself is invalid; no provider will accept it."""

    def __init__(self, error: ProviderError, attempts: list[Attempt]):
        super().__init__(str(error))
        self.error = error
        self.attempts = attempts


class AllProvidersFailed(Exception):
    def __init__(self, attempts: list[Attempt], back_in_s: float | None = None):
        super().__init__("all providers failed")
        self.attempts = attempts
        self.back_in_s = back_in_s  # when the first resting model is back, if any rests


def parse_chaos(header: str | None) -> set[str]:
    """'fail-provider=gemini'  ->  {'gemini'}.
    Also accepts several: 'fail-provider=gemini,anthropic' or '...; fail-provider=x'."""
    names: set[str] = set()
    for directive in (header or "").lower().split(";"):
        key, _, value = directive.partition("=")
        if key.strip() == "fail-provider":
            names.update(v.strip(" \"'") for v in value.split(","))
    return names - {""}


def backoff_seconds(attempt_no: int, settings: Settings, retry_after_s: float | None) -> float:
    """Exponential backoff with "full jitter".

    attempt 0 -> up to 0.2 s, attempt 1 -> up to 0.4 s, ... capped at 2 s.
    The random part (jitter) matters: if 100 requests fail together and all
    retry after exactly 0.2 s, they hit the provider together again. Random
    waits spread them out.
    If the provider told us how long to wait (Retry-After), we respect it,
    but never wait longer than the cap; beyond that, falling back is better.
    """
    cap = settings.backoff_max_ms / 1000
    if retry_after_s is not None:
        return min(retry_after_s, cap)
    return random.uniform(0, min(cap, settings.backoff_base_ms / 1000 * (2**attempt_no)))


def _has_words(chunk: dict[str, Any]) -> bool:
    """Does this chunk carry anything besides "the assistant is about to speak"?"""
    if chunk.get("usage"):
        return True
    return any(
        choice.get("finish_reason") or any(v for k, v in (choice.get("delta") or {}).items() if k != "role")
        for choice in chunk.get("choices") or []
    )


class Executor:
    def __init__(self, state: Any):  # app.state, see gateway/app.py
        self.settings: Settings = state.settings
        self.breaker: CircuitBreaker = state.breaker
        self.rests: RestingModels = state.rests
        self.lookout: Lookout = state.lookout
        self.latency: LatencyTracker = state.latency
        self.background: set[asyncio.Task] = state.background
        self.last_look: Look | None = None
        # Seconds this request has spent waiting for others (providers, and pauses before a
        # retry). The rest of its time is our own overhead. One Executor serves one request.
        self.outside_s = 0.0

    async def look_around(self) -> Look:
        self.last_look = await self.lookout.look()
        return self.last_look

    async def _what_we_know(self) -> Look:
        if self.last_look and time.monotonic() - self.last_look.at < LOOK_AGAIN_S:
            return self.last_look
        return await self.look_around()

    async def _run(
        self, targets: list[Target], chaos: set[str], call: Callable[[Target], Awaitable[T]]
    ) -> tuple[Target, T, list[Attempt]]:
        attempts: list[Attempt] = []
        given_up: set[str] = set()  # companies that can't help with this request
        skipped: list[Target] = []  # because their circuit is open
        resting: list[tuple[float, Target]] = []  # busy models, and in how many seconds they are back
        refused: ProviderError | None = None  # the first "bad request" answer we got

        async def attempt(target: Target) -> tuple[T] | None:
            """(value,) on success, None to move on to the next model."""
            nonlocal refused
            try:
                return (await self._try_provider(target, call, attempts),)
            except ProviderError as e:
                if e.is_client_error:
                    if refused is not None:  # two companies agree: it IS the request
                        raise ClientRequestError(refused, attempts) from e
                    refused = e
                if e.is_busy:
                    resting.append((e.rests_s, target))
                if not e.only_this_model:
                    given_up.add(target.provider.name)
                return None

        for target in targets:
            name = target.provider.name
            if name in given_up:
                continue
            if name in chaos:
                # A test. The shared circuit breaker doesn't hear of it: other teams must not notice.
                attempts.append(
                    Attempt(
                        name,
                        target.model,
                        ok=False,
                        status=503,
                        error="forced failure (X-Tomato-Chaos)",
                        reason="chaos",
                    )
                )
                given_up.add(name)
                continue
            look = await self._what_we_know()
            if left := look.seconds_to_rest(target.label):
                attempts.append(Attempt(name, target.model, ok=False, reason="resting"))
                resting.append((left, target))
            elif not await self.breaker.admit(name, look.open_until.get(name)):
                attempts.append(Attempt(name, target.model, ok=False, reason="circuit_open"))
                skipped.append(target)
                given_up.add(name)
            elif done := await attempt(target):
                return target, done[0], attempts

        back_in_s, first_back = min(resting, key=lambda r: r[0], default=(0.0, None))
        if first_back and back_in_s <= self.settings.backoff_max_ms / 1000:
            skipped.append(first_back)
        for target in skipped:
            if target is first_back:
                self.outside_s += back_in_s
                await asyncio.sleep(back_in_s)
            attempts.append(Attempt(target.provider.name, target.model, ok=False, reason="last_resort"))
            if done := await attempt(target):
                return target, done[0], attempts

        if refused is not None:
            raise ClientRequestError(refused, attempts)
        raise AllProvidersFailed(attempts, back_in_s if first_back else None)

    async def _try_provider(self, target: Target, call: Callable[[Target], Awaitable[T]], attempts: list[Attempt]) -> T:
        """Try one provider, with retries. Raises the last ProviderError if it gives up."""
        name = target.provider.name
        for attempt_no in range(self.settings.max_attempts_per_provider):
            started = time.perf_counter()
            queue_time_s.set(0)
            try:
                value = await call(target)
            except Exception as e:  # noqa: BLE001
                # Anything that isn't a ProviderError (e.g. the provider sent broken JSON)
                # is that provider failing, not a crash of the whole request.
                self.outside_s += time.perf_counter() - started
                err = (
                    e
                    if isinstance(e, ProviderError)
                    else ProviderError(name, f"unexpected error: {e!r}", retry_same=False)
                )
                attempts.append(
                    Attempt(
                        name,
                        target.model,
                        ok=False,
                        status=err.status,
                        latency_ms=int((time.perf_counter() - started) * 1000),
                        queued_ms=int(queue_time_s.get() * 1000) or None,
                        error=str(err)[:600],
                    )
                )
                if err.counts_against_provider:
                    now_open = await self.breaker.record_failure(name)
                else:
                    now_open = False
                    await self.breaker.release_probe(name)
                last_try = attempt_no + 1 >= self.settings.max_attempts_per_provider
                # Asked to wait longer than we would: trying again now would be useless.
                too_long = (err.retry_after_s or 0) > self.settings.backoff_max_ms / 1000
                if not err.retry_same or err.is_client_error or now_open or last_try or too_long:
                    if err.is_busy:
                        err.rests_s = await self.rests.rest(target.label, err.retry_after_s)
                    raise err from (None if err is e else e)
                pause = backoff_seconds(attempt_no, self.settings, err.retry_after_s)
                attempts[-1].then_waited_ms = int(pause * 1000)
                self.outside_s += pause
                await asyncio.sleep(pause)
            else:
                took = time.perf_counter() - started
                self.outside_s += took
                ms = int(took * 1000)
                attempts.append(
                    Attempt(
                        name, target.model, ok=True, latency_ms=ms, queued_ms=int(queue_time_s.get() * 1000) or None
                    )
                )
                start_task(self.background, self._note_success(target, ms))
                return value
        raise AssertionError("unreachable: the last try either returns or raises")

    async def _note_success(self, target: Target, ms: int) -> None:
        """The answer doesn't have to wait until this is written down."""
        await asyncio.gather(self.breaker.record_success(target.provider.name), self.latency.record(target.label, ms))

    # ---- the two kinds of call ----

    def _time_limit(self, normal_s: float, target: Target, body: dict[str, Any]) -> float:
        effort = catalog.find(target.provider.name, target.model).effort_for(body.get("reasoning_effort"))
        return normal_s * (THINKING_PATIENCE if catalog.thinks_hard(effort) else 1)

    async def chat(
        self, targets: list[Target], chaos: set[str], body: dict[str, Any]
    ) -> tuple[Target, dict[str, Any], list[Attempt]]:
        async def call(t: Target) -> dict[str, Any]:
            limit = self._time_limit(self.settings.provider_timeout_s, t, body)
            try:
                async with asyncio.timeout(limit):
                    return await t.provider.chat({**body, "model": t.model})
            except TimeoutError:
                raise ProviderError(t.provider.name, f"no answer within {limit:g}s", retry_same=False) from None

        return await self._run(targets, chaos, call)

    async def open_stream(
        self, targets: list[Target], chaos: set[str], body: dict[str, Any]
    ) -> tuple[Target, tuple[list[dict], AsyncGenerator[dict]], list[Attempt]]:
        """Start a stream and wait for its first WORDS. Returns the chunks received so far
        plus the still-running stream.

        We can only switch providers while the client has received nothing. Some providers
        first send an empty "I'm starting" chunk and only then fail, so we hold everything
        back until there is something worth sending.
        """

        async def call(t: Target) -> tuple[list[dict], AsyncGenerator[dict]]:
            limit = self._time_limit(self.settings.first_chunk_timeout_s, t, body)
            stream = t.provider.stream({**body, "model": t.model})
            early: list[dict] = []
            try:
                async with asyncio.timeout(limit):
                    async for chunk in stream:
                        early.append(chunk)
                        if _has_words(chunk):
                            return early, stream
                raise ProviderError(t.provider.name, "empty stream")
            except TimeoutError:
                await stream.aclose()
                raise ProviderError(t.provider.name, f"no words within {limit:g}s", retry_same=False) from None
            except BaseException:
                await stream.aclose()
                raise

        return await self._run(targets, chaos, call)
