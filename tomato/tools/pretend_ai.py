"""A pretend AI company, to try the whole platform without a key and without a bill.

  python -m tomato.tools.pretend_ai        listens on port 9000 (deploy/demo.yml starts it)

It speaks the real formats of Anthropic, Google and OpenRouter, so the platform does everything that it does
with the real ones. Only the answers are pretended. They come from a few rules (pretend_brain.py).

It can't get behind the live site by accident. No setting of the platform starts it, and it takes only one key:
the word "pretend". A platform with real keys gets a 401 here, and the real companies don't take that word.
The same word is in every id and model name that it sends.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import re
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from tomato.config import PRETEND
from tomato.embeddings import MockEmbedder
from tomato.tools.pretend_brain import Talk, Use, brain, meaning

PACE = float(os.getenv("PRETEND_PACE", "1"))  # 1 = about as slow as a real model, 0 = no waiting (for tests)


# ---------- what all companies share ----------


async def think(talk: Talk) -> str | Use:
    small = re.search("haiku|lite|free", talk.model)  # small models answer sooner
    await asyncio.sleep(PACE * (random.uniform(0.2, 0.6) if small else random.uniform(0.8, 1.8)))
    return brain(talk)


def stream(events: list[dict[str, Any]], end: str = "") -> Response:
    """Server-Sent Events, with the short pauses of somebody who is typing."""

    async def slowly() -> AsyncIterator[str]:
        for event in events:
            name = f"event: {event['type']}\n" if "type" in event else ""  # only Anthropic's events have names
            yield f"{name}data: {json.dumps(event)}\n\n"
            await asyncio.sleep(PACE * 0.03)
        yield end

    return StreamingResponse(slowly(), media_type="text/event-stream")


def pieces(text: str) -> list[str]:
    return re.findall(r"\S+\s*", text)


def text_of(content: Any) -> str:
    """All companies take a plain text as well as a list of parts."""
    return content if isinstance(content, str) else " ".join(p.get("text", "") for p in content or [])


def tokens(*things: Any) -> int:
    """The usual rule of thumb: 4 characters are one token."""
    return max(1, sum(len(json.dumps(thing, ensure_ascii=False)) for thing in things if thing) // 4)


def new_id(kind: str) -> str:
    return f"{kind}{PRETEND}{uuid.uuid4().hex[:16]}"


def only_the_word_pretend(request: Request) -> None:
    keys = [request.headers.get(name, "") for name in ("x-api-key", "x-goog-api-key", "authorization")]
    if PRETEND not in [key.removeprefix("Bearer ") for key in keys]:
        raise HTTPException(401, f"This is a pretend AI company. The only key that it takes is the word '{PRETEND}'.")


@asynccontextmanager
async def lifespan(_: FastAPI):
    print("PRETEND AI: some rules play Anthropic, Google and OpenRouter. No real model answers here.", flush=True)
    yield


app = FastAPI(title="Pretend AI", lifespan=lifespan, dependencies=[Depends(only_the_word_pretend)])


# ---------- Google and OpenRouter: both speak OpenAI's format ----------


def read_openai(body: dict[str, Any]) -> Talk:
    talk = Talk(body["model"])
    if body.get("tool_choice") != "none":
        talk.tools = {t["function"]["name"]: t["function"].get("parameters") or {} for t in body.get("tools") or []}
    for m in body["messages"]:
        match m["role"]:
            case "system" | "developer":
                talk.system += text_of(m.get("content")) + "\n"
            case "user":
                talk.user_says(text_of(m.get("content")))
            case "assistant" if m.get("tool_calls"):
                talk.used = m["tool_calls"][-1]["function"]["name"]
            case "tool":
                talk.result = text_of(m.get("content"))
    return talk


@app.post("/google/chat/completions")
@app.post("/router/chat/completions")
async def openai_format(request: Request) -> Response:
    body = await request.json()
    answer = await think(read_openai(body))
    message: dict[str, Any] = {"role": "assistant", "content": answer}
    if isinstance(answer, str):
        deltas, finish = [{**message, "content": piece} for piece in pieces(answer)], "stop"
    else:
        function = {"name": answer.tool, "arguments": json.dumps(answer.arguments, ensure_ascii=False)}
        call = {"index": 0, "id": new_id("call_"), "type": "function", "function": function}
        message.update(content=None, tool_calls=[call])
        deltas, finish = [message], "tool_calls"
    came_in, went_out = tokens(body["messages"], body.get("tools")), tokens(answer)
    usage = {"prompt_tokens": came_in, "completion_tokens": went_out, "total_tokens": came_in + went_out}
    head = {"id": new_id("chatcmpl-"), "created": int(time.time()), "model": f"{PRETEND}-{body['model']}"}
    if not body.get("stream"):
        choice = {"index": 0, "message": message, "finish_reason": finish}
        return JSONResponse({**head, "object": "chat.completion", "choices": [choice], "usage": usage})

    head["object"] = "chat.completion.chunk"
    events = [{**head, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]} for delta in deltas]
    events.append({**head, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]})
    events.append({**head, "choices": [], "usage": usage})
    return stream(events, end="data: [DONE]\n\n")


# ---------- Anthropic ----------


def read_anthropic(body: dict[str, Any]) -> Talk:
    talk = Talk(body["model"], text_of(body.get("system")))
    if body.get("tool_choice") != {"type": "none"}:
        talk.tools = {t["name"]: t["input_schema"] for t in body.get("tools") or []}
    for m in body["messages"]:
        blocks = m["content"] if isinstance(m["content"], list) else [{"type": "text", "text": m["content"]}]
        for block in blocks:
            match block["type"]:
                case "text" if m["role"] == "user":
                    talk.user_says(block["text"])
                case "tool_use":
                    talk.used = block["name"]
                case "tool_result":
                    talk.result = text_of(block["content"])
    return talk


@app.post("/anthropic/v1/messages")
async def anthropic_format(request: Request) -> Response:
    body = await request.json()
    answer = await think(read_anthropic(body))
    if isinstance(answer, str):
        block: dict[str, Any] = {"type": "text", "text": answer}
        empty, reason = {**block, "text": ""}, "end_turn"
        deltas = [{"type": "text_delta", "text": piece} for piece in pieces(answer)]
    else:
        block = {"type": "tool_use", "id": new_id("toolu_"), "name": answer.tool, "input": answer.arguments}
        empty, reason = {**block, "input": {}}, "tool_use"
        arguments = json.dumps(answer.arguments, ensure_ascii=False)
        deltas = [{"type": "input_json_delta", "partial_json": piece} for piece in pieces(arguments)]
    came_in, went_out = tokens(body["messages"], body.get("system"), body.get("tools")), tokens(answer)
    head = {"id": new_id("msg_"), "type": "message", "role": "assistant", "model": f"{PRETEND}-{body['model']}"}
    stop = {"stop_reason": reason, "stop_sequence": None}
    if not body.get("stream"):
        usage = {"input_tokens": came_in, "output_tokens": went_out}
        return JSONResponse({**head, "content": [block], **stop, "usage": usage})

    first_usage = {"input_tokens": came_in, "output_tokens": 1}
    return stream(
        [
            {"type": "message_start", "message": {**head, "content": [], "usage": first_usage}},
            {"type": "content_block_start", "index": 0, "content_block": empty},
            *[{"type": "content_block_delta", "index": 0, "delta": delta} for delta in deltas],
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": stop, "usage": {"output_tokens": went_out}},
            {"type": "message_stop"},
        ]
    )


# ---------- Google's embeddings ----------


@app.post("/google/models/{model}:embedContent")
async def embed(request: Request) -> dict[str, Any]:
    """A place on the map of meanings (see tomato/embeddings.py). The same important words get the same place."""
    text = (await request.json())["content"]["parts"][0]["text"]
    await asyncio.sleep(PACE * 0.05)
    values, _ = await MockEmbedder().embed(" ".join(meaning(text.split("| query: ")[-1])))
    return {"embedding": {"values": values}, "usageMetadata": {"promptTokenCount": tokens(text)}}


if __name__ == "__main__":
    import uvicorn

    # On all addresses, because the platform sits in another container.
    uvicorn.run(app, host="0.0.0.0", port=9000, log_level="warning")  # noqa: S104
