"""One chat request, from the door to the answer. This is the HOT PATH: somebody is waiting
for every line in this file, so nothing slow belongs here.

The steps, in order. Each of them may end the journey by raising a Refusal:

  check_card              who are you?                              401
  check_limits            too fast? out of money?                   429
  read_form               is the request well-formed?               400
  fill_prompt             put the named prompt from the registry in front
  check_size              is it short enough?                       413
  hide_personal_details   the black marker; from here on nobody sees phone numbers
  check_topic             is this team allowed to talk about this?  400
  choose_models           which models may answer, best first
  look_in_cache           has this team asked the same before? Then we are done here
  answer...               call the models, check the answer, add the cost to the team's total

Cheap checks come first: saying no should cost almost nothing. The trace of the request is
filled in along the way and sent off when everything is over.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import time
from collections.abc import AsyncGenerator
from datetime import datetime
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.requests import ClientDisconnect

from tomato import prompts
from tomato.catalog import cost_inr, embedding_cost_inr
from tomato.gateway import form
from tomato.gateway.background import start_task
from tomato.gateway.cache import MAX_ANSWER, Found, Question, read_question
from tomato.gateway.executor import (
    AllProvidersFailed,
    Attempt,
    ClientRequestError,
    Executor,
    parse_chaos,
)
from tomato.gateway.limits import RateDecision
from tomato.gateway.replies import Refusal, our_fault
from tomato.gateway.routing import Target, all_models, candidates
from tomato.gateway.shadow import drop_copy
from tomato.gateway.trace import Trace
from tomato.gateway.usage import as_usage, count_tokens, what_else, what_goes_in
from tomato.guardrails.pii import Redactor, redact_request
from tomato.guardrails.structured import BadFormat, OutputFormat
from tomato.guardrails.topics import new_user_text
from tomato.providers.pieces import ReplyCollector

log = logging.getLogger("tomato.gateway")

MAX_BODY_BYTES = 10 * 1024 * 1024
# OpenAI's libraries send a failed request again, two times. Where that can't help, we tell them.
DONT_RETRY = {"x-should-retry": "false"}
MAX_PICTURES = 10
TYPICAL_ANSWER = 1_000  # tokens, for the promise to the budget. With the longest possible answer, one request to Claude
# Sonnet would block a visitor's whole budget
# Whoever sets such a budget wants to see what happens when it is used up. Answers from the cache cost
# nothing, so asking the same question again and again would never get there.
TINY_BUDGET_INR = 0.5


class ChatCall:
    def __init__(self, request: Request):
        self.request = request
        self.state = request.app.state
        self.trace = Trace()
        self.redactor = Redactor()
        self.executor = Executor(self.state)
        self.chaos = parse_chaos(request.headers.get("x-tomato-chaos"))
        self.rate: RateDecision | None = None
        self.team: dict[str, Any] = {}
        self.edition: str | None = None  # set if we know the team from memory (auth.py)
        self.body: dict[str, Any] = {}  # what we send to providers
        self.format: OutputFormat | None = None
        self.companies: list[str] | None = None  # the only ones that may see this request. None: all
        self.targets: list[Target] = []
        self.answered_by: Target | None = None
        self.promise = ""  # what this request will probably cost, set aside in the budgets (budgets.py)
        self.asked_ms = 0.0  # when our own checks were over and we asked the first model
        self.complete = False  # the model has said everything that it wanted to say
        self.answer_cost = 0.0  # the answer alone, without helpers like the topic check
        self.question: Question | None = None  # None: this request has nothing to do with the cache
        self.to_save: tuple[dict[str, Any], float, datetime | None] | None = None

    async def run(self) -> Response:
        try:
            await self.check_card()
            await self.check_limits()
            await self.read_form()
            await self.fill_prompt()
            self.check_size()
            self.hide_personal_details()
            self.read_route()
            await self.check_topic()
            await self.choose_models()
            if found := await self.look_in_cache():
                return await self.answer_from_cache(found)
            await self.set_money_aside()
            self.asked_ms = self.trace.elapsed_ms()
            if self.trace.stream:
                return await self.answer_in_pieces()
            return await self.answer_at_once()
        except Refusal as no:
            if self.team:  # strangers don't get a trace
                self.finish(no.status, no.code or no.err_type)
            return no.response(self.headers())
        except ClientDisconnect:  # hung up while we were still reading the question
            self.finish(499, "client_left")
            return Response(status_code=499)
        except Exception as e:
            log.exception("request %s failed", self.trace.id)
            sorry = our_fault(e)
            if self.team:
                self.finish(sorry.status, sorry.code)
            return sorry.response(self.headers())

    # ---------- the steps ----------

    async def check_card(self, fresh: bool = False) -> None:
        team, self.edition = await self.state.cards.find(self.request, fresh)
        if team is None:
            raise Refusal(401, "Missing or invalid API key.", code="invalid_api_key")
        self.team = self.trace.team = team
        self.trace.session_id = self._session()

    def _session(self) -> str | None:
        """Many chat apps use the customer's phone number as the name of a session. Then we keep a
        fingerprint of it: still the same for the same customer, but nobody can call it."""
        name = (self.request.headers.get("x-tomato-session") or "")[:100]
        if name and Redactor().text(name) != name:
            return "hidden-" + hashlib.sha256(name.encode()).hexdigest()[:16]
        return name or None

    async def check_limits(self) -> None:
        """Everything that we need to know from Redis before the first call, in one trip (redis_trips.py): the
        counting, the budgets, a look at all kitchens, and whether we still know the team rightly."""
        self.rate, over, edition, _ = await asyncio.gather(
            self._count_this_request(),
            self.state.budgets.over_budget(self.team),
            self.state.cards.edition(),
            self.executor.look_around(),
        )
        if self.edition is not None and self.edition != edition:
            await self.check_card(fresh=True)  # an admin has changed something a moment ago
            await self.check_limits()
            return
        if self.rate and not self.rate.allowed:
            raise Refusal(
                429,
                f"Rate limit reached: {self.rate.limit} requests per minute for this key. "
                f"Try again in {self.rate.retry_after_s} s.",
                "rate_limit_error",
                "rate_limit_exceeded",
                {"Retry-After": str(self.rate.retry_after_s)},
            )
        if over:
            raise Refusal(429, over, "insufficient_quota", "budget_exceeded", DONT_RETRY)

    async def _count_this_request(self) -> RateDecision | None:
        if self.team["rpm"] is None:
            return None
        return await self.state.limiter.hit(str(self.team["key_id"]), self.team["rpm"], str(self.trace.id))

    async def read_form(self) -> None:
        raw = await self.request.body()
        if len(raw) > MAX_BODY_BYTES:
            raise Refusal(413, "The request is larger than 10 MB.", code="request_too_large")
        try:
            body = form.read_json(raw)
            form.check(body)
            self.format = OutputFormat.from_request(body)
        except form.BadForm as e:
            raise Refusal(400, str(e), param=e.field) from None
        except BadFormat as e:
            raise Refusal(400, str(e), code="invalid_response_format", param="response_format") from None
        # Two names for the same limit. Some companies refuse a request that has both.
        old_name, longest = body.pop("max_tokens", None), self.state.settings.max_output_tokens
        field = "max_completion_tokens" if body.get("max_completion_tokens") else "max_tokens"
        body[field] = min(body.get(field) or old_name or longest, longest)
        body["model"] = body.get("model") or "auto"
        self.body = body
        self.trace.stream = bool(body.get("stream"))
        self.trace.requested_model = body["model"][:200]

    async def fill_prompt(self) -> None:
        """Replaces {"prompt": {"id": ...}} by an ordinary system message. This comes before the
        black marker, because a variable may well contain a phone number."""
        wish = self.body.pop("prompt", None)
        if wish is None:
            return
        try:
            name, version, values = prompts.read_request(wish)
            prompt = await prompts.find(self.state.pool, name, version, self.trace.session_id or str(self.trace.id))
            text = prompt.fill(values)
        except prompts.PromptError as e:
            raise Refusal(400, str(e), code=e.code) from None
        self.trace.prompt, self.trace.prompt_version = prompt.name, prompt.version
        self.body["messages"] = [{"role": "system", "content": text}, *self.body["messages"]]

    def check_size(self) -> None:
        """One request must not be able to eat a month's budget: budgets are checked before a call, but
        its price is only known afterwards. So what goes in gets a limit here, and what comes out got one
        in read_form."""
        most = self.state.settings.max_input_chars
        chars, pictures = what_goes_in(self.body)
        chars = max(chars, what_else(self.body))
        if chars > most:
            raise Refusal(
                413,
                f"The request has {chars} characters of text (messages, tools, formats, metadata), {most} are allowed.",
                code="request_too_large",
            )
        if pictures > MAX_PICTURES:
            raise Refusal(
                413, f"The request has {pictures} pictures, {MAX_PICTURES} are allowed.", code="request_too_large"
            )

    def hide_personal_details(self) -> None:
        self.body, hidden = redact_request(self.body, self.redactor)
        if hidden:
            self.trace.guardrails["hidden"] = dict(hidden)
            try:
                self.format = OutputFormat.from_request(self.body)  # its text goes to the model, too
            except BadFormat as e:
                raise Refusal(400, str(e), code="invalid_response_format", param="response_format") from None
        self.trace.request = {"messages": self.body["messages"]}
        if self.body.get("tools"):
            self.trace.request["tools"] = [
                (t.get("function") or {}).get("name") for t in self.body["tools"] if isinstance(t, dict)
            ]

    async def check_topic(self) -> None:
        topics = self.team["blocked_topics"]
        if not topics:
            return
        verdict = await self.state.topics.check(new_user_text(self.body["messages"]), topics, self._ask_small_model)
        self.trace.guardrails["topic"] = {"checked_by": verdict.how, "blocked": verdict.topic}
        if verdict.topic:
            raise Refusal(
                400,
                f"This team's policy does not allow the topic '{verdict.topic}'.",
                "guardrail_error",
                "blocked_topic",
            )

    def read_route(self) -> None:
        """Which policy, and which companies may see this request at all. That comes before the topic check and
        the cache, because they ask a small model and Google, and must keep to the list, too."""
        name = (self.request.headers.get("x-tomato-route") or "default").strip()
        self.trace.route, self.trace.policy = "default", self.team["routing_policy"]
        if name != "default":
            if name not in self.team["routes"]:
                self.trace.route = "unknown"
                known = ", ".join(sorted(["default", *self.team["routes"]]))
                raise Refusal(400, f"Unknown route in X-Tomato-Route. This team has: {known}.", code="unknown_route")
            self.trace.route, self.trace.policy = name, self.team["routes"][name]["policy"]
            self.companies = self.team["routes"][name]["providers"] or None

    async def choose_models(self) -> None:
        if not self.state.providers:
            raise Refusal(503, "No LLM providers are configured.", "server_error")
        # Latency numbers only matter for the "fastest" policy; skip the Redis round trip otherwise.
        latency_ms = (
            await self.state.latency.medians(all_models(self.state.providers))
            if self.trace.policy == "fastest"
            else None
        )
        self.targets = candidates(
            self.body.get("model", "auto"),
            self.trace.policy or "cheapest",
            self.state.providers,
            latency_ms,
            self.companies,
        )
        if not self.targets:
            raise Refusal(503, "No provider is allowed for this route.", "server_error")

    async def look_in_cache(self) -> Found | None:
        question = self._question_for_cache()
        if isinstance(question, str):  # a reason why not
            self.trace.cache_info = {"skipped": question}
            return None
        question.companies = self.companies
        self.question = question
        found = await self.state.cache.look(self.team, question, self._ask_small_model)
        self.executor.outside_s += question.outside_s
        await self._bill_embedding()
        self.trace.cache = "hit" if found else "miss"
        if found:
            self.trace.cache_info = {
                "how": found.how,
                "similarity": found.similarity,
                "answer_from": found.created_at.isoformat(),
            }
        return found

    def _question_for_cache(self) -> Question | str:
        if not (self.state.settings.cache_enabled and self.team["cache_enabled"]):
            return "switched off"
        if self.request.headers.get("x-tomato-cache", "").strip().lower() == "off":
            return "the app asked for a fresh answer"
        if self.team["budget_inr"] is not None and self.team["budget_inr"] < TINY_BUDGET_INR:
            return "tiny budget"
        if self.chaos:  # somebody is testing the fallback: let them see it work
            return "chaos test"
        if "hidden" in self.trace.guardrails:  # [PHONE_1] may stand for anybody's number
            return "personal details"
        return read_question(self.body, self.trace.route, self.trace.policy, self.state.settings.embedding_model)

    async def set_money_aside(self) -> None:
        """Before the first model is asked for the answer. The bill takes the place of the promise (_bill)."""
        prompt, answer = count_tokens(None, self.body, {})[0], TYPICAL_ANSWER
        limit = self.body.get("max_completion_tokens") or self.body.get("max_tokens") or answer
        answer = min(limit, answer)
        promise = await self.state.budgets.promise(
            self.team, self.trace.id.hex, self._price(self.targets[0], prompt, answer), prompt + answer
        )
        if promise is None:
            raise Refusal(
                429,
                "What is left of the budget is set aside for requests that are being answered right now. "
                "Try again in a few seconds.",
                "insufficient_quota",
                "budget_exceeded",
                {"Retry-After": "5"},
            )
        self.promise = promise

    # ---------- asking models ----------

    async def _ask(self, messages: list[Any]) -> dict[str, Any]:
        """One complete answer from the first model that can give one, and its cost."""
        body = {
            **{k: v for k, v in self.body.items() if k not in ("stream", "stream_options", "response_format")},
            "messages": messages,
        }
        try:
            target, result, attempts = await self.executor.chat(self.targets, self.chaos, body)
        except (ClientRequestError, AllProvidersFailed) as e:
            raise self._nobody_answered(e) from e
        self._answered(target, attempts)
        message = (result.get("choices") or [{}])[0].get("message") or {}
        tokens = count_tokens(result.get("usage"), body, message, result.pop("usage_so_far", None))
        result.setdefault("usage", as_usage(*tokens))
        await self._bill(target, *tokens)
        return result

    async def _ask_small_model(self, body: dict[str, Any]) -> str:
        """For the topic check and the cache's judge: the cheapest model that is available, and that this
        request may go to. The team pays for it, but it doesn't count as one of its requests."""
        targets = candidates("auto", "cheapest", self.state.providers, None, self.companies)
        target, result, _ = await self.executor.chat(targets, self.chaos, body)
        message = result["choices"][0]["message"]
        prompt, completion = count_tokens(result.get("usage"), body, message, result.get("usage_so_far"))
        await self._bill_helper(self._price(target, prompt, completion), prompt, completion)
        return message.get("content") or ""

    def _nobody_answered(self, e: ClientRequestError | AllProvidersFailed) -> Refusal:
        self.trace.attempts += [a.as_dict() for a in e.attempts]
        if isinstance(e, ClientRequestError):
            return Refusal(e.error.status or 400, str(e.error), code="provider_rejected_request")
        back = {} if e.back_in_s is None else {"Retry-After": str(math.ceil(e.back_in_s))}
        return Refusal(
            503,
            "All providers failed for this request.",
            "provider_error",
            "all_providers_failed",
            back,
            # A company's own words can contain details of our account. Strangers get the rest of the story.
            extra={
                "attempts": [
                    {k: v for k, v in a.items() if k != "error" or not self.team["stranger"]}
                    for a in self.trace.attempts
                ]
            },
        )

    def _answered(self, target: Target, attempts: list[Attempt]) -> None:
        self.answered_by = target
        self.trace.provider, self.trace.model = target.provider.name, target.model
        self.trace.attempts += [a.as_dict() for a in attempts]
        # For the policy "fastest". The small jobs that we give to a model ourselves don't count: with answers of one word,
        # the cheapest model would look fast.
        start_task(self.state.background, self.state.latency.record(target.label, attempts[-1].latency_ms))

    def _price(self, target: Target, prompt: int, completion: int) -> float:
        return cost_inr(target.provider.name, target.model, prompt, completion, self.state.settings.usd_inr)

    async def _bill(self, target: Target, prompt: int, completion: int) -> None:
        """Add an answer to the team's monthly total (one quick Redis call).

        We do this BEFORE finishing the reply, so the team's very next request is checked
        against an up-to-date total.
        """
        inr = self._price(target, prompt, completion)
        first = not (self.trace.prompt_tokens or self.trace.completion_tokens)
        self.trace.prompt_tokens += prompt
        self.trace.completion_tokens += completion
        self.trace.cost_inr += inr
        self.answer_cost += inr
        promise, self.promise = self.promise, ""
        await self.state.budgets.record(
            self.team,
            inr,
            prompt,
            completion,
            requests=1 if first else 0,
            cache=self.trace.cache if first else None,
            promise=promise,
        )

    async def _bill_helper(self, inr: float, prompt: int, completion: int = 0) -> None:
        self.trace.cost_inr += inr
        await self.state.budgets.record(self.team, inr, prompt, completion, requests=0)

    async def _bill_embedding(self) -> None:
        """Only the money. Embedding tokens are not chat tokens, so a token budget ignores them."""
        while self.question and self.question.embedded:
            model, tokens = self.question.embedded.pop()
            await self._bill_helper(embedding_cost_inr(model, tokens, self.state.settings.usd_inr), 0)

    async def _checked_answer(self) -> dict[str, Any]:
        """An answer that is guaranteed to fit the client's JSON format, or a Refusal."""
        assert self.format is not None
        messages = self.format.add_to(self.body["messages"])
        try:
            result = await self._ask(messages)
            message = result["choices"][0]["message"]
            if message.get("tool_calls"):
                return result  # it wants to use a tool first; the format is for the end
            message["content"], problems = self.format.check(message.get("content"))
            self.trace.guardrails["json"] = "ok"
            if problems:
                first_usage = result.get("usage")
                quoted = [self.redactor.text(p) for p in problems]  # they quote the answer
                self.trace.guardrails.update(json="repaired", json_problems=quoted)
                result = await self._ask(self.format.ask_again(messages, message["content"], problems))
                message = result["choices"][0]["message"]
                message["content"], problems = self.format.check(message.get("content"))
                _add_usage(result, first_usage)
            if problems:
                self.trace.guardrails["json"] = "failed"
                self.trace.response = self.redactor.message(message)
                raise Refusal(
                    502,
                    "The model's answer did not fit the requested JSON format, even after one correction.",
                    "provider_error",
                    "invalid_json_output",
                    DONT_RETRY,
                    extra={"problems": problems},
                )
        except BadFormat as e:  # the schema turned out to be unusable
            raise Refusal(400, str(e), code="invalid_response_format") from None
        return result

    # ---------- answering ----------

    async def answer_from_cache(self, found: Found) -> Response:
        """The same as a fresh answer, except that it is quick, costs nothing and says so."""
        self.trace.provider, self.trace.model = "cache", found.answer["model"]
        self.trace.saved_inr = found.saved_inr
        self.trace.response = found.answer["message"]
        if found.how == "same meaning":  # next time, this wording is found without embedding and judge
            self.to_save = (found.answer, found.saved_inr, found.created_at)
        await self.state.budgets.record(self.team, 0, 0, 0, cache="hit")
        result = {
            "id": self.answer_id,
            "object": "chat.completion",
            "created": int(time.time()),
            "model": found.answer["model"],
            "choices": [{"index": 0, "message": found.answer["message"], "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        }
        self._note_overhead()
        if self.trace.stream:
            return StreamingResponse(self._replay(result), media_type="text/event-stream", headers=self.headers())
        self.finish(200)
        return JSONResponse(result, headers={**self.headers(), "X-Tomato-Cost-Inr": f"{self.trace.cost_inr:.6f}"})

    def _remember(self, choice: dict[str, Any]) -> None:
        """Keep a good answer for the next one who asks. Only complete, plain texts without
        anybody's personal details. The saving itself happens after the customer has been served."""
        message = choice.get("message") or {}
        text = message.get("content")
        self.complete = bool(message) and choice.get("finish_reason") in ("stop", "tool_calls")
        wanted = self.targets[0]
        if wanted.pinned and self.answered_by != wanted:
            return  # the app asked for this model by name. After the outage it wants that one again
        if (
            self.question
            and self.answered_by
            and choice.get("finish_reason") == "stop"
            and isinstance(text, str)
            and 0 < len(text) <= MAX_ANSWER
            and not message.get("tool_calls")
            and self.redactor.message(message).get("content") == text
        ):
            answer = {"model": self.answered_by.model, "message": {"role": "assistant", "content": text}}
            self.to_save = (answer, self.answer_cost, None)

    async def answer_at_once(self) -> Response:
        result = await (self._checked_answer() if self.format else self._ask(self.body["messages"]))
        choice = (result.get("choices") or [{}])[0]
        result["id"] = self.answer_id
        self.trace.response = self.redactor.message(choice.get("message"))
        self._remember(choice)
        self._note_overhead()
        response = JSONResponse(result, headers={**self.headers(), "X-Tomato-Cost-Inr": f"{self.trace.cost_inr:.6f}"})
        self.finish(200)
        return response

    async def answer_in_pieces(self) -> Response:
        """Server-Sent Events. A stream's cost is unknown until it ends, so there is no cost header."""
        if self.format:
            # You can't check an answer that is already half eaten. So a checked answer is
            # finished first and then sent as a stream in one piece.
            result = await self._checked_answer()
            self.trace.response = self.redactor.message(result["choices"][0]["message"])
            self._remember(result["choices"][0])
            stream = self._replay(result)
        else:
            # The executor returns once a provider has produced its first words. Changing the
            # provider is only possible up to that moment.
            body = {k: v for k, v in self.body.items() if k != "stream_options"}
            try:
                target, (early, rest), attempts = await self.executor.open_stream(self.targets, self.chaos, body)
            except (ClientRequestError, AllProvidersFailed) as e:
                raise self._nobody_answered(e) from e
            self._answered(target, attempts)
            stream = self._live(target, early, rest)
        self._note_overhead()
        return StreamingResponse(stream, media_type="text/event-stream", headers=self.headers())

    @property
    def answer_id(self) -> str:
        """The same shape for every company, and we find the trace with it."""
        return f"chatcmpl-{self.trace.id.hex}"

    @property
    def _wants_usage(self) -> bool:
        """OpenAI only sends token counts in a stream if the client asks for them."""
        return bool((self.body.get("stream_options") or {}).get("include_usage"))

    async def _live(self, target: Target, early: list[dict], rest: AsyncGenerator[dict]) -> AsyncGenerator[bytes]:
        reply = ReplyCollector()
        outcome = 499  # true unless we get to the end
        code: str | None = "client_left"

        async def chunks() -> AsyncGenerator[dict[str, Any]]:
            for chunk in early:
                yield chunk
            async for chunk in rest:
                yield chunk

        async def close_the_books() -> None:
            message = reply.message()
            await self._bill(target, *count_tokens(reply.usage, self.body, message, reply.usage_so_far))
            self.trace.response = self.redactor.message(message)
            if outcome == 200:
                self._remember({"message": message, "finish_reason": reply.finish_reason})
            self.finish(outcome, code)

        self.trace.first_words_ms = self.trace.elapsed_ms()
        head = {"id": self.answer_id}
        try:
            async for chunk in chunks():
                reply.add(chunk)
                if chunk.get("choices"):
                    head |= {k: v for k, v in chunk.items() if k in ("object", "created", "model")}
                    yield _sse({**head, "choices": chunk["choices"]})
            if reply.finish_reason is None:
                raise ConnectionError("the stream ended in the middle of the answer")
            if self._wants_usage:  # OpenAI sends it once, at the end, and only if somebody asked
                usage = reply.usage or as_usage(*count_tokens(None, self.body, reply.message(), reply.usage_so_far))
                yield _sse({**head, "choices": [], "usage": usage})
            outcome, code = 200, None
        except Exception as e:  # noqa: BLE001
            # The provider broke mid-stream. Too late to switch provider or change the status
            # code, so we send an error event (OpenAI does the same) and tell the breaker that
            # this provider just failed.
            log.warning("stream from %s broke: %r", target.label, e)
            outcome, code = 502, "stream_broken"
            await self.state.breaker.record_failure(target.provider.name, broke_off=True)
            yield _sse(
                {
                    "error": {
                        "message": f"{target.provider.name} failed mid-stream.",
                        "type": "provider_error",
                        "param": None,
                        "code": code,
                    }
                }
            )
        finally:
            # `finally` also runs when the client hangs up half-way, so a team can't dodge its
            # budget by disconnecting early. In that case this function is being cancelled, so
            # the bookkeeping runs as its own task.
            closing = start_task(self.state.background, close_the_books())
            await rest.aclose()
        await closing  # normal ending: be sure it's counted before "done"
        yield b"data: [DONE]\n\n"

    async def _replay(self, result: dict[str, Any]) -> AsyncGenerator[bytes]:
        """A finished answer, sent as a stream."""
        head = {
            "id": self.answer_id,
            "object": "chat.completion.chunk",
            "created": result.get("created"),
            "model": result.get("model"),
        }
        choice = result["choices"][0]
        delta = {k: v for k, v in choice["message"].items() if v is not None}
        if delta.get("tool_calls"):
            delta["tool_calls"] = [{"index": i, **c} for i, c in enumerate(delta["tool_calls"])]
        self.trace.first_words_ms = self.trace.elapsed_ms()
        yield _sse({**head, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]})
        yield _sse({**head, "choices": [{"index": 0, "delta": {}, "finish_reason": choice.get("finish_reason")}]})
        if self._wants_usage:
            yield _sse({**head, "choices": [], "usage": result.get("usage")})
        self.finish(200)
        yield b"data: [DONE]\n\n"

    # ---------- the paperwork ----------

    def headers(self) -> dict[str, str]:
        out = {"X-Tomato-Trace-Id": str(self.trace.id), "X-Request-Id": str(self.trace.id)}
        if self.trace.route:
            out["X-Tomato-Route"] = self.trace.route
        if self.trace.prompt:
            out["X-Tomato-Prompt"] = f"{self.trace.prompt}@{self.trace.prompt_version}"
        if self.rate:  # same names as OpenAI, so clients that read them work
            out |= {
                "X-RateLimit-Limit-Requests": str(self.rate.limit),
                "X-RateLimit-Remaining-Requests": str(self.rate.remaining),
            }
        if hidden := self.trace.guardrails.get("hidden"):
            out["X-Tomato-Hidden"] = ", ".join(f"{kind}={n}" for kind, n in hidden.items())
        if self.targets:
            out["X-Tomato-Cache"] = self.trace.cache
        if self.trace.cache == "hit" and self.trace.cache_info:
            out |= {
                "X-Tomato-Provider": "cache",
                "X-Tomato-Model": self.trace.model or "",
                "X-Tomato-Cache-Similarity": f"{self.trace.cache_info['similarity']:.3f}",
            }
        if self.answered_by:
            # Real provider calls are the attempts without a `reason`; the others are markers
            # ("chaos", "circuit_open", "last_resort") where no call was made.
            out |= {
                "X-Tomato-Provider": self.answered_by.provider.name,
                "X-Tomato-Model": self.answered_by.model,
                "X-Tomato-Fallback": "true" if self.trace.fallback else "false",
                "X-Tomato-Attempts": str(sum(1 for a in self.trace.attempts if "reason" not in a)),
            }
        return out

    def _note_overhead(self) -> None:
        """Our own share of the time so far: everything except waiting for providers."""
        self.trace.overhead_ms = max(0.0, self.trace.elapsed_ms() - self.executor.outside_s * 1000)

    def finish(self, status: int, error_code: str | None = None) -> None:
        self.trace.status, self.trace.error_code = status, error_code
        self.trace.latency_ms = self.trace.elapsed_ms()
        if self.promise:
            start_task(self.state.background, self.state.budgets.take_back(self.team, self.promise))
        start_task(self.state.background, self._paperwork())

    async def _paperwork(self) -> None:
        """After the hot path: nobody is waiting for this any more."""
        if self.question and self.to_save:
            await self.state.cache.save(self.team, self.question, *self.to_save)
            await self._bill_embedding()
        await self.state.traces.send(self.trace)
        if self.team["shadow_test"] and self.answered_by and self._worth_copying():
            await drop_copy(
                self.state.redis,
                self.team,
                str(self.trace.id),
                self.body,
                {
                    "model": self.answered_by.label,
                    "message": self.trace.response,
                    "cost_inr": self.answer_cost,
                    # Without our topic check and the look into the cache: the candidate skips both.
                    "latency_ms": self.trace.latency_ms - self.asked_ms,
                },
            )

    def _worth_copying(self) -> bool:
        """For a shadow test, only what a customer really got: a fresh and complete answer. No pictures,
        because the judge can only read."""
        return self.trace.status == 200 and self.complete and not self.chaos and what_goes_in(self.body)[1] == 0


def _sse(data: dict[str, Any]) -> bytes:
    return f"data: {json.dumps(data)}\n\n".encode()


def _add_usage(result: dict[str, Any], earlier: dict[str, Any] | None) -> None:
    """A repaired answer took two calls. Report what both used, because both are billed."""
    usage = result.get("usage")
    if usage and earlier:
        for field in ("prompt_tokens", "completion_tokens", "total_tokens"):
            usage[field] = (usage.get(field) or 0) + (earlier.get(field) or 0)
