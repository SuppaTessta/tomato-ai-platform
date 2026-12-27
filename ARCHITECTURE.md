# Architecture

> How it is built and why. Every single decision: [docs/DECISIONS.md](docs/DECISIONS.md).

**The problem.** 40 product teams each called AI companies on their own. The bill was unpredictable, one outage took
customer support down for three hours, nobody knew which prompt was live, and customers' phone numbers stood in the logs.

**The idea.** One gateway in the middle, like the kitchen counter of a canteen: every order passes the same place, so there
it can be checked, sent to the right cook, paid from the right account, and written down.

**Three rules that decide almost everything below:**

1. While somebody waits, do only what the answer needs. Everything else happens afterwards, most of it in another program.
2. If one of our helpers fails (cache, Redis, topic check), the customer still gets an answer. Only checks of *who you are* say
   no when in doubt.
3. Money is counted in one place, and every program of ours pays from a budget, too.

## The parts

```mermaid
flowchart LR
    client["Team apps<br/>(OpenAI library)"] -->|HTTPS| caddy[Front door]
    people["Admins, visitors"] -->|HTTPS| caddy
    ai["AI assistants"] -->|"MCP"| caddy
    caddy -->|"/v1/*"| gw["Gateway<br/>(hot path)"]
    caddy -->|"everything else"| cp["Control plane<br/>(control room, admin API,<br/>MCP server)"]
    caddy -->|"/agent/*"| ag["Refund agent"] -->|like any other app| gw
    gw --> prov[("Claude · Gemini<br/>OpenRouter as spare")]
    gw <-->|"limits, budgets, circuits"| redis[(Redis)]
    gw -->|"keys, cache"| pg[(Postgres<br/>+ pgvector)]
    cp --> pg
    gw -. "after the answer" .-> trays[["two trays<br/>in Redis"]]
    trays -.-> tw["Trace worker"] -.-> pg
    trays -.-> sc["Shadow clerk"] -.->|like any other app| gw
    er["Eval runner"] -->|like any other app| gw
    er --> pg
```

| Part | Job | If it is away |
|---|---|---|
| Gateway (`tomato/gateway`) | the OpenAI-compatible address: who are you, limits, guardrails, routing, cache, fallback | nobody gets answers |
| Control plane (`tomato/control`) | teams, keys, budgets, prompts, reports, web pages, MCP server | no changes and no pictures, but every app keeps working |
| Trace worker (`workers/traces.py`) | files the records of all requests | the dashboard stands still, records wait |
| Eval runner (`workers/evals.py`) | compares prompt versions and models | comparisons wait |
| Shadow clerk (`workers/shadows.py`) | asks a candidate model copies of real requests | shadow tests wait, then drop the oldest copies |
| Refund agent (`tomato/agent`) | our reference app, and the box "Ask the platform" | only these two |

Our own programs use the gateway like any other app, with a key and a budget. That is the best proof that it works, and
their calls show up in the same dashboard.

## Where the hot path ends

The hot path is everything that runs while somebody waits for an answer. One file conducts it, `tomato/gateway/chat.py`, read from
top to bottom. The others in `gateway/`, `providers/` and `guardrails/` do what it asks for:

```
check_card → check_limits → read_form → fill_prompt → check_size → hide_personal_details → read_route → check_topic
           → choose_models → look_in_cache → set_money_aside → call the company → check the JSON → add up the cost
           → finish()
```

**It ends at `finish()`.** At that moment the cost is booked and the answer is complete. What follows, nobody waits for:

1. In the gateway itself, as a task of its own (`_paperwork()`): save the answer for the cache, and drop two notes into trays in Redis, the
   record and (during a shadow test) a copy.
