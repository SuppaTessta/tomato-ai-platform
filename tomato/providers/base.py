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

# Status codes where trying again (or trying another provider) can help.
# 429 = rate limited, 408 = request timeout, 5xx = the provider's server broke.
RETRYABLE_STATUSES = {408, 409, 425, 429, 500, 502, 503, 504}


class ProviderError(Exception):
    """Raised when a provider call fails.

    `retryable` tells the router whether falling back to another provider makes
    sense. A 400 (bad request) is our fault or the client's: another provider
    would reject it too, so it is NOT retryable. A 429 or 503 is the provider's
    problem, so it IS retryable.
    """

    def __init__(self, provider: str, message: str, status: int | None = None,
                 retryable: bool = True):
        super().__init__(f"[{provider}] {message}")
        self.provider = provider
        self.status = status
        self.retryable = retryable


def error_from_status(provider: str, status: int, body: str) -> ProviderError:
    return ProviderError(provider, f"HTTP {status}: {body[:300]}", status=status,
                         retryable=status in RETRYABLE_STATUSES)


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
