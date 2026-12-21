"""Builds provider adapter objects from the settings."""

from tomato.config import Settings
from tomato.providers.anthropic import AnthropicProvider
from tomato.providers.base import Provider, ProviderError, Usage
from tomato.providers.mock import MockProvider
from tomato.providers.openai_compat import OpenAICompatProvider

ADAPTERS = {
    "openai_compat": OpenAICompatProvider,
    "anthropic": AnthropicProvider,
    "mock": MockProvider,
}


def build_providers(settings: Settings) -> dict[str, Provider]:
    """Return {"gemini": <adapter>, "anthropic": <adapter>, ...} for every
    provider that has a key configured."""
    return {
        cfg.name: ADAPTERS[cfg.kind](cfg, settings.provider_timeout_s)
        for cfg in settings.providers()
    }


__all__ = ["Provider", "ProviderError", "Usage", "build_providers"]
