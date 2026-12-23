# Architecture

> Living document: updated as each part is built. Parts marked *(planned)* do
> not exist yet.

## Diagram

```mermaid
flowchart LR
    client["Team apps / refund agent<br/>(OpenAI SDK)"] -->|HTTPS| caddy[Caddy]
    caddy -->|/v1/*| gw["Gateway<br/>(data plane, hot path)"]
    caddy -->|/api/*, /admin| cp["Control plane<br/>(teams, keys, budgets,<br/>policies, prompts)"]
    gw -->|translate + route| prov[("LLM providers<br/>Gemini · Anthropic · OpenRouter")]
    gw --> pg[(Postgres + pgvector)]
    cp --> pg
    gw --> redis[(Redis<br/>limits, cache)]
    gw -. "trace event (planned)" .-> q[[Redis Stream]]
    q -.-> tw["Trace worker (planned)"] -.-> pg
    er["Eval runner (planned)"] -.-> caddy
```

## Where the hot path ends

The hot path is everything that runs while somebody waits for an answer. It is one file,
`tomato/gateway/chat.py`, read from top to bottom:

```
check_card → check_limits → read_form → hide_personal_details → check_topic
           → choose_models → call the provider → check the JSON → add up the cost → last piece sent
```

It ends when the last piece of the answer has been sent. Writing traces, updating dashboards
and running evals happen after that, in other programs, so they can never slow down or
break a team's LLM call.

## Services

| Service | Job | Status |
|---|---|---|
| Gateway | OpenAI-compatible API; auth, routing, fallback, circuit breaker, provider translation, streaming | Running |
| Control plane | Teams, keys, budgets, policies, prompt registry, eval hooks, admin UI | Admin API and eval hooks running; registry and UI planned |
| Trace worker | Reads trace events from a queue, writes them to Postgres | Planned |
| Eval runner | Background jobs comparing prompt versions and models | Planned |
| Refund agent | Reference app; talks to LLMs only through the gateway | Planned |

## Data model (so far)

```
teams    (id, name, routing_policy, budget_inr, token_budget, blocked_topics[], created_at)
api_keys (id, team_id → teams, key_hash UNIQUE, key_prefix, name, rpm, revoked_at, created_at)
```
Only a SHA-256 hash of each API key is stored.

## Provider translation

Internally everything uses the OpenAI chat format. Each provider adapter
translates to and from its own API:

- **Gemini, OpenRouter:** already OpenAI-compatible, so mostly pass-through.
- **Anthropic:** real translation. The system prompt becomes a separate field,
  tool calls become `tool_use` blocks, tool results become `tool_result` blocks
  in a user message, same-role messages are merged, and stream events
  (`message_start`, `content_block_delta`, …) become OpenAI chunks.

What makes each *model* different (price, quality, how it "thinks") is data in
`tomato/catalog.py`, not special cases in the code:

| Model | Company | $ in / out per 1M tokens | Quality | Thinks |
|---|---|---|---|---|
| claude-haiku-5-5 | anthropic | 0.10 / 0.50 (5x above 100k-token prompts) | 3 | off by default |
| gemini-3.5-flash-lite | gemini | 0.30 / 2.50 | 2 | low |
| openai/gpt-5-mini | openrouter | 0.25 / 2.00 | 3 | minimal |
| gemini-3.8-flash | gemini | 0.75 / 3.75, then 1.50 / 7.50 from 1 Jan 2027 | 4 | low |
| claude-sonnet-5-6 | anthropic | 2.00 / 10.00 | 5 | always |

Token usage is the provider's own count. It is estimated only when that count never
arrives (the client hung up mid-stream).

## Resilience (M2)

```mermaid
stateDiagram-v2
    [*] --> Closed
    Closed --> Open: 5 failures in a row
    Open --> HalfOpen: 20 s cooldown passes
    HalfOpen --> Closed: the single probe succeeds
    HalfOpen --> Open: the single probe fails
```

The chain has one model per company, best first for the policy. For each one: chaos
header → skip; breaker open → skip; call it. Then:

| What happened | What we do |
|---|---|
| 429, 5xx, network error | wait briefly (jittered backoff), try the same one once more, then move on |
| timeout | move on at once: we have waited long enough |
| 401, 403, 404 | move on: our key or a model name is wrong |
| 400, 413, 422 | one second opinion from another company; if it refuses too, tell the client |

Streams can only fall back before their first words reach the client (15 s limit).
Only health problems count towards the breaker; bad requests and wrong names don't.
Breaker state and latency samples live in Redis so every gateway process
shares them; if Redis is unreachable the breaker lets traffic through.

```
routes (id, team_id → teams, name, policy, providers[] NULL = all, UNIQUE(team_id, name))
Redis: cb:<provider>:fails | :open_until | :probe     lat:<company>/<model> (last 50 samples, 10 min)
```

## Limits and budgets (M3)

Two questions, asked in this order before anything else happens:

1. **Too fast?** Requests per minute, per API key (sliding window in Redis).
2. **Too much?** Rupees and tokens this month, per team (counters in Redis).

```
Redis: rl:key:<key_id>            times of this key's requests in the last 60 s
       spend:<team_id>:<YYYY-MM>  micro_inr, prompt_tokens, completion_tokens, requests
```

Months follow Indian time. Limits live in Postgres and are read on every request, so
an admin's change applies to the very next call.

## Guardrails (M5)

| Guard | Where | If it fails itself |
|---|---|---|
| Personal details → `[PHONE_1]`, `[EMAIL_1]`, … | before the topic check, the providers, the trace and every log line | can't fail separately: it is plain code in the request |
| Banned topics | word match, then the cheapest model picks a topic from the team's list | the message passes, the trace says "unchecked" |
| JSON that fits the client's schema | after the answer; one repair with the list of mistakes | 502 with the list, never broken data |

```
Redis: topic:<fingerprint of list + message>    verdict, 10 min
```
Known gaps: names, street addresses, and text inside pictures are not recognised.

## Trade-offs (so far)

- **One codebase, several services.** Shared code (adapters, config) lives once;
  each service is its own process and container. Simpler than separate repos,
  but still lets the gateway scale separately from the control plane.
- **Raw SQL with asyncpg instead of an ORM.** Fewer layers on the hot path and
  every query is visible. The cost is writing SQL by hand.
- **Schema applied at startup** (`CREATE … IF NOT EXISTS`) instead of a
  migration tool. Fine for a 5-day build; a real team would use Alembic.
- **Streaming: wait for the first chunk before replying.** Lets us return a
  proper error (and fall back) if the provider fails immediately. Once the
  first byte is sent, the status is fixed at 200 and errors become an SSE
  error event.
