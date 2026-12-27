"""Adapter for Anthropic's Messages API.

Anthropic's format differs from OpenAI's in a few important ways:
  * The system prompt is a separate top-level field, not a message.
  * Tool calls are "tool_use" content blocks; tool results are "tool_result"
    blocks inside a *user* message (OpenAI uses a separate "tool" role).
  * Messages must alternate user/assistant, so we merge neighbours with the
    same role.
  * max_tokens is required.
  * Current models refuse temperature/top_p, and think before answering unless told not to.
  * Streaming sends its own event types (message_start, content_block_delta,
    ...), which we convert into OpenAI-style chunks.

The translation lives in small pure functions (no network), so the tests can
check them directly.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import AsyncGenerator
from typing import Any

from tomato import catalog
from tomato.providers.base import HttpProvider, ProviderError

ANTHROPIC_VERSION = "2023-06-01"
DEFAULT_MAX_TOKENS = 4096  # OpenAI has no limit unless you set one; Anthropic needs a number
NOTES_PER_S = 100  # tokens. Claude writes its hidden notes about as fast as its answers; rather too many than too few

FINISH_REASONS = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
    "tool_use": "tool_calls",
    "refusal": "content_filter",
    "model_context_window_exceeded": "length",
}


# ---------- OpenAI request  ->  Anthropic request ----------


def _text_of(content: Any) -> str:
    """OpenAI content can be a plain string or a list of parts. Return the text."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if other := {p.get("type") for p in content} - {"text"}:
        # Say so, rather than quietly dropping something and answering as if we had read it.
        # The executor then tries another provider.
        raise ValueError(f"unsupported content: {sorted(map(str, other))}")
    return "".join(p.get("text", "") for p in content)


def _picture(part: dict[str, Any]) -> dict[str, Any]:
    """A picture is an address on the internet, or the picture itself: data:image/png;base64,iVBORw0..."""
    url = part["image_url"]["url"]
    if not url.startswith("data:"):
        return {"type": "image", "source": {"type": "url", "url": url}}
    kind, _, data = url.removeprefix("data:").partition(";base64,")
    return {"type": "image", "source": {"type": "base64", "media_type": kind, "data": data}}


def _convert_tools(tools: list[dict]) -> list[dict]:
    out = []
    for t in tools:
        fn = t.get("function", {})
        out.append(
            {
                "name": fn["name"],
                "description": fn.get("description", ""),
                "input_schema": fn.get("parameters") or {"type": "object", "properties": {}},
            }
        )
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
    spec = catalog.find("anthropic", body["model"])
    system_parts: list[str] = []
    messages: list[dict[str, Any]] = []

    def add(role: str, blocks: list[dict]) -> None:
        if not blocks:
            return  # Anthropic refuses empty messages
        # Merge with the previous message when the role repeats.
        if messages and messages[-1]["role"] == role:
            messages[-1]["content"].extend(blocks)
        else:
            messages.append({"role": role, "content": blocks})

    def text_block(content: Any) -> list[dict]:
        text = _text_of(content)
        return [{"type": "text", "text": text}] if text.strip() else []

    for m in body.get("messages", []):
        role = m.get("role")
        if role in ("system", "developer"):
            system_parts.append(_text_of(m.get("content")))
        elif role == "user":
            content = m.get("content")
            if isinstance(content, list) and any(p.get("type") == "image_url" for p in content):
                for p in content:
                    add("user", [_picture(p)] if p.get("type") == "image_url" else text_block([p]))
            else:
                add("user", text_block(content))
        elif role == "assistant":
            blocks = text_block(m.get("content"))
            for tc in m.get("tool_calls") or []:
                args = tc["function"].get("arguments") or "{}"
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": tc["id"],
                        "name": tc["function"]["name"],
                        "input": json.loads(args) if isinstance(args, str) else args,
                    }
                )
            add("assistant", blocks)
        elif role == "tool":
            add(
                "user",
                [
                    {
                        "type": "tool_result",
                        "tool_use_id": m["tool_call_id"],
                        "content": _text_of(m.get("content")),
                    }
                ],
            )
    # Newer Claude models only answer a user, so the conversation must end with one.
    if not messages or messages[-1]["role"] == "assistant":
        add("user", [{"type": "text", "text": "Please continue."}])

    effort = spec.effort_for(body.get("reasoning_effort"))
    asked = body.get("max_completion_tokens") or body.get("max_tokens") or DEFAULT_MAX_TOKENS
    req: dict[str, Any] = {"model": body["model"], "messages": messages, "max_tokens": spec.output_limit(asked, effort)}
    if effort == "none":
        req["thinking"] = {"type": "disabled"}
    elif effort:
        req["output_config"] = {"effort": effort}
    # Deliberately NOT copied: temperature and top_p. Current Claude models refuse any
    # request that sets them, and many apps send temperature=0 out of habit. Answering
    # without the setting is more useful than failing.
    stop = body.get("stop") or []
    if words := [w for w in ([stop] if isinstance(stop, str) else stop) if w.strip()]:
        req["stop_sequences"] = words  # Claude refuses blank ones, like a line break
    if body.get("tools"):
        req["tools"] = _convert_tools(body["tools"])
        choice = _convert_tool_choice(body.get("tool_choice"))
        if choice and choice["type"] in ("any", "tool") and not spec.can_force_tools:
            # Claude Sonnet 5.6 refuses requests that force a tool. Asking for it in words is
            # the replacement its documentation recommends.
            system_parts.append(
                "Your next answer must be a call of "
                + (f"the tool '{choice['name']}'." if choice["type"] == "tool" else "one of the tools.")
            )
            choice = {"type": "auto"}
        if choice:
            if body.get("parallel_tool_calls") is False and choice["type"] != "none":
                choice["disable_parallel_tool_use"] = True
            req["tool_choice"] = choice
    if any(system_parts):
        req["system"] = "\n\n".join(p for p in system_parts if p)
    return req


