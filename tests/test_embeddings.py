"""What we send to Google's embedding service, and what we make of its answer.
The pretend service answers as https://ai.google.dev/api/embeddings describes."""

import json
import math

import httpx
import pytest

from tomato.config import Settings
from tomato.embeddings import SIZE, GeminiEmbedder, MockEmbedder

GOOGLE = Settings().gemini_native_url


def pretend(embedder, reply, status=200):
    seen = []

    def answer(request):
        seen.append((request.url.path, request.headers["x-goog-api-key"], json.loads(request.content)))
        return httpx.Response(status, json=reply)
    embedder.client = httpx.AsyncClient(base_url=embedder.client.base_url, headers=embedder.client.headers,
                                        transport=httpx.MockTransport(answer))
    return seen


async def test_the_request_and_the_answer():
    e = GeminiEmbedder("secret", "gemini-embedding-2", GOOGLE)
    seen = pretend(e, {"embedding": {"values": [0.5] * 3072}, "usageMetadata": {"promptTokenCount": 9}})
    values, tokens = await e.embed("Where is my order?")
    path, key, body = seen[0]
    assert path == "/v1beta/models/gemini-embedding-2:embedContent" and key == "secret"
    assert body["content"]["parts"] == [{"text": "task: sentence similarity | query: Where is my order?"}]
    assert body["embedContentConfig"] == {"outputDimensionality": SIZE}
    assert len(values) == SIZE and math.isclose(sum(v * v for v in values), 1) and tokens == 9


async def test_the_older_model_is_told_the_task_in_a_field():
    e = GeminiEmbedder("secret", "gemini-embedding-001", GOOGLE)
    seen = pretend(e, {"embedding": {"values": [1.0] * SIZE}})
    assert (await e.embed("Hi"))[1] >= 1                      # no token count in the answer: estimated
    assert seen[0][2]["embedContentConfig"]["taskType"] == "SEMANTIC_SIMILARITY"
    assert seen[0][2]["content"]["parts"] == [{"text": "Hi"}]


@pytest.mark.parametrize("reply, status", [({"error": {"message": "bad key"}}, 403), ({}, 200),
                                           ({"embedding": {"values": [0.0] * SIZE}}, 200),
                                           ({"embedding": {"values": [1.0] * 10}}, 200)])
async def test_unusable_answers_raise(reply, status):
    e = GeminiEmbedder("secret", "gemini-embedding-2", GOOGLE)
    pretend(e, reply, status)
    with pytest.raises((httpx.HTTPError, KeyError, ValueError)):
        await e.embed("Hi")


async def test_the_mock_knows_common_words():
    async def closeness(a, b):
        (x, _), (y, _) = await MockEmbedder().embed(a), await MockEmbedder().embed(b)
        return sum(p * q for p, q in zip(x, y, strict=True))
    assert await closeness("cancel my order", "Please cancel the order") > 0.8 > await closeness("cancel my order", "spicy pizza")
