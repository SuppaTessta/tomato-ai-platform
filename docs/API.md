# API

`$SITE` stands for the address, for example `https://tomato-ai-platform-production.up.railway.app` or `http://localhost`. The live link and
the demo let strangers in. On a server of your own, two switches in [`.env.example`](../.env.example) do that.

| Part | Address | Who uses it |
|---|---|---|
| [Gateway](#the-gateway) | `/v1/*` | apps of the product teams |
| [Test hooks](#test-hooks) | `/api/eval/*` | automated tests |
| [Admin API](#admin-api) | `/api/admin/*` | the control room, and scripts |
| [Refund agent](#refund-agent) | `/agent/*` | its page, or your own app |
| [MCP server](#mcp-server) | `/mcp` | AI assistants such as Claude |

Every key goes into the same place: `Authorization: Bearer <key>`.

## The gateway

It speaks the OpenAI format. Any OpenAI library works after changing its address and its key.

```bash
curl $SITE/v1/chat/completions -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"model": "auto", "messages": [{"role": "user", "content": "My biryani is late. Call me on 98765 43210."}]}'
```

### Which model answers

| `model` | Meaning |
|---|---|
| `auto`, or any name we don't know | the team's policy chooses: cheapest, fastest or best quality |
| `anthropic/claude-haiku-5-5` | this model first, others only if it fails. All names: `GET /v1/models` |

### What a request may contain

The usual OpenAI fields: `messages`, `stream`, `stream_options`, `tools`, `tool_choice`, `parallel_tool_calls`,
`response_format`, `temperature`, `top_p`, `stop`, `seed`, `max_tokens` or `max_completion_tokens`,
`reasoning_effort` and more. A field with a wrong value is refused, and the error names it. `n` must be 1.

- **Prompts from the registry** are our own addition: `"prompt": {"id": "refund-agent", "variables": {"customer_name": "Priya"},
  "version": 2}` puts these instructions in front of the messages. Without `version`, the one that is live now.
- **`reasoning_effort`** decides how much a model may think. Our default is the least (for `claude-sonnet-5-6`: `medium`), because
  thinking costs time and money. (Sonnet accepts `low`, too. But whoever chooses the most expensive model wants its quality.)
- **JSON that fits:** with `response_format` (`json_schema` or `json_object`), the gateway checks the answer. If it doesn't fit,
  the model gets the list of mistakes and one more try. If that fails, too, you get an error and never broken data. A stream with
  `response_format` comes in one piece, because it is checked first.
- **What a company can't do** is left out for it: Claude ignores `temperature`, `top_p`, `seed`, the penalties and `logprobs`, Gemini ignores `seed`.
  OpenAI's old `functions` are refused with a 400 that says what to use instead: `tools`.
- **Personal details** become labels everywhere: in messages, results and descriptions of tools, schemas, metadata. The answer and the
  arguments of a tool call contain the label, too (`{"phone": "[PHONE_1]"}`). Your app knows the number and can put it back.
- **Limits:** 10 MB, 200,000 characters and 10 pictures per request, otherwise a 413. An answer has at most 4,096 tokens. A larger
  `max_tokens` is cut without an error. The hidden notes of a model that thinks don't count against it, but they are on the bill.

### Headers you can send

| Header | Effect |
|---|---|
| `X-Tomato-Route: support-chat` | use this named route of your team instead of its normal policy |
| `X-Tomato-Session: order-4711` | groups the calls of one conversation in the records, and keeps the conversation on one version during an A/B test. Without it, every request is tossed anew |
| `X-Tomato-Cache: off` | a fresh answer, please |
| `X-Tomato-Chaos: fail-provider=anthropic` | fire drill: pretend that this company is down. Several names with commas. A name that we don't know has no effect: `GET /api/eval/providers` lists them |

### Headers you get back

| Header | Example | Meaning |
|---|---|---|
| `X-Tomato-Provider`, `-Model` | `anthropic`, `claude-haiku-5-5` | who answered. `cache` if the answer was saved before |
| `X-Tomato-Fallback` | `true` | the first choice failed, and somebody else answered |
| `X-Tomato-Attempts` | `2` | how many calls it took |
| `X-Tomato-Trace-Id` | `7f1da90e-…` | the number of this request's record. `X-Request-Id` is the same |
| `X-Tomato-Cost-Inr` | `0.003410` | what it cost, in rupees (not in streams: there it is known only at the end) |
| `X-Tomato-Hidden` | `PHONE=1` | personal details that were replaced by labels |
| `X-Tomato-Cache` | `hit`, `miss`, `off` | with a hit also `X-Tomato-Cache-Similarity` |
| `X-Tomato-Route`, `-Prompt` | `default`, `refund-agent@2` | the route and the prompt version that were used |
| `X-RateLimit-Remaining-Requests` | `59` | of your requests per minute |

### Errors

They look like OpenAI's, so libraries show them properly:

```json
{"error": {"message": "'temperature' must be a number from 0 to 2.", "type": "invalid_request_error",
           "param": "temperature", "code": null}}
```

| Status | `code` | What happened | What to do |
|---|---|---|---|
| 400 | (`param` names the field) | something in the request is wrong | correct it |
| 400 | `blocked_topic` | the team may not talk about this topic | |
| 400 | `unknown_route`, `unknown_prompt` | there is no such route or prompt | correct it |
| 400 | `invalid_prompt`, `prompt_variable_missing`, `invalid_response_format` | the message says what is wrong with it | correct it |
| 400, 413, 422 | `provider_rejected_request` | the AI company refused this request, and a second one, too, if there was one to ask | correct it |
| 401 | `invalid_api_key` | no key, a wrong one, or a revoked one | |
| 404 | `unknown_url`, `model_not_found` | | |
| 413 | `request_too_large` | more than the limits above | send less |
| 429 | `rate_limit_exceeded` | too many requests in this minute | wait as long as `Retry-After` says |
| 429 | `budget_exceeded` | the month's rupees or tokens are used up | waiting doesn't help: ask your admin |
| 502 | `invalid_json_output` | the answer didn't fit the schema, not even after one correction | the list `problems` says what was wrong |
| 500 | `internal_error` | a mistake of ours | tell us the number in `X-Request-Id` |
| 503 | `all_providers_failed` | nobody could answer. `attempts` lists every try | wait as long as `Retry-After` says. Without it, a few seconds |
| 503 | `database_unavailable` | our own database is away | try again in a moment |

Where trying again can't help, the header `x-should-retry: false` stops the OpenAI library from trying.

If something breaks in the middle of a **stream**, an error of the same form arrives as an event, with the code `stream_broken`,
and then `data: [DONE]`. The status is 200 then, because it was sent with the first word.

Only the gateway speaks this way. The errors of `/api/*` and `/agent/*` look like this: `{"detail": "…"}`.

### The other addresses

| | |
|---|---|
| `GET /v1/models` | the menu |
| `GET /v1/usage` | this month's requests, tokens, rupees and cache hits of your team, and its limits |
| `POST /v1/feedback` | `{"trace_id": "…", "good": true}`: thumbs up or down for an answer |
| `GET /v1/providers/health` | per company: circuit. Per model: typical time, seconds it still rests |
| `GET /healthz` | is the control room alive? To ask the gateway itself, use `GET /v1/models` |

## Test hooks

They exist only if `EVAL_HOOKS_ENABLED=true`, and they need no key.

| | |
|---|---|
| `POST /api/eval/team` | body, all optional: `{"rpm": 60, "budget_inr": 10, "blocked_topics": ["politics"]}`. Reply: `{"api_key": "tmt_…"}` |
| `GET /api/eval/providers` | `{"providers": ["anthropic", "gemini", "openrouter"]}`: the names that the chaos header understands |

These teams live in fences, because anybody can make one. Without `budget_inr` they get ₹25 a month, and never more than ₹100. Without
`rpm` there is no speed limit. All teams of strangers together can spend ₹150 a day.

## Admin API

Four kinds of keys open it. The full table: [who may do what](../ARCHITECTURE.md#who-may-do-what).

| | |
|---|---|
| `POST /api/guest` | makes a visitor's team and returns `{"key": "tmt_…", "team", "team_id", "budget_inr", "rpm"}`. The playground does this for you. Only if `GUEST_LOGIN=true` |
| `GET /api/admin/me` | who am I, and what may I do? |
| **Teams** | |
| `GET`, `POST /api/admin/teams` | list, create. A key is shown only once |
| `GET`, `PATCH`, `DELETE /api/admin/teams/{id}` | budgets, policy, banned topics, cache settings |
| `DELETE /api/admin/teams/{id}/cache` | forget the saved answers |
| `POST /api/admin/teams/{id}/keys`, `PATCH`, `DELETE /api/admin/keys/{id}` | new key, new speed limit, revoke |
| `PUT`, `DELETE /api/admin/teams/{id}/routes/{name}` | named routes |
| **Prompts** | |
| `GET`, `POST /api/admin/prompts`, `GET`, `DELETE …/{name}` | |
| `POST …/{name}/copy` | a copy of your own to play with |
| `POST …/{name}/versions` | a new version. It is not live yet |
| `POST …/{name}/live` | `{"version": 2}`: make it live, or go back |
| `POST …/{name}/test` | `{"version": 2, "percent": 10}`: A/B test, 0 ends it. `GET …/{name}/results`: how each version does |
| **Comparisons** | |
| `GET`, `PUT`, `DELETE /api/admin/datasets/{name}` | example questions with the right answers, see below |
| `POST /api/admin/evals` | `{"prompt", "dataset", "versions": [1, 2], "models": ["anthropic/claude-haiku-5-5"]}` |
| `GET`, `DELETE /api/admin/evals/{id}`, `POST …/{id}/stop` | results with a verdict |
| **Shadow tests** | |
| `POST /api/admin/shadows` | `{"team_id", "model", "percent": 100, "pairs": 50}` |
| `GET`, `DELETE /api/admin/shadows/{id}`, `POST …/{id}/stop` | the report |
| **Numbers** | |
| `GET /api/admin/metrics?hours=24&team=` | requests, errors, p50 and p95, tokens, rupees. `hours`: 1, 24, 168 or 720. `team`: its id |
| `GET /api/admin/traces?team=&outcome=&session=&did=` | the newest requests. `did`: `fallback`, `cache`, `hidden`, `repaired` |
| `GET /api/admin/traces/{id}` | one request in full |
| `GET /api/admin/health`, `/month`, `/protected` | the four questions on top of the overview |
| `GET /api/live` | totals for the start page. Public |

A dataset is a list of examples. `check` can be `contains`, `equals`, `json`, `tool` or `judge` ([how they work](../tomato/evals.py)):

```json
{"examples": [{"input": "My biryani came cold", "variables": {"city": "Pune"}, "check": "contains", "expected": ["sorry"]}]}
```

## Refund agent

It needs the key of a visitor, a viewer or an admin. The key of a product team gets a 403.

| | |
|---|---|
| `GET /agent/customers` | the pretend customers, and the shop's rules for money |
| `POST /agent/chats` | `{"customer": "Priya Sharma"}` starts a conversation. The reply has its `id` and the orders. Optional: `prompt` and `version` to try your own |
| `GET /agent/chats/{id}` | the orders, with what was refunded so far |
| `POST /agent/chats/{id}/messages` | `{"text": "My biryani arrived cold"}`. The reply is a stream: `data: {"type": "tool", …}` for each step, and at the end `data: {"type": "answer", "text": "…"}` |
| `POST /agent/ask` | `{"question": "Which team spent the most today?"}`: ask the platform about itself |
| `POST /agent/feedback` | `{"trace_id": "…", "good": true}` |

## MCP server

The dashboard's numbers as tools for AI assistants. They can only read. Needs the key of a visitor, a viewer or an admin.

```bash
claude mcp add --transport http tomato $SITE/mcp --header "Authorization: Bearer <key>"
```

Then ask: "Which team spent the most yesterday, and on which model?"
