"""Embeddings: a text turned into a list of numbers that stands for its MEANING.

Think of a map on which every sentence has a place. "How do I cancel my order?" and "I want to
stop my order" are neighbours, "Is the pizza spicy?" lives far away. The numbers are the
coordinates of that place (768 of them, not just two). The semantic cache uses the map to find
an earlier question that means the same.

Every embedding model draws its own map, so coordinates from two models can't be compared.
"""

from __future__ import annotations

import hashlib
import math
import re
from typing import Protocol

import httpx

from tomato.config import Settings

SIZE = 768  # numbers per text; more would only make the database slower
TIMEOUT_S = 1.5  # an embedding is a shortcut: if it isn't quick, we do without


class Embedder(Protocol):
    company: str
    model: str

    async def embed(self, text: str) -> tuple[list[float], int]:
        """The place on the map, and how many tokens it cost. Raises if it doesn't work."""

    async def aclose(self) -> None: ...


def _to_size(values: list[float]) -> list[float]:
    """Keep the first 768 numbers and bring them back to length 1.

    Google's models put the most important information first, so cutting is allowed. After
    cutting, the length must be corrected, or comparing would go wrong.
    """
    if len(values) < SIZE:
        raise ValueError(f"expected at least {SIZE} numbers, got {len(values)}")
    values = values[:SIZE]
    length = math.sqrt(sum(v * v for v in values))
    if not length:
        raise ValueError("an embedding of only zeros")
    return [v / length for v in values]


class GeminiEmbedder:
    """https://ai.google.dev/api/embeddings"""

    company = "gemini"

    def __init__(self, api_key: str, model: str, url: str):
        self.model = model
        self.client = httpx.AsyncClient(base_url=url, headers={"x-goog-api-key": api_key}, timeout=TIMEOUT_S)

    async def embed(self, text: str) -> tuple[list[float], int]:
        config: dict = {"outputDimensionality": SIZE}
        if self.model == "gemini-embedding-001":
            config["taskType"] = "SEMANTIC_SIMILARITY"
        else:  # newer models are told in words what the numbers are for
            text = f"task: sentence similarity | query: {text}"
        reply = await self.client.post(
            f"models/{self.model}:embedContent",
            json={
                "model": f"models/{self.model}",
                "content": {"parts": [{"text": text}]},
                "embedContentConfig": config,
            },
        )
        reply.raise_for_status()
        data = reply.json()
        tokens = (data.get("usageMetadata") or {}).get("promptTokenCount") or max(1, len(text) // 4)
        return _to_size(data["embedding"]["values"]), int(tokens)

    async def aclose(self) -> None:
        await self.client.aclose()


class MockEmbedder:
    """For tests: texts that share many words are close together. No meaning, but predictable."""

    company = "mock"
    model = "mock-embedding"
    _SMALL_WORDS = frozenset(
        [
            "a",
            "an",
            "the",
            "i",
            "my",
            "me",
            "do",
            "does",
            "is",
            "it",
            "to",
            "of",
            "please",
            "can",
            "could",
            "you",
            "how",
            "what",
        ]
    )

    async def embed(self, text: str) -> tuple[list[float], int]:
        words = [w.rstrip("s") for w in re.findall(r"\w+", text.lower()) if w not in self._SMALL_WORDS] or ["?"]
        values = [0.0] * SIZE
        for word in words:
            values[int(hashlib.sha256(word.encode()).hexdigest(), 16) % SIZE] += 1
        return _to_size(values), len(words)

    async def aclose(self) -> None:
        return None


def build_embedder(settings: Settings) -> Embedder | None:
    """None: nobody can make embeddings. The cache then only finds questions with the same words."""
    if settings.gemini_api_key:
        return GeminiEmbedder(settings.gemini_api_key, settings.embedding_model, settings.gemini_native_url)
    return MockEmbedder() if settings.mock_provider_enabled else None
