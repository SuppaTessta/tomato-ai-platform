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

A request's hot path is: Caddy → gateway → who are you (key) → are you within your
limits → pick provider → provider call → stream back → add the cost to the team's total. Nothing else should sit on it. Writing traces,
updating dashboards and running evals happen *after* the reply or in other
services, so they can never slow down or break a team's LLM call.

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

Token usage is always taken from the provider's own numbers, never estimated.

## Resilience (M2)

```mermaid
stateDiagram-v2
    [*] --> Closed
    Closed --> Open: 5 failures within 30 s
    Open --> HalfOpen: 20 s cooldown passes
    HalfOpen --> Closed: the single probe succeeds
    HalfOpen --> Open: the single probe fails
```

For each provider in the fallback chain: chaos header → skip; breaker open →
skip; call it; on 429/5xx/timeout retry once with jittered backoff; on
401/403/404 move to the next provider; on 400/422 stop and return the error.
Streams can only fall back before their first chunk (15 s first-chunk timeout).
Breaker state and latency samples live in Redis so every gateway process
shares them; if Redis is unreachable the breaker lets traffic through.

```
routes (id, team_id → teams, name, policy, providers[] NULL = all, UNIQUE(team_id, name))
Redis: cb:<provider>:fails | :open_until | :probe     lat:<provider> (last 50 samples)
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