# ---------- Anthropic stream events  ->  OpenAI chunks ----------


class StreamTranslator:
    """Turns Anthropic stream events into OpenAI chunk dicts, one event at a time.

    It has to remember a little state: which Anthropic content block index
    belongs to which OpenAI tool-call index, and the token counts so far.
    """

    def __init__(self, model: str, thinks: bool = False):
        self.model, self.thinks = model, thinks
        self.chunk_id = "chatcmpl-" + uuid.uuid4().hex
        self.created = int(time.time())
        self.block_to_tool: dict[int, int] = {}
        self.no_arguments: set[int] = set()  # tool calls that have not got any so far
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.began_at = 0.0
        self.has_spoken = False

    def _first_words(self, chunk: dict) -> dict:
        """The final count comes at the very end. If the answer is cut off before that, this is the bill so far: what
        Claude has read (it says so at the beginning), and its hidden notes, by the time it was silent."""
        if not self.has_spoken:
            self.has_spoken = True
            notes = round((time.monotonic() - self.began_at) * NOTES_PER_S) if self.thinks else 0
            chunk["usage_so_far"] = {"prompt_tokens": self.prompt_tokens, "completion_tokens": notes}
        return chunk

    def _chunk(self, delta: dict, finish_reason: str | None = None) -> dict:
        return {
            "id": self.chunk_id,
            "object": "chat.completion.chunk",
            "created": self.created,
            "model": self.model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
        }

    def _arguments(self, block: int, text: str) -> dict:
        return self._chunk({"tool_calls": [{"index": self.block_to_tool[block], "function": {"arguments": text}}]})

    def handle(self, event: dict[str, Any]) -> list[dict]:
        etype = event.get("type")
        if etype == "message_start":
            usage = event["message"].get("usage", {})
            self.prompt_tokens = (
                usage.get("input_tokens", 0)
                + usage.get("cache_creation_input_tokens", 0)
                + usage.get("cache_read_input_tokens", 0)
            )
            self.completion_tokens = usage.get("output_tokens", 0)
            self.began_at = time.monotonic()
            return [self._chunk({"role": "assistant", "content": ""})]
        if etype == "content_block_start":
            block = event["content_block"]
            if block["type"] == "tool_use":
                tool_index = len(self.block_to_tool)
                self.block_to_tool[event["index"]] = tool_index
                self.no_arguments.add(event["index"])
                return [
                    self._chunk(
                        {
                            "tool_calls": [
                                {
                                    "index": tool_index,
                                    "id": block["id"],
                                    "type": "function",
                                    "function": {"name": block["name"], "arguments": ""},
                                }
                            ]
                        }
                    )
                ]
            return []
        if etype == "content_block_delta":
            delta = event["delta"]
            if delta["type"] == "text_delta":
                return [self._first_words(self._chunk({"content": delta["text"]}))]
            if delta["type"] == "input_json_delta" and delta.get("partial_json"):
                self.no_arguments.discard(event["index"])
                return [self._arguments(event["index"], delta["partial_json"])]
            return []
        if etype == "content_block_stop" and event["index"] in self.no_arguments:
            return [self._arguments(event["index"], "{}")]  # a tool that needs none: OpenAI says so with {}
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
                "id": self.chunk_id,
                "object": "chat.completion.chunk",
                "created": self.created,
                "model": self.model,
                "choices": [],
                "usage": {
                    "prompt_tokens": self.prompt_tokens,
                    "completion_tokens": self.completion_tokens,
                    "total_tokens": self.prompt_tokens + self.completion_tokens,
                },
            }
            return [usage_chunk]
        if etype == "error":
            raise ProviderError("anthropic", f"stream error: {event.get('error')}")
        return []  # "ping", hidden thinking, and anything new we don't know yet


class AnthropicProvider(HttpProvider):
    def __init__(self, config):
        super().__init__(config, headers={"x-api-key": config.api_key, "anthropic-version": ANTHROPIC_VERSION})

    def _translate(self, body: dict[str, Any]) -> dict[str, Any]:
        try:
            return to_anthropic_request(body)
        except (KeyError, TypeError, ValueError, AttributeError) as e:
            # The client's messages are malformed, or contain something this adapter can't
            # send (images). That's a 400, NOT a sign that Anthropic is unhealthy.
            raise ProviderError(self.name, f"can't translate this request: {e!r}", status=400, retry_same=False) from e

    async def _ask(self, body: dict[str, Any]) -> AsyncGenerator[dict[str, Any]]:
        request = self._translate(body)
        translator = StreamTranslator(body["model"], thinks="output_config" in request)
        async for event in self._post_stream("v1/messages", {**request, "stream": True}):
            for chunk in translator.handle(event):
                yield chunk
