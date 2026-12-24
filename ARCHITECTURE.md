# Architecture

> How it is built and why. Every single decision with its alternatives: [docs/DECISIONS.md](docs/DECISIONS.md).

## Diagram

```mermaid
flowchart LR
    client["Team apps<br/>(OpenAI SDK)"] -->|HTTPS| caddy[Caddy]
    people["Admins, visitors"] -->|HTTPS| caddy
    caddy -->|/v1/*| gw["Gateway<br/>(data plane, hot path)"]
    caddy -->|everything else| cp["Control plane<br/>(control room, teams, keys,<br/>budgets, policies, reports)"]
    gw -->|translate + route| prov[("LLM providers<br/>Anthropic · Gemini · OpenRouter as spare")]
    gw -->|keys, cache| pg[(Postgres + pgvector)]
    cp --> pg
    gw --> redis[(Redis<br/>limits, budgets, breaker)]
    gw -. "trace, after the answer" .-> q[[Redis Stream]]
    q -.-> tw[Trace worker] -.-> pg
    caddy -->|/agent/*| ag["Refund agent<br/>(reference app)"] -->|like any other app| gw
    er[Eval runner] -->|like any other app| gw
    ai["AI assistants<br/>(Claude, ...)"] -->|MCP, /mcp| caddy
    ag -->|"MCP: ask the platform"| cp
    er --> pg
```

## Where the hot path ends

The hot path is everything that runs while somebody waits for an answer. It is one file,
`tomato/gateway/chat.py`, read from top to bottom:

```
check_card → check_limits → read_form → fill_prompt → hide_personal_details → check_topic
           → choose_models → look_in_cache → call the provider → check the JSON → add up the cost
           → last piece sent
```

It ends when the last piece of the answer has been sent. Saving the answer in the cache, writing
traces, updating dashboards and running evals happen after that, in other programs, so they can never slow down or
break a team's LLM call.

## Services

| Service | Job | Status |
|---|---|---|
| Gateway | OpenAI-compatible API; auth, routing, fallback, circuit breaker, provider translation, streaming | Running |
| Control plane | Teams, keys, budgets, policies, reports, test hooks, prompt registry, the control room (web page), MCP server | Running |
| Trace worker | Takes traces out of the queue, files them in Postgres | Running |
| Eval runner | Background jobs comparing prompt versions and models | Running |
| Refund agent | Reference app; talks to LLMs only through the gateway. Also answers "ask the platform" with our MCP server | Running |

## Two ways to run the same code

| | Many containers | One container |
|---|---|---|
| Started by | `docker-compose.yml` | `deploy/onebox.sh` |
| Who sends requests to the right part | Caddy | `doorman()` in `tomato/onebox.py`, same rules |
| Gateway, control plane, agent, both workers | a program each | one program |
| Postgres, Redis | a container each | beside it, in the same container |
| If one part crashes | only that part restarts | everything restarts (6 to 12 seconds) |
| Memory | about 450 MB | about 180 MB |
| Made for | real traffic: each part can grow by itself | a small free server |

The path of a request is the same in both, and so is the place where the hot path ends: traces still
go through the queue. What the one container doesn't have are walls. A part that kept the processor
busy would slow down the gateway, too.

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
| claude-sonnet-5-6 | anthropic | 2.00 / 10.00 | 5 | always |
| gemini-3.1-flash-lite | gemini | 0.25 / 1.50 | 1 | minimal |
| gemini-3.5-flash-lite | gemini | 0.30 / 2.50 | 2 | minimal |
| openrouter/free | openrouter | free, only as a spare | 1 | low |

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

The chain is a list of models, best first for the policy. In the first round each company sends its
best one, in the second round the others follow. For each one: chaos header → skip; model rests → skip;
breaker open → skip the company; call it. Then:

| What happened | What we do |
|---|---|
| 5xx, network error | wait briefly (jittered backoff), try the same one once more, then move on |
| 429 "too many per minute" | this model rests as long as it asked; the next one takes over |
| 429 "too many at the same moment" | wait in the queue at this company's door, at most 10 s |
| 503, 529 "overloaded" | another model of the same company may still be fine |
| timeout | move on at once: we have waited long enough |
| 401, 403, 404 | move on: our key or a model name is wrong |
| 400, 413, 422 | one second opinion from another company; if it refuses too, tell the client |

If nobody is left, the client gets a 503 with `Retry-After`. Streams can only fall back before their
first words reach the client (15 s limit). Only health problems count towards the breaker. Bad requests,
wrong names and used-up allowances don't.

**Three guards that look alike:**

| | Protects against | Per | Lives in | Ends when |
|---|---|---|---|---|
| Circuit breaker (`breaker.py`) | a company that is down | company | Redis | one test call succeeds |
| Rest (`rests.py`) | an allowance per minute that is used up | model | Redis | the time it asked for is over |
| Queue at the door (`slots.py`) | too many of our calls at the same moment | company | each gateway process | another call has ended |

Breaker state and latency samples live in Redis so every gateway process
shares them; if Redis is unreachable the breaker lets traffic through.

```
routes (id, team_id → teams, name, policy, providers[] NULL = all, UNIQUE(team_id, name))
Redis: cb:<provider>:fails | :open_until | :probe     lat:<company>/<model> (last 50 samples, 10 min)
       rest:<company>/<model>     deletes itself when the model may be asked again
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

## When 50 requests arrive in the same moment

Before the first call, a request asks Postgres whose key it is, and Redis four small things. Fifty at
once would run 250 times. So requests of the same moment share their trips (`redis_trips.py`, `auth.py`):

```mermaid
sequenceDiagram
    participant R as 50 requests
    participant T as SharedTrips
    participant D as Redis
    R->>T: 50 x "count me", "the budget?", "circuit?", ...
    Note over T: same turn of the event loop:<br/>one trip, equal questions once
    T->>D: one pipeline
    D->>T: all answers
    T->>R: to everybody his own