2. In other programs: file the record, ask the candidate of a shadow test, add up dashboards, run comparisons. If they are slow, or crash, no
   request notices. (In the [one container](#two-ways-to-run-the-same-code) all of them share one program, so there they can cost a few
   milliseconds.)

What our own code costs: 3 ms (p50) and 7 ms (p95) with 50 streams at the same time, on a test machine
([what is in it, and what is not](README.md#load-test)). On the free live server it is about 40 ms.

**One trip for everybody.** Before the first call, a request needs several answers from Redis: too fast? too much? has a key
changed? which circuits are open? which models rest? Fifty requests in the same instant would make hundreds of trips. So requests
of the same instant share one (`redis_trips.py`, `lookout.py`):

```mermaid
sequenceDiagram
    participant R as 50 requests
    participant T as SharedTrips
    participant D as Redis
    R->>T: 50 x "count me", "the budget?", "which circuits?", ...
    Note over T: same turn of the event loop:<br/>one trip, equal questions once
    T->>D: one pipeline
    D->>T: all answers
    T->>R: to everybody his own
```

**Whose key is this?** Each gateway process remembers the answer of Postgres for up to a minute. But a key that was just
revoked must stop at once. So every change of a team, a key or a route counts up one number in Redis, the *edition*. It comes back
with the trip above. Another number than before: ask Postgres again.

Only the promise to the budget needs a trip of its own, because it has to know how large the request is
([D122](docs/DECISIONS.md#d122-a-request-promises-its-price-before-it-is-sent-replaces-d27)).

## Resilience

```mermaid
stateDiagram-v2
    [*] --> Closed
    Closed --> Open: within 30 s, 5 failures in a row (it is down)<br/>or 5 that are at least half of all calls (it is sick)
    Open --> HalfOpen: 20 s have passed
    HalfOpen --> Closed: the single test call works
    HalfOpen --> Open: the single test call fails
```

Answers that come in while the circuit is open belong to requests from before. They change nothing, neither good nor bad ones. The 30 seconds
begin with the first call, and when they are over, the counting starts anew. What doesn't count: mistakes of the client, "too many requests",
a model that was asked to think hard and needs long, and fire drills.

The gateway has a list of models, best first for the team's policy. In the first round each company sends its best one, in
the second round the others follow. What happens after a failure depends on what the failure means:

| What happened | What we do |
|---|---|
| 5xx, network error | wait a moment (a random time up to 0.2 s), try the same one once more, then the next |
| 429 "too many per minute" | this model rests as long as it asks for, at most a minute, and the next one takes over |
| 429 "too many at the same moment" | wait in the queue at this company's door, at most 10 s |
| 503, 529 "overloaded" | once more, then the next one. Another model of the same company may still be fine |
| no first word after 5 s (15 s if nobody else can help), or no end after 60 s. Four times as long for models that think hard, like Claude Sonnet | the next one, at once: we have waited long enough |
| 401, 403, 404 | the next one: our key or a model name is wrong |
| 400, 413, 422 | one second opinion from another company. If it refuses, too, the request is wrong: tell the client |

Nobody left: we ask even those whose circuit is open, and wait up to 2 seconds for a resting model. Then the client gets a 503 with
the list of all attempts, and with `Retry-After` if a model is only resting. A stream can only change to another company before its first
words have reached the client. After that, the status is already sent.

**Three guards that look alike:**

| | Protects against | Per | Lives in | Ends when |
|---|---|---|---|---|
| Circuit breaker (`breaker.py`) | a company that is down or sick | company | Redis | one test call works |
| Rest (`rests.py`) | an allowance per minute that is used up | model | Redis | the time it asked for is over |
| Queue at the door (`slots.py`) | too many of our calls at the same moment | company | each gateway process | another call has ended |

## When something of our own fails

| What is away | What a customer notices | Why |
|---|---|---|
| Postgres | nothing for teams that a gateway process has seen since the last change. "Try again in 5 seconds" for others, and for requests with a prompt from the registry | keys are remembered, prompts are not. The newest 2,000 records wait in Redis |
| Postgres, but silent instead of gone | half a second, for one request every five seconds. Then the same as above | the cache asks, waits half a second, and then leaves it alone for a while ([D124](docs/DECISIONS.md#d124-silent-is-worse-than-gone)) |
| Redis | nothing if it is gone, a few seconds if it hangs. Limits, budgets and circuits are off meanwhile, and the records of this time are lost | rather a few rupees too many than 40 teams without AI. The log says it |
| The topic check | nothing. The record says "unchecked" | a small model that is slow must not stop everybody |
| The embedding, or the cache's judge | nothing. The model is asked, as if the cache had found nothing | |
| Trace worker | nothing. The newest 2,000 records wait, older ones are dropped | |
| Disk (nearly) full | nothing. New records are thrown away before Postgres has no room | |
| A mistake in our code | a 500 in OpenAI's form with the number of the request. The details stay in our log | |

A worker confirms a note only after its work is saved. If it crashes, the next one gets the note, and filing twice changes
nothing, because the id is the primary key. "At least once" plus "twice does no harm" is as good as "exactly once".

## Who may do what

| | Look at numbers | Read what was said | Change things | Send requests |
|---|---|---|---|---|
| `ADMIN_TOKEN` | all | all | all | |
| `VIEWER_TOKEN` | all | all | nothing | |
| A visitor's key | all | their own, what our demo programs said, and all prompts, examples and comparisons | what they made themselves | with their budget |
| A product team's key | their own | their own | nothing | with their budget |

Every team, prompt and dataset has an owner. Nobody is an admin until a real `ADMIN_TOKEN` is set. Of each key we only keep a
SHA-256 fingerprint and the first ten characters, so a stolen database opens nothing.

**Fences around the bill:** a platform budget of ₹2,000 a month, ₹150 a day for all teams of strangers together, at most ₹100
a month for one of them, answers of at most 4,096 tokens, 10 MB per request, and limits per address for new teams, comparisons,
shadow tests and the agent. Those last three are paid by teams of our own, each with a monthly budget, and the comparisons of one visitor
may cost ₹10 a day. Before a request is sent, it sets its probable price aside in every fence that it stands in.

**And around the disk:** a test set has at most 200,000 characters, a prompt at most 100 versions, and all that visitors save may
take 30 MB together.

## Data model

```mermaid
erDiagram
    teams ||--o{ api_keys : "opens with"
    teams ||--o{ routes : "names"
    teams ||--o{ cache_entries : "saved answers"
    teams ||--o{ shadow_tests : "is watched by"
    shadow_tests ||--o{ shadow_results : "pairs"
    prompts ||--|{ prompt_versions : "never changed"
    prompts ||--o{ prompt_history : "what was live when"
    eval_runs ||--o{ eval_results : "one per answer"
    teams {
        text name
        text routing_policy
        numeric budget_inr
        bigint token_budget
        text[] blocked_topics
        text owner
    }
    api_keys {
        text key_hash
        int rpm
        timestamp revoked_at
    }
    traces {
        uuid id "made by the gateway"
        text team_name "copied: history survives"
        jsonb attempts
        jsonb guardrails
        numeric cost_inr
        real overhead_ms
    }
    prompts {
        int live_version "promote = move this"
        int test_version
        int test_percent
    }
    cache_entries {
        text context "fingerprint of everything around"
        vector embedding "768 numbers"
        jsonb answer
    }
```

Also: `datasets` (example questions with right answers), `feedback` (thumbs), and the agent's pretend shop (`db/agent.sql`).
`traces` has no foreign key on purpose: a record must be storable whatever happened to its team. Everything is in
[`db/schema.sql`](db/schema.sql), with a comment on every table.

| In Redis | What | How long |
|---|---|---|
| `rl:key:<key>` | times of this key's requests | 60 s |
| `spend:<team>:<month>` | rupees (in millionths), tokens, requests, cache hits. Months follow Indian time | two months |
| `promises:<team>`, `:all`, `:strangers` | what requests on their way will probably cost | until the bill, at most 5 min |
| `cb:<company>:calls`, `:open_until`, `:probe` | the circuit | seconds to minutes |
| `rest:<model>`, `lat:<model>` | seconds to rest, the last 50 response times | minutes |
| `topic:<fingerprint>` | verdict of the topic check | 10 min |
| `teams:edition` | counts every change of a team, key or route | for ever |
| `traces`, `shadows` | the two trays | until filed |

## Translating between companies

Inside, everything speaks OpenAI's format. We always ask the companies for a stream, and put the pieces together if the client wants the
answer in one go. Only a stream shows whether a company is writing or hanging. One adapter per company translates:

- **Anthropic** (`providers/anthropic.py`): a real translation. The system prompt becomes a field of its own, tool calls and their
  results become blocks, neighbours with the same role are merged, stream events become OpenAI's pieces.
- **Gemini** (`providers/openai_compat.py`): has an address that understands OpenAI's format, but not all of it. It refuses fields
  that it doesn't know, wants a stamp of its own on tool calls, and ends streams in its own way. We know this from asking the
  real one, and tests with OpenAI's own library guard it.

What makes each *model* different is data in `tomato/catalog.py`, not special cases in the code:

| Model | $ in / out per 1M tokens | Quality | Thinks |
|---|---|---|---|
| claude-haiku-5-5 | 0.10 / 0.50 (5x above 100k-token prompts) | 3 | off by default |
| claude-sonnet-5-6 | 2.00 / 10.00 | 5 | always |
| gemini-3.1-flash-lite | 0.25 / 1.50 | 1 | minimal |
| gemini-3.5-flash-lite | 0.30 / 2.50 | 2 | minimal |
| openrouter/free | free, only as a spare | 1 | low |

Tokens are counted by the company itself. We estimate only if its count never arrives, because the client hung up, or because we did (where
the app's `max_tokens` ends, D120). Claude says at the beginning how much it has read, so then only the answer and its hidden notes are estimated.

## Semantic cache

```mermaid
flowchart TD
    q[question] --> s{"tools, personal details,<br/>pictures, long, chaos?"}
    s -->|yes| ask[ask the model]
    s -->|no| w{"same team, same context,<br/>same words?"}
    w -->|yes| hit[saved answer]
    w -->|no| c{"anything saved with<br/>this context?"}
    c -->|no| ask
    c -->|yes| e["embedding: nearest questions"] --> t{"similar enough, same numbers,<br/>same letters, same 'not'?"}
    t -->|no| ask
    t -->|yes| j{"small model: does one<br/>answer fit both?"}
    j -->|yes| hit
    j -->|"no / unsure / too slow"| ask
    ask -.->|after the answer| save[(save)]
```

"Similar" is not "the same": *How long does a refund take?* and *How long does a delivery take?* lie close together. That is why
a small model has the last word. With real AI and 36 pairs in English and Hindi: no wrong answer, 13 of 16 shortcuts found. The rule that both
questions must be in the same language came later ([D125](docs/DECISIONS.md#d125-the-same-words-are-the-same-letters-in-the-same-language)).
Teams never share answers.

## Guardrails

| Guard | Where | If it fails itself |
|---|---|---|
| Personal details → `[PHONE_1]`, `[EMAIL_1]`, … | in the whole request, before the topic check, the companies and the record. And in every line that we write into the log | it can't fail separately: it is plain code in the request |
| Banned topics | everything the user has written since the last answer: first the words, then the cheapest model picks a topic from the team's list | the message passes, the record says "unchecked" |
| JSON that fits the client's schema | after the answer: one repair with the list of mistakes | 502 with the list, never broken data |

## Prompts and comparisons

```mermaid
flowchart LR
    w[write version 2] --> c["compare with version 1<br/>on examples, 2 models"]
    c --> t["A/B test:<br/>10% of conversations"] --> l["make it live<br/>(one pointer moves)"]
    l -. "something wrong?" .-> b[go back: same step]
```

A version is never changed after it was saved. Which one is live is one number, so promoting and going back take one click and no
deployment. A comparison asks every example with every version on every model, through the gateway, and says who won. Because
both versions answered the same questions, only the questions count on which they differ: if a coin could easily have produced
the same result, the page says "No clear winner" (`tomato/evals.py`).

## Shadow tests

"What if this team used the other model?" The gateway puts copies of some requests with their answers into a tray, *after* the
customer has got his. A clerk asks the candidate, and a third model judges which answer is better, without knowing the names, and
with a coin deciding which one it reads first. If the candidate wants to use a tool, that is only written down: nobody gets a
refund twice. The report says who is better and how sure that is, shows the judge's reason for every pair, and compares time and
price, also for each of today's models. Below 20 judged pairs it says "too little to decide".

## Refund agent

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

A model can be talked into anything. So the prompt says what is fair (cold food: how much?), and the code sets the limits: only the customer's own
order, only if it was delivered, within 48 hours, never more than is left, at most ₹500. Whoever lies well can get what an honest customer would
have got for the same story, and not a rupee more. The same call can't pay twice: conversation and call number are the primary key of `agent_refunds`.

## Two ways to run the same code

| | Many containers | One container |
|---|---|---|
| Started by | `docker-compose.yml` | `deploy/onebox.sh` |
| Who sends requests to the right part | Caddy | `doorman()` in `tomato/onebox.py`, same rules |
| Our programs | one container each | one program |
| Postgres, Redis | a container each | beside it, in the same container |
| If one part crashes | only that part restarts | everything restarts (6 to 12 seconds) |
| Memory | about 450 MB | about 180 MB |
| Made for | real traffic: gateway and trace worker can run several times | a small free server |

The path of a request is the same in both, and so is the place where the hot path ends. What the one container doesn't have are
walls: a part that kept the processor busy would slow down the gateway, too.

## What breaks first at ten times the traffic

Ten times what? The brief gives no number, so this is our assumption: 40 teams with 5,000 requests a day each are 200,000 a day. A tenth of
them come in the busiest hour, about 6 per second, and 15 per second in its worst minutes. Ten times that is 150 per second.

1. **What the AI companies allow us.** Our Claude account answers 25 calls in the same moment. At 1.5 seconds each, that is
   about 16 answers per second. Then the queue at the door grows, after 10 seconds it sends customers on to Gemini, and its
   free allowance is gone after 30 of them. Cure: a higher tier, more companies, and the cache.
2. **One program on one core.** A streamed answer of 40 words costs us about 10 ms of computing, so one gateway process ends at about
   100 answers per second. Cure: more processes side by side. What they must share (limits, budgets, circuits) already lives in Redis.
3. **Long reports.** With 1 million records the 30-day view takes 13 s on a 2-core machine. Cure: a table of hourly sums, filled
   by the worker.

## Trade-offs

| We chose | Instead of | The price |
|---|---|---|
| One codebase, several programs | one repository per service | everybody must agree on the shared parts |
| Raw SQL | an ORM | more typing. But every query on the hot path is visible |
| Redis Streams as queue | Kafka | not for millions of notes per second. But it was there already |
| A schema file that can run twice | a migration tool | big changes of tables need care. A real team would use Alembic |
| Web pages in plain JavaScript | React and a build step | we draw our own charts. But there is nothing to install, and nothing goes out of date |
| Waiting for the first piece of a stream before we reply | replying at once | the client gets the "200" a little later. But we can still change to another company |
| Fixed prices in `catalog.py` | asking the companies | somebody must update them |
