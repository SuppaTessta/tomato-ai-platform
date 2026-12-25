# Tomato AI Platform

An internal AI platform for "Tomato": one **OpenAI-compatible gateway** that all
40 product teams call instead of calling LLM providers directly. It adds
routing, fallbacks, caching, guardrails, budgets, a prompt registry, evals and
tracing, and is proven by a refund-resolution agent that runs through it.

Built solo for **India AI Open 2026, Round 2 (AI Engineer, Scale)**, 21–27 Dec 2026.

**Live: <https://tomato-ai-platform-production.up.railway.app>** with the real Claude and Gemini behind it.
Click **"Try it without a key"**. To send requests, get a key: `POST /api/eval/team`.

- Architecture, data model and trade-offs: [ARCHITECTURE.md](ARCHITECTURE.md)
- Every decision and the alternatives rejected: [docs/DECISIONS.md](docs/DECISIONS.md)
- How AI tools were used: [docs/AI_USAGE_LOG.md](docs/AI_USAGE_LOG.md)

## Feature status

| # | Requirement | Status |
|---|---|---|
| M1 | Gateway: chat completions, SSE streaming, tool calls, ≥2 providers, per-team keys | ✅ Done (Claude and Gemini live, OpenRouter as a spare if a key is set; works with the official OpenAI SDK) |
| M2 | Routing policies, fallback, retries, backoff, circuit breaker, chaos header | ✅ Done (cheapest / fastest / best-quality, named routes, Redis-backed breaker; busy models rest, and a queue waits at a full company's door) |
| M3 | Per-team token and ₹ budgets, per-key RPM, clear 429s | ✅ Done (sliding window, monthly budgets, provider-accurate accounting, admin API) |
| M4 | Semantic cache (embeddings, threshold, TTL, per team, hit rate) | ✅ Done (Gemini embeddings + pgvector; five locks against wrong answers, among them a small model as judge. 36 test pairs with real AI: 13 of 16 shortcuts found, 0 wrong answers) |
| M5 | Guardrails: PII redaction, blocked topics, JSON-schema repair | ✅ Done (phone, email, Aadhaar, PAN, cards; also Hindi and Bengali digits; logs cleaned too) |
| M6 | Prompt registry and evals | ✅ Done (versions with variables, promote and go back with one click, datasets, comparison of versions × models in the background, A/B test) |
| M7 | Async traces and dashboard | ✅ Done (one trace per request through a queue; p50/p95, error rate, spend by team; every request in full) |
| M8 | Refund agent through the gateway | ✅ Done (4 tools on a pretend shop, money rules in code, prompt from the registry, every step visible) |
| G1 | Admin UI | ✅ Done (teams, keys, budgets, policies, named routes) |
| G2 | Load test (50 streams, p95 overhead < 50 ms) | ✅ Done: p95 is 14 ms, see [Load test](#load-test) |
| G3 | Shadow traffic | ⬜ Not built (see D82) |
| Bonus | MCP server over the platform, "ask the platform" box | ✅ Done (`/mcp`, five read-only tools) |
| Bonus | A/B test of prompt versions with online metrics | ✅ Done (share of conversations, errors, p50, cost, thumbs) |
| Bonus | Personal details in Hindi text | ✅ Done (Hindi, Bengali and other Indian digits, numbers written as words) |
| Test hooks | `POST /api/eval/team`, `GET /api/eval/providers` | ✅ Done |

"Done" means: built, covered by tests (471 of them), and seen working on the live link with real AI. On
24 December the live server passed all 17 stops of [the tour](#does-everything-work-take-the-tour): 35
requests for ₹0.56.

## API contract

```
POST /v1/chat/completions      OpenAI-compatible. stream:true and tools supported.
                               Authorization: Bearer <team api key>
                               model: "auto" (or any unknown name) = team routing policy
                               model: "<provider>/<model>" = ask for one model
                               reasoning_effort = how much it may think (default: least)
                               X-Tomato-Route: <name>   (optional named route)
                               X-Tomato-Chaos: fail-provider=<name>   (test hook)
                               X-Tomato-Session: <id>   (groups calls in the traces)
                               X-Tomato-Cache: off      (a fresh answer, please)
                               "prompt": {"id": "name", "variables": {...}, "version"?: 2}
                               in the body = instructions from the prompt registry
                               response_format json_schema / json_object: checked, with one
                               automatic repair; 502 invalid_json_output if that fails too
                               Response headers: X-Tomato-Provider, -Model, -Route,
                               -Fallback (true/false), -Attempts, -Trace-Id, -Hidden,
                               -Cache (hit/miss/off), -Cache-Similarity, -Prompt (name@version)
                               Banned topic: 400 with code blocked_topic
                               Over a limit: 429 with code rate_limit_exceeded
                               (+ Retry-After) or budget_exceeded
POST /v1/feedback              {"trace_id", "good": true|false}: thumbs up or down for an answer
GET  /v1/usage                 this team's tokens, ₹ and cache hit rate this month, and its limits
GET  /v1/models
GET  /v1/providers/health      per provider: circuit; per model: median latency, seconds it still rests
POST /api/eval/team            {"rpm"?, "budget_inr"?, "blocked_topics"?} -> {"api_key"}
GET  /api/eval/providers       -> {"providers": [...]}
```
The `/api/eval/*` hooks only exist when `EVAL_HOOKS_ENABLED=true`.

**Admin API** (`Authorization: Bearer <key>`: admin, test or viewer key; disabled until a real ADMIN_TOKEN is set):
```
GET|POST /api/admin/teams                  list / create (returns the API key once)
GET|PATCH /api/admin/teams/{id}            view / change budgets, policy, blocked topics, cache settings
DELETE /api/admin/teams/{id}/cache         forget the team's saved answers
POST /api/admin/teams/{id}/keys            add a key          PATCH|DELETE /api/admin/keys/{id}
PUT|DELETE /api/admin/teams/{id}/routes/{name}   named routes
GET|POST /api/admin/prompts                list / create        GET .../prompts/{name}
POST /api/admin/prompts/{name}/versions    a new version (not live yet)
POST /api/admin/prompts/{name}/live        {"version": 2}: promote, or go back
POST /api/admin/prompts/{name}/test        {"version": 2, "percent": 10}: A/B test, 0 ends it
GET /api/admin/prompts/{name}/results      each version with real users
GET /api/admin/datasets    GET|PUT .../datasets/{name}      example questions with right answers
GET|POST /api/admin/evals  GET .../evals/{id}  POST .../evals/{id}/stop    comparisons
GET /api/admin/metrics?hours=1|24|168|720&team=  the dashboard's numbers
GET /api/admin/traces?team=&outcome=&session=    the newest requests    GET .../traces/{id}
```
`VIEWER_TOKEN` opens everything that only reads. For `TESTER_TOKEN` see [Test logins](#test-logins).

**For AI assistants (MCP):** the same numbers at `/mcp`, with the admin or the viewer key. For example:
```bash
claude mcp add --transport http tomato https://<live link>/mcp --header "Authorization: Bearer <viewer key>"
```
Then ask: "Which team spent the most yesterday?"

## Run it locally

**With Docker (closest to production):**
```bash
cp .env.example .env        # then add at least two provider keys, a DB password and an ADMIN_TOKEN
docker compose up -d --build
curl localhost/healthz
docker compose run --rm gateway python -m tomato.tools.check    # do all keys and models work?
```

**Without Docker (how the tests run):** needs Python 3.13, Postgres 16 with
pgvector, and Redis.
```bash
pip install -r requirements-dev.txt
# a database "tomato" owned by user "tomato" (password "tomato") on localhost
pytest                      # uses mock providers, no keys needed
export MOCK_PROVIDER_ENABLED=true EVAL_HOOKS_ENABLED=true ADMIN_TOKEN=my-local-key
uvicorn tomato.gateway.app:app --port 8000
uvicorn tomato.control.app:app --port 8001      # the control room: http://localhost:8001
python -m tomato.workers.traces                 # files the traces
python -m tomato.workers.evals                  # compares prompt versions
uvicorn tomato.agent.app:app --port 8002        # the refund agent (its page needs the front door, see deploy/Caddyfile)
```

**Try it with the OpenAI SDK:**
```python
import httpx, openai

key = httpx.post("http://localhost:8001/api/eval/team", json={}).json()["api_key"]
client = openai.OpenAI(api_key=key, base_url="http://localhost:8000/v1")
print(
    client.chat.completions.create(model="auto", messages=[{"role": "user", "content": "hi"}])
    .choices[0]
    .message.content
)
```

## Load test

How much time does the gateway itself add when 50 answers are streamed at once? The provider's
time is left out: a pretend provider writes into its answer when the question arrived and when
each word was sent (details in `tomato/tools/loadtest.py`).

1,000 streams, 50 at the same time, each question different, with login, limits, budget, hidden
phone number, cache lookup, routing and trace. 0 errors.

| Added by the gateway | p50 | p95 | p99 | worst |
|---|---|---|---|---|
| until the first word | 6.2 ms | **14.1 ms** | 23.8 ms | 49.9 ms |
| to each later word | 0.5 ms | 0.6 ms | 0.6 ms | 0.7 ms |
| worst case: all 50 start in the very same instant (`--burst`) | 21.7 ms | **29.8 ms** | | |

This is the middle one of three rounds (of five for the worst case). Measured on 24 Dec 2026 on a
2-core cloud machine on which everything ran at once: two gateway processes, Postgres, Redis, the
pretend provider and the test itself.

**The same test on the live server**, which is a free one and shares its machine with many others: 0
errors in 3,000 streams, p50 12 ms, p95 42, 43 and 96 ms in three rounds in the daytime; worst case 53 to
97 ms. How busy the neighbours are decides more there than our code
([D94](docs/DECISIONS.md)). With the real Claude: 0 errors in 1,300 streams, 50 at once.

Run it yourself:

```bash
docker compose -f docker-compose.yml -f deploy/loadtest.yml run --rm loadtest
docker compose up -d --remove-orphans       # afterwards: sends the test's two helpers home
```

## Test logins

The control room is the live link itself. **"Try it without a key"** signs you in with the test
login. With it you can create teams, keys, prompts and datasets, compare prompt versions, switch
them live, and talk to the refund agent. It can't change what the platform's own programs need,
and it can't delete. (The key itself is at `GET /api/guest`, for example for the API or MCP.)

The admin key is not published. To send requests to the gateway, create a team in the control
room, or with `POST /api/eval/team`.

## Deploy for free, without a card (Railway)

A free server has room for one small program, so there everything runs in one container: our code as
one Python program ([tomato/onebox.py](tomato/onebox.py)), and beside it a small Postgres and Redis
([deploy/onebox.sh](deploy/onebox.sh)). It needs about 180 MB of memory, and a disk.

1. [railway.com](https://railway.com): sign in with GitHub, **New Project**, **GitHub repo**, this repository.
   Railway starts it at once. It has no keys yet, and that is fine.
2. Click on the service, **Settings**: choose the region now, because a disk can't move later.
3. **Variables**, **Raw Editor**, and paste this with your own values. (Railway may also suggest variables
   that it found in `.env.example`. They are for the setup below, so leave them out.)

   ```
   ANTHROPIC_API_KEY=your key
   GEMINI_API_KEY=your key
   ADMIN_TOKEN=a long password of your own
   PORT=8080
   RAILWAY_DEPLOYMENT_DRAINING_SECONDS=15
   SELF_TEST=yes
   ```
4. Right-click on the canvas, **Volume**, connect it to the service, mount path `/data`.
5. **Settings**, **Networking**, **Generate Domain** (port 8080).
6. The **Deploy** button that has collected all these changes.

With `SELF_TEST=yes`, every model gets one small question after the start and the tour below runs. The
result is in the deploy log. Then remove this variable, or every start costs about a rupee. From now on,
every push to `main` is installed by itself. When the 30-day trial ends, choose the free plan and deploy
once more.

The same container runs on any host that builds a `Dockerfile`. With `DATABASE_URL` and `REDIS_URL` it
uses a database and a Redis from elsewhere and needs no disk.

## Deploy on one server

A small Ubuntu 24.04 server is enough (2 GB of memory, better 4; 20 GB of disk; HTTP and HTTPS
allowed in its firewall):

```bash
curl -fsSL https://raw.githubusercontent.com/SuppaTessta/tomato-ai-platform/main/deploy/setup.sh -o setup.sh && bash setup.sh
```

The script installs Docker, asks for the keys of the AI companies, makes all other secrets itself,
starts everything with https, asks every model one small question, and finally takes the tour below.
Run it again to install a newer version, or `bash setup.sh keys` to enter other keys.

## Does everything work? Take the tour

```bash
python -m tomato.tools.tour https://<live link>
```

It behaves like a visitor who knows only the public address: gets a key from the test hook, uses
every feature once (streaming, tool call, each provider shut by the chaos header, limits, banned
topic, hidden phone number, JSON check, cache, prompt versions, comparison, refund agent, dashboard,
MCP), and prints what it saw. It takes about a minute and costs about one rupee.

## Project layout

```
tomato/
  config.py              settings from environment variables
  catalog.py             the model menu: prices, quality, thinking habits
  db.py, security.py     database pool; API-key creation and hashing
  teams.py               create team + key
  budgets.py             monthly spend per team (shared by gateway and control plane)
  prompts.py             named prompts: versions, variables, A/B test
  evals.py               examples, and how answers are graded
  embeddings.py          a text's place on the "map of meanings" (Gemini)
  redis_trips.py         one trip to Redis for everybody who asks at the same moment
  logs.py                keeps personal details out of every log line
  guardrails/            pii.py (black marker), topics.py (banned topics), structured.py (JSON check)
  providers/             one adapter per LLM company, all speaking OpenAI format
    base.py              the phone line: connections, errors, and what each error means
    slots.py             the queue at the door, if a company answers only some at once
  gateway/               data plane (hot path): /v1/chat/completions
    chat.py              one request, step by step: start reading here
    cache.py             semantic cache and its five locks
    trace.py             the life story of a request, sent to a queue
    routing.py           provider order per policy
    executor.py          retries, backoff, fallback, chaos
    breaker.py           circuit breaker: a company that is down gets a pause (state in Redis)
    rests.py             a model whose allowance is used up rests, its sister takes over
    latency.py           latency samples for the "fastest" policy
    limits.py            requests-per-minute limit (Redis + Lua)
  control/               control plane: test hooks, admin API
    access.py            who may look, who may try things, who may change everything
    observability.py     the dashboard's numbers, read from the traces
    registry.py          prompts, datasets, comparisons
    mcp_server.py        the numbers as tools for AI assistants
    static/              the control room (web page): plain JavaScript, no build step
  agent/                 the refund agent, our reference app
    loop.py              ask, use a tool, show the result, ask again
    shop.py              pretend orders, and the rules for money
    tools.py, seed.py    what it can do; its first prompts and test cases
    analyst.py           "ask the platform": a tiny agent that uses our MCP server
    app.py               their web service: /agent/*
  onebox.py              all of the above in one program, for a small free server
  workers/traces.py      files the traces: queue -> Postgres
  workers/evals.py       compares prompt versions in the background
  tools/check.py         do all keys, models and cache locks work?
  tools/tour.py          the judges' tour: every feature once, from outside
  tools/selftest.py      check and tour after a start, for hosts without a command line
  tools/loadtest.py      load test with a pretend provider
db/schema.sql            database tables (db/agent.sql: those of the agent)
deploy/                  Caddyfile (https front door), setup.sh (one script for a server), loadtest.yml,
                         onebox.sh (starts everything in one container)
tests/                   pytest suite
```
