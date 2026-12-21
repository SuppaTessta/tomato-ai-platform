"""Adapter for Anthropic's Messages API.

Anthropic's format differs from OpenAI's in a few important ways:
  * The system prompt is a separate top-level field, not a message.
  * Tool calls are "tool_use" content blocks; tool results are "tool_result"
    blocks inside a *user* message (OpenAI uses a separate "tool" role).
  * Messages must alternate user/assistant, so we merge neighbours with the
    same role.
  * max_tokens is required.
  * Streaming sends its own event types (message_start, content_block_delta,
    ...), which we convert into OpenAI-style chunks.

The translation lives in small pure functions (no network), so the tests can
check them directly.
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, AsyncIterator

import httpx

from tomato.providers.base import Provider, ProviderError, error_from_status

ANTHROPIC_VERSION = "2023-06-01"
DEFAULT_MAX_TOKENS = 1024

FINISH_REASONS = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
    "tool_use": "tool_calls",
}


# ---------- OpenAI request  ->  Anthropic request ----------

def _text_of(content: Any) -> str:
    """OpenAI content can be a plain string or a list of parts. Keep the text."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    return "".join(p.get("text", "") for p in content if p.get("type") == "text")


def _convert_tools(tools: list[dict]) -> list[dict]:
    out = []
    for t in tools:
        fn = t.get("function", {})
        out.append({
            "name": fn["name"],
            "description": fn.get("description", ""),
            "input_schema": fn.get("parameters") or {"type": "object", "properties": {}},
        })
    return out


def _convert_tool_choice(choice: Any) -> dict | None:
    if choice is None or choice == "auto":
        return {"type": "auto"}
    if choice == "none":
        return {"type": "none"}
    if choice == "required":
        return {"type": "any"}
    if isinstance(choice, dict) and choice.get("type") == "function":
        return {"type": "tool", "name": choice["function"]["name"]}
    return None


def to_anthropic_request(body: dict[str, Any]) -> dict[str, Any]:
    system_parts: list[str] = []
    messages: list[dict[str, Any]] = []

    def add(role: str, blocks: list[dict]) -> None:
        # Merge with the previous message when the role repeats.
        if messages and messages[-1]["role"] == role:
            messages[-1]["content"].extend(blocks)
        else:
            messages.append({"role": role, "content": blocks})

    for m in body.get("messages", []):
        role = m.get("role")
        if role in ("system", "developer"):
            system_parts.append(_text_of(m.get("content")))
        elif role == "user":
            add("user", [{"type": "text", "text": _text_of(m.get("content"))}])
        elif role == "assistant":
            blocks: list[dict] = []
            text = _text_of(m.get("content"))
            if text:
                blocks.append({"type": "text", "text": text})
            for tc in m.get("tool_calls") or []:
                args = tc["function"].get("arguments") or "{}"
                blocks.append({
                    "type": "tool_use", "id": tc["id"], "name": tc["function"]["name"],
                    "input": json.loads(args) if isinstance(args, str) else args,
                })
            add("assistant", blocks or [{"type": "text", "text": ""}])
        elif role == "tool":
            add("user", [{
                "type": "tool_result",
                "tool_use_id": m["tool_call_id"],
                "content": _text_of(m.get("content")),
            }])

    req: dict[str, Any] = {
        "model": body["model"],
        "messages": messages,
        "max_tokens": body.get("max_completion_tokens") or body.get("max_tokens") or DEFAULT_MAX_TOKENS,
    }
    if system_parts:
        req["system"] = "\n\n".join(p for p in system_parts if p)
    for key in ("temperature", "top_p"):
        if body.get(key) is not None:
            req[key] = body[key]
    if body.get("stop"):
        stop = body["stop"]
        req["stop_sequences"] = [stop] if isinstance(stop, str) else stop
    if body.get("tools"):
        req["tools"] = _convert_tools(body["tools"])
        choice = _convert_tool_choice(body.get("tool_choice"))
        if choice:
            req["tool_choice"] = choice
    return req


# ---------- Anthropic response  ->  OpenAI response ----------

def from_anthropic_response(data: dict[str, Any], model: str) -> dict[str, Any]:
    text_parts: list[str] = []
    tool_calls: list[dict] = []
    for block in data.get("content", []):
        if block["type"] == "text":
            text_parts.append(block["text"])
        elif block["type"] == "tool_use":
            tool_calls.append({
                "id": block["id"], "type": "function",
                "function": {"name": block["name"], "arguments": json.dumps(block.get("input", {}))},
            })
    message: dict[str, Any] = {"role": "assistant", "content": "".join(text_parts) or None}
    if tool_calls:
        message["tool_calls"] = tool_calls
    usage = data.get("usage", {})
    prompt = (usage.get("input_tokens", 0) + usage.get("cache_creation_input_tokens", 0)
              + usage.get("cache_read_input_tokens", 0))
    completion = usage.get("output_tokens", 0)
    return {
        "id": "chatcmpl-" + data.get("id", uuid.uuid4().hex),
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{
            "index": 0, "message": message,
            "finish_reason": FINISH_REASONS.get(data.get("stop_reason"), "stop"),
        }],
        "usage": {"prompt_tokens": prompt, "completion_tokens": completion,
                  "total_tokens": prompt + completion},
    }


