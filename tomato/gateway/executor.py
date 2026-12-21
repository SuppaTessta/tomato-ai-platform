"""Calling providers with retries, backoff, fallback and the circuit breaker.

For each provider in the fallback chain (best first):

  1. Chaos header names it?      -> pretend it failed, move on.
  2. Circuit breaker open?       -> skip it instantly, move on.
  3. Call it.
       success                   -> done.
       client error (400/422)    -> stop; another provider would refuse too.
       busy/broken (429/5xx/
       timeout) and tries left   -> wait (backoff), try the SAME provider again.
       otherwise                 -> move on to the next provider.

If every provider was skipped only because its breaker was open, we try them
once anyway (last resort) instead of failing without having tried anything.

Every step is written down as an `Attempt`. Those become the trace (M7) and
the X-Tomato-Attempts / X-Tomato-Fallback response headers.
"""

from __future__ import annotations

import asyncio
import random
import time
from dataclasses import dataclass
from typing import Any, AsyncIterator, Awaitable, Callable, TypeVar

from tomato.config import Settings
from tomato.gateway.breaker import CircuitBreaker
from tomato.gateway.latency import LatencyTracker
from tomato.gateway.routing import Target
from tomato.providers import ProviderError

T = TypeVar("T")


@dataclass
class Attempt:
    provider: str
    model: str
    ok: bool
    latency_ms: int = 0
    status: int | None = None
    error: str | None = None
    reason: str | None = None   # "chaos", "circuit_open", "last_resort"

    def as_dict(self) -> dict[str, Any]:
        return {k: v for k, v in self.__dict__.items() if v is not None}


class ClientRequestError(Exception):
    """The provider said the request itself is invalid. Don't fall back."""

    def __init__(self, error: ProviderError, attempts: list[Attempt]):
        super().__init__(str(error))
        self.error = error
        self.attempts = attempts


class AllProvidersFailed(Exception):
    def __init__(self, attempts: list[Attempt]):
        super().__init__("all providers failed")
        self.attempts = attempts


def parse_chaos(header: str | None) -> set[str]:
    """'fail-provider=gemini'  ->  {'gemini'}.
    Also accepts several: 'fail-provider=gemini,anthropic' or '...; fail-provider=x'."""
    names: set[str] = set()
    for directive in (header or "").split(";"):
        key, _, value = directive.partition("=")
        if key.strip().lower() == "fail-provider":
            names.update(v.strip() for v in value.split(",") if v.strip())
    return names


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
    return random.uniform(0, min(cap, settings.backoff_base_ms / 1000 * (2 ** attempt_no)))


class Executor:
    def __init__(self, settings: Settings, breaker: CircuitBreaker, latency: LatencyTracker):
        self.settings = settings
        self.breaker = breaker
        self.latency = latency

    async def _run(self, targets: list[Target], chaos: set[str],
                   call: Callable[[Target], Awaitable[T]]) -> tuple[Target, T, list[Attempt]]:
        attempts: list[Attempt] = []
        skipped_by_breaker: list[Target] = []

        for target in targets:
            name = target.provider.name
            if name in chaos:
                attempts.append(Attempt(name, target.model, ok=False, status=503,
                                        error="forced failure (X-Tomato-Chaos)", reason="chaos"))
                if self.settings.chaos_trips_breaker:
                    await self.breaker.record_failure(name)
                continue
            if not await self.breaker.allow(name):
                attempts.append(Attempt(name, target.model, ok=False, reason="circuit_open"))
                skipped_by_breaker.append(target)
                continue
            result = await self._try_provider(target, call, attempts)
            if result is not None:
                return target, result[0], attempts

        # Last resort: everything left was only skipped by open breakers.
        for target in skipped_by_breaker:
            attempts.append(Attempt(target.provider.name, target.model, ok=False,
                                    reason="last_resort"))
            result = await self._try_provider(target, call, attempts)
            if result is not None:
                return target, result[0], attempts

        raise AllProvidersFailed(attempts)

    async def _try_provider(self, target: Target, call: Callable[[Target], Awaitable[T]],
                            attempts: list[Attempt]) -> tuple[T] | None:
        """Try one provider, with retries. Returns (value,) on success, None to move on."""
        name = target.provider.name
        for attempt_no in range(self.settings.max_attempts_per_provider):
            started = time.perf_counter()
            try:
                try:
                    value = await call(target)
                except ProviderError:
                    raise
                except Exception as unexpected:  # noqa: BLE001
                    # e.g. the provider sent broken JSON. Treat it as that
                    # provider failing, not as a crash of the whole request.
                    raise ProviderError(name, f"unexpected error: {unexpected!r}",
                                        retry_same=False) from unexpected
            except ProviderError as e:
                ms = int((time.perf_counter() - started) * 1000)
                attempts.append(Attempt(name, target.model, ok=False, latency_ms=ms,
                                        status=e.status, error=str(e)[:300]))
                if e.is_client_error:
                    raise ClientRequestError(e, attempts) from e
                now_open = await self.breaker.record_failure(name)
                last_try = attempt_no + 1 >= self.settings.max_attempts_per_provider
                if not e.retry_same or now_open or last_try:
                    return None
                await asyncio.sleep(backoff_seconds(attempt_no, self.settings, e.retry_after_s))
                continue
            ms = int((time.perf_counter() - started) * 1000)
            attempts.append(Attempt(name, target.model, ok=True, latency_ms=ms))
            await self.breaker.record_success(name)
            await self.latency.record(name, ms)
            return (value,)
        return None

    # ---- the two kinds of call ----

    async def chat(self, targets: list[Target], chaos: set[str],
                   body: dict[str, Any]) -> tuple[Target, dict[str, Any], list[Attempt]]:
        async def call(t: Target) -> dict[str, Any]:
            return await t.provider.chat({**body, "model": t.model})
        return await self._run(targets, chaos, call)

    async def open_stream(self, targets: list[Target], chaos: set[str], body: dict[str, Any]
                          ) -> tuple[Target, tuple[dict, AsyncIterator[dict]], list[Attempt]]:
        """Start a stream and wait for its FIRST chunk. Fallback can only
        happen up to this point; after the first chunk reaches the client we
        are committed to this provider."""
        timeout = self.settings.first_chunk_timeout_s

        async def call(t: Target) -> tuple[dict, AsyncIterator[dict]]:
            stream = t.provider.stream({**body, "model": t.model})
            try:
                first = await asyncio.wait_for(stream.__anext__(), timeout=timeout)
            except asyncio.TimeoutError:
                await stream.aclose()
                raise ProviderError(t.provider.name, f"no first chunk within {timeout}s",
                                    retry_same=True)
            except StopAsyncIteration:
                raise ProviderError(t.provider.name, "empty stream", retry_same=True)
            return first, stream

        return await self._run(targets, chaos, call)