```

Nobody waits longer for it: the trip starts as soon as the code that is running just now makes a pause.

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

## Refund agent (M8)

```mermaid
sequenceDiagram
    participant C as Customer
    participant A as Agent
    participant G as Gateway
    participant S as Shop (code + rules)
    C->>A: My biryani arrived cold
    A->>G: prompt "refund-agent", message, 4 tools
    G->>A: use get_order(TMT-1042)
    A->>S: get_order, as this customer
    S->>A: items, prices, 45 minutes late
    A->>G: ... and here is the result
    G->>A: use issue_refund(TMT-1042, 350)
    A->>S: issue_refund
    Note over S: own order? delivered? under 48 h?<br/>enough left? under ₹500? Only then: pay.
    S->>A: ok
    A->>G: ... and here is the result
    G->>A: "Sorry! ₹350 are on their way."
    A->>C: answer
```

```
agent_chats (id, customer, messages JSON, created_at)
agent_orders (chat_id → agent_chats, id, customer, restaurant, items JSON, delivery_inr, status, promised_at, delivered_at)
agent_refunds (chat_id, call_id, order_id, amount_inr, reason)      PRIMARY KEY (chat_id, call_id)
agent_tickets (id, chat_id, summary)
```

## Prompt registry and evals (M6)

```mermaid
flowchart LR
    w[write version 2] --> c["compare with version 1<br/>on examples, 2 models"]
    c --> t["A/B test:<br/>10% of conversations"] --> l["make it live<br/>(one pointer moves)"]
    l -. "something wrong?" .-> b[go back: same step]
```

- **In a request:** `prompt.id` → live version (or the test version for some conversations) →
  variables filled in → an ordinary system message. From there on it is a normal request, so the
  black marker, the cache and the traces work as always. A new version changes the cache's
  fingerprint, so old answers are never used for it.
- **A comparison:** examples × versions × models, 4 questions at a time, each through the gateway.

```
prompts (name, description, live_version, test_version, test_percent)
prompt_versions (prompt → prompts, version, template, note, created_at)      never changed
prompt_history (prompt, version, live_at)
feedback (trace_id, team_id, good)
datasets (name, description, examples JSON)
eval_runs (id, prompt, dataset, versions[], models[], examples JSON (copy), status, alive_at)
eval_results (run_id → eval_runs, example, version, model, passed, why, answer, latency_ms, cost_inr, trace_id)
```

## Semantic cache (M4)

```mermaid
flowchart TD
    q[question] --> s{"tools, personal details,<br/>pictures, long, chaos?"}
    s -->|yes| ask[ask the model]
    s -->|no| w{"same team, same context,<br/>same words?"}
    w -->|yes| hit[saved answer]
    w -->|no| c{"anything saved with<br/>this context?"}
    c -->|no| ask
    c -->|yes| e["embedding: nearest questions"] --> t{"similar enough, same numbers,<br/>same 'not'?"}
    t -->|no| ask
    t -->|yes| j{"small model: does one<br/>answer fit both?"}
    j -->|yes| hit
    j -->|no / unsure / too slow| ask
    ask -.->|after the answer| save[(save)]
```

If anything in this picture breaks, the customer still gets a normal answer from the model.

```
teams + (cache_enabled, cache_threshold, cache_ttl_s)
cache_entries (team_id → teams, context, words, question, embedding vector(768), answer JSON,
               cost_inr, created_at)   PRIMARY KEY (team_id, context, words)
```

## Traces and dashboard (M7)

```mermaid
sequenceDiagram
    participant C as Client
    participant G as Gateway
    participant R as Redis Stream
    participant W as Trace worker
    participant P as Postgres
    C->>G: question
    G->>C: answer (here the hot path ends)
    G-)R: trace (nobody waits for this)
    W->>R: anything new?
    R->>W: up to 200 traces
    W->>P: file them (same id twice changes nothing)
    W->>R: confirm and remove
```

- **Worker crashes before confirming:** the next worker gets its notes after 30 seconds.
- **Postgres is down:** traces wait in Redis, nothing is confirmed, the gateway doesn't notice.
- **Worker is down for long:** the newest 10,000 traces are kept, the oldest are dropped.
- **Redis is down:** that trace is lost, the customer still gets the answer.

```
traces (id from the gateway, created_at, team_id, team_name, key_id, session_id, route, policy,
        requested_model, stream, provider, model, status, error_code, prompt_tokens,
        completion_tokens, cost_inr, latency_ms, first_words_ms, overhead_ms, cache, fallback,
        attempts JSON, guardrails JSON, request JSON, response JSON)
        indexes: (created_at), (team_id, created_at), (session_id)
Redis:  traces    the queue; consumer group "filers"
```

## What breaks first at ten times the traffic

1. **What the AI companies allow us.** Our Claude account answers 25 calls in the same moment. At 1.5
   seconds each, that is about 16 answers per second. Then the queue at the door grows, after 10
   seconds it sends customers on to Gemini, and its free allowance is gone after 30 of them. Cure: a
   higher tier, more companies, and the cache.
2. **One program on one core.** An answer costs us about 8 ms of computing, so one gateway process ends
   at about 100 answers per second. Cure: more processes side by side. They keep nothing in their own
   memory that must be shared (limits, budgets and breakers live in Redis).
3. **Long reports.** With 1 million traces the 30-day view takes 13 s on a 2-core machine.
   Cure: a table of hourly sums, filled by the worker.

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