# ---------- Anthropic stream events  ->  OpenAI chunks ----------

class StreamTranslator:
    """Turns Anthropic stream events into OpenAI chunk dicts, one event at a time.

    It has to remember a little state: which Anthropic content block index
    belongs to which OpenAI tool-call index, and the token counts so far.
    """

    def __init__(self, model: str):
        self.model = model
        self.chunk_id = "chatcmpl-" + uuid.uuid4().hex
        self.created = int(time.time())
        self.block_to_tool: dict[int, int] = {}
        self.prompt_tokens = 0
        self.completion_tokens = 0

    def _chunk(self, delta: dict, finish_reason: str | None = None) -> dict:
        return {
            "id": self.chunk_id, "object": "chat.completion.chunk",
            "created": self.created, "model": self.model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
        }

    def handle(self, event: dict[str, Any]) -> list[dict]:
        etype = event.get("type")
        if etype == "message_start":
            usage = event["message"].get("usage", {})
            self.prompt_tokens = (usage.get("input_tokens", 0)
                                  + usage.get("cache_creation_input_tokens", 0)
                                  + usage.get("cache_read_input_tokens", 0))
            self.completion_tokens = usage.get("output_tokens", 0)
            return [self._chunk({"role": "assistant", "content": ""})]
        if etype == "content_block_start":
            block = event["content_block"]
            if block["type"] == "tool_use":
                tool_index = len(self.block_to_tool)
                self.block_to_tool[event["index"]] = tool_index
                return [self._chunk({"tool_calls": [{
                    "index": tool_index, "id": block["id"], "type": "function",
                    "function": {"name": block["name"], "arguments": ""},
                }]})]
            return []
        if etype == "content_block_delta":
            delta = event["delta"]
            if delta["type"] == "text_delta":
                return [self._chunk({"content": delta["text"]})]
            if delta["type"] == "input_json_delta" and delta.get("partial_json"):
                tool_index = self.block_to_tool[event["index"]]
                return [self._chunk({"tool_calls": [{
                    "index": tool_index, "function": {"arguments": delta["partial_json"]},
                }]})]
            return []
        if etype == "message_delta":
            # Usage numbers here are running totals, so we overwrite, not add.
            usage = event.get("usage", {})
            if usage.get("output_tokens") is not None:
                self.completion_tokens = usage["output_tokens"]
            if usage.get("input_tokens") is not None:
                self.prompt_tokens = usage["input_tokens"]
            reason = FINISH_REASONS.get(event.get("delta", {}).get("stop_reason"), "stop")
            return [self._chunk({}, finish_reason=reason)]
        if etype == "message_stop":
            usage_chunk = {
                "id": self.chunk_id, "object": "chat.completion.chunk",
                "created": self.created, "model": self.model, "choices": [],
                "usage": {"prompt_tokens": self.prompt_tokens,
                          "completion_tokens": self.completion_tokens,
                          "total_tokens": self.prompt_tokens + self.completion_tokens},
            }
            return [usage_chunk]
        if etype == "error":
            err = event.get("error", {})
            raise ProviderError("anthropic", f"stream error: {err}", retry_same=True)
        return []  # "ping" and anything new we don't know yet


class AnthropicProvider(Provider):
    def __init__(self, config, timeout_s):
        super().__init__(config, timeout_s)
        self.client = httpx.AsyncClient(
            base_url=config.base_url.rstrip("/"),
            headers={"x-api-key": config.api_key, "anthropic-version": ANTHROPIC_VERSION},
            timeout=httpx.Timeout(timeout_s, connect=5.0),
        )

    async def chat(self, body: dict[str, Any]) -> dict[str, Any]:
        req = to_anthropic_request(body)
        try:
            resp = await self.client.post("/v1/messages", json=req)
        except httpx.TimeoutException as e:
            raise ProviderError(self.name, f"timeout: {e!r}", retry_same=True) from e
        except httpx.TransportError as e:
            raise ProviderError(self.name, f"network error: {e!r}", retry_same=True) from e
        if resp.status_code >= 400:
            raise error_from_status(self.name, resp.status_code, resp.text,
                                    resp.headers.get("retry-after"))
        return from_anthropic_response(resp.json(), body["model"])

    async def stream(self, body: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        req = {**to_anthropic_request(body), "stream": True}
        request = self.client.build_request("POST", "/v1/messages", json=req)
        try:
            resp = await self.client.send(request, stream=True)
        except httpx.TimeoutException as e:
            raise ProviderError(self.name, f"timeout: {e!r}", retry_same=True) from e
        except httpx.TransportError as e:
            raise ProviderError(self.name, f"network error: {e!r}", retry_same=True) from e

        translator = StreamTranslator(body["model"])
        try:
            if resp.status_code >= 400:
                text = (await resp.aread()).decode(errors="replace")
                raise error_from_status(self.name, resp.status_code, text,
                                        resp.headers.get("retry-after"))
            async for line in resp.aiter_lines():
                if line.startswith("data:"):
                    for chunk in translator.handle(json.loads(line[5:].strip())):
                        yield chunk
        except httpx.TimeoutException as e:
            raise ProviderError(self.name, f"timeout mid-stream: {e!r}", retry_same=True) from e
        finally:
            await resp.aclose()

    async def aclose(self) -> None:
        await self.client.aclose()
