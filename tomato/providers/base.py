"""The common shape every provider adapter follows.

Inside the platform we speak ONE language: the OpenAI chat-completions format.
Every adapter's job is to translate between that format and its provider's own
API. That way the rest of the code (routing, caching, budgets) never needs to
know which company actually answered.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, AsyncIterator

from tomato.config import ProviderConfig

# Errors fall into three groups, and each group gets a different reaction:
#
# 1. "Try the SAME provider again after a short wait": the provider is busy or
#    had a hiccup. 429 = rate limited, 408 = timeout, 5xx = server broke,
#    529 = Anthropic "overloaded". Network errors and timeouts also go here.
RETRY_SAME_STATUSES = {408, 409, 425, 429, 500, 502, 503, 504, 529}
# 2. "The request itself is bad": another provider would reject it too, so we
#    stop and tell the client. 400 = bad request, 413 = too large, 422 = invalid.
CLIENT_ERROR_STATUSES = {400, 413, 422}
# 3. Anything else (401/403 = OUR provider key is wrong, 404 = model missing):
#    not the client's fault, and retrying the same provider won't help, so
#    skip straight to the next provider.


class ProviderError(Exception):
    """Raised when a provider call fails. The router reads `retry_same` and
    `is_client_error` to decide what to do next."""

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


def _parse_retry_after(value: str | None) -> float | None:
    """Providers sometimes say how long to wait ('Retry-After: 2'). We only
    understand the plain-seconds form; anything else is ignored."""
    try:
        return float(value) if value is not None else None
    except ValueError:
        return None


def error_from_status(provider: str, status: int, body: str,
                      retry_after: str | None = None) -> ProviderError:
    return ProviderError(provider, f"HTTP {status}: {body[:300]}", status=status,
                         retry_same=status in RETRY_SAME_STATUSES or status >= 500,
                         retry_after_s=_parse_retry_after(retry_after))


@dataclass
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    def as_openai(self) -> dict[str, int]:
        return {"prompt_tokens": self.prompt_tokens,
                "completion_tokens": self.completion_tokens,
                "total_tokens": self.total_tokens}


class Provider(ABC):
    def __init__(self, config: ProviderConfig, timeout_s: float):
        self.config = config
        self.name = config.name
        self.timeout_s = timeout_s

    @abstractmethod
    async def chat(self, body: dict[str, Any]) -> dict[str, Any]:
        """Send a non-streaming request. Return an OpenAI-format response dict
        that includes a "usage" field."""

    @abstractmethod
    def stream(self, body: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        """Send a streaming request. Yield OpenAI-format chunk dicts. The last
        chunk carries "usage". Must raise ProviderError BEFORE yielding anything
        if the provider fails to start, so the router can still fall back."""

    async def aclose(self) -> None:
        """Release network connections (called when the service shuts down)."""
