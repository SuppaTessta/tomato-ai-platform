# Tomato AI Platform

[![checks](https://github.com/SuppaTessta/tomato-ai-platform/actions/workflows/checks.yml/badge.svg)](https://github.com/SuppaTessta/tomato-ai-platform/actions/workflows/checks.yml)

Tomato delivers food, and its 40 product teams all use AI. This platform stands between them and the AI companies:
**one address that speaks the OpenAI format**. It chooses the model, takes over when a company is down, keeps every team
inside its budget, hides phone numbers, and records what happened.

### [Open the live platform](https://tomato-ai-platform-production.up.railway.app)

No sign-up. "Try it yourself" gives you a team of your own, a key and ₹5 to spend. Real Claude and Gemini answer.

![The start page: what the platform does, live numbers, and one real request step by step](docs/pictures/start.png)

Built solo for India AI Open 2026, Round 2 (AI Engineer, Scale), 21 to 27 December 2026.

## Look at it in three minutes

1. **[Shut a provider down](https://tomato-ai-platform-production.up.railway.app/#playground/outage).** One AI company
   "fails", another one answers in the same request. Under the answer you see every step and what it cost.
2. **[Hide a phone number](https://tomato-ai-platform-production.up.railway.app/#playground/phone)**, also in Hindi. The
   model never sees it, and neither does the log.
3. **[Ask for a refund](https://tomato-ai-platform-production.up.railway.app/#agent).** An agent looks up the
   order and decides. Try to trick it: the money rules are in the code, not in the prompt.
4. **[Open the overview](https://tomato-ai-platform-production.up.railway.app/#overview).** Is everything healthy? What will
   this month cost? Who is close to a limit?

## Feature status

Everything that the brief asks for is built, tested, and running on the live link.

| Asked for | Status | How it works here | Start reading |
|---|---|---|---|
| M1 Gateway | ✅ | OpenAI format with streaming and tool calls. Claude and Gemini, OpenRouter as a spare | [`gateway/chat.py`](tomato/gateway/chat.py) |
| M2 Routing and resilience | ✅ | Cheapest, fastest, best quality. Retries, fallback, circuit breaker, chaos header | [`gateway/executor.py`](tomato/gateway/executor.py) |
| M3 Budgets and rate limits | ✅ | Rupees and tokens per team and month, requests per key and minute, clear 429s | [`budgets.py`](tomato/budgets.py) |
| M4 Semantic cache | ✅ | Finds the same question in other words. Five checks stop a wrong answer | [`gateway/cache.py`](tomato/gateway/cache.py) |
| M5 Guardrails | ✅ | Personal details become labels, banned topics are refused, JSON is checked and repaired once | [`guardrails/`](tomato/guardrails) |
| M6 Prompt registry and evals | ✅ | Numbered versions, comparison of versions and models with a verdict, one click to go live or back | [`control/registry.py`](tomato/control/registry.py) |
| M7 Traces and dashboard | ✅ | One record per request, written after the answer. p50, p95, errors, spend by team | [`gateway/trace.py`](tomato/gateway/trace.py) |
| M8 Reference agent | ✅ | A refund agent with four tools, which only talks to models through this gateway | [`agent/loop.py`](tomato/agent/loop.py) |
| G1 Admin pages | ✅ | Teams, keys, budgets, policies, named routes | [`control/admin.py`](tomato/control/admin.py) |
| G2 Load test | ✅ | 50 streams at once: the gateway adds **7 ms** (p95), the goal was under 50 | [below](#load-test) |
| G3 Shadow traffic | ✅ | A candidate model answers copies of real requests, a judge compares. No customer waits for it | [`workers/shadows.py`](tomato/workers/shadows.py) |
| Bonus | ✅ | MCP server and a box that answers questions about the platform, A/B tests of prompts, personal details in Hindi and Bengali digits | [`control/mcp_server.py`](tomato/control/mcp_server.py) |
| Test hooks | ✅ | `POST /api/eval/team`, `GET /api/eval/providers` | [API](docs/API.md#test-hooks) |

## How it works

![A moving picture: a request passes the gateway, Claude is down, Gemini answers, and only then the record is written](docs/pictures/journey.svg)

Everything that can wait happens after the answer, in other programs, so it can't slow down or break anybody's request. (On the free live server all
parts share one program, so there a heavy report can cost a request a few milliseconds.) More in **[ARCHITECTURE.md](ARCHITECTURE.md)**.

## Use it

```python
from openai import OpenAI

client = OpenAI(base_url="https://tomato-ai-platform-production.up.railway.app/v1", api_key="your key")
reply = client.chat.completions.create(model="auto", messages=[{"role": "user", "content": "Where is my order?"}])
```

A key: `curl -X POST https://tomato-ai-platform-production.up.railway.app/api/eval/team`. More in [examples/](examples)
(a first question, streaming and tools, a fire drill) and in the [API description](docs/API.md).

## Setup

**A demo without any key.** It needs only Docker. A pretend AI plays all three companies, so it costs nothing:

```bash
git clone https://github.com/SuppaTessta/tomato-ai-platform.git && cd tomato-ai-platform
docker compose -f deploy/demo.yml up --build          # then open http://localhost, admin key: demo-admin-localhost
```

Port 80 is taken? Put `PORT=8080` in front. Remove everything again: `docker compose -f deploy/demo.yml down --rmi all`.

**With real models.** [`.env.example`](.env.example) explains the settings. You need two AI keys, a database password and
an `ADMIN_TOKEN`:

```bash
cp .env.example .env                                  # and fill it in
docker compose up -d --build
docker compose run --rm gateway python -m tomato.tools.check       # do all keys and models work?
```

**The tests.** They need Python 3.13, Postgres with pgvector, and Redis, but no keys:

```bash
docker run -d -p 5432:5432 -e POSTGRES_USER=tomato -e POSTGRES_PASSWORD=tomato -e POSTGRES_DB=tomato pgvector/pgvector:pg16
docker run -d -p 6379:6379 redis:7-alpine
pip install -r requirements-dev.txt && pytest
```

On a server, free or your own: [docs/DEPLOY.md](docs/DEPLOY.md). When something is wrong: [docs/RUNBOOK.md](docs/RUNBOOK.md).

## Test logins

| Who | Key | May |
|---|---|---|
| A visitor | "Try it yourself" on the live page | send requests, create teams, prompts and comparisons, change what is their own, and look at all the rest, except what other teams asked and got back |
| A test program | `POST /api/eval/team`, no login needed | the same |
| The admin of your own demo | `demo-admin-localhost` | everything |
| The admin of the live server | not published | |

## Load test

How much time does the gateway itself add while 50 answers are streamed at once? A pretend AI company notes when each
question arrives and when it sends each word, so its own time can be subtracted
([how](tomato/tools/loadtest.py)). Every request is complete: key, limits, budget, a phone number to hide, cache, routing,
record.

| 1,000 streams, 50 at the same time, 0 errors | p50 | p95 | p99 |
|---|---|---|---|
| until the first word | 3.2 ms | **7.3 ms** | 10.5 ms |
| to each later word | 0.4 ms | 0.5 ms | 0.5 ms |
| worst case: all 50 start in the same instant, until the first word | 22 ms | **40 ms** | 46 ms |

The middle one of five rounds, 25 December 2026, on a cloud machine with two cores that ran everything at once: two gateway
processes, Postgres, Redis, the pretend company and the test. On the free live server, whose neighbours we can't choose, p95
was 42 to 96 ms in the daytime (24 December, 3,000 streams, 0 errors).

After the setup with real models, you can run it yourself. It costs nothing, because the pretend company answers:

```bash
docker compose -f docker-compose.yml -f deploy/loadtest.yml run --rm loadtest
docker compose up -d --remove-orphans                 # afterwards: sends the test's two helpers home
```

## Does everything work?

In this folder, after `pip install -r requirements.txt`:

```bash
python -m tomato.tools.tour https://tomato-ai-platform-production.up.railway.app
```

The tour behaves like a visitor who knows only the address. It uses every feature once, in 18 stops, and prints what it saw.
With real models it costs about a rupee. On 25 December 2026, all 18 passed on the live server. The same tour, with the pretend AI, runs on every push, together with the tests,
ruff and mypy.

## What it can't do

- Names, street addresses and text inside pictures are not recognised as personal details.
- Whether a banned topic is meant is decided by a small model. In an exam with 77 messages, Claude Haiku was wrong once, and
  Gemini three times. If nobody answers, the request passes and the record says "unchecked".
- The cache is careful: with 36 test pairs in English and Hindi it gave no wrong answer, but missed 3 of 16 it could have
  used.
- If Claude is down, Gemini takes over, and behind it OpenRouter. Our keys for both are free: about 30 questions a minute at
  Gemini, and 50 a day at OpenRouter. After that, customers get a 503 that says when to come back.
- The live server is one small free container. If it restarts, it is away for about ten seconds.

## AI usage log

I built this with Claude (Anthropic) as pair programmer. **[The log](docs/AI_USAGE_LOG.md)** says for every day what the AI did,
how it was checked, and where it was wrong. In short:

- **The AI** read the documentation of the AI companies, and wrote most of the code, the tests and these texts.
- **I** chose the scope, the stack, the AI companies and the host, typed in all keys myself, ran the long comparisons and shadow tests
  on the live server, and asked for the reason behind every decision.
- **How it was checked:** the code was broken on purpose 53 times, to see if the tests notice. They did 49 times, and the gaps were
  closed. And the real models on the live server showed what no pretend model can, like an answer 280 times longer than the app had
  asked for ([D120](docs/DECISIONS.md#d120-max_tokens-is-what-the-app-can-read-revises-d35)).

## Documents

| | |
|---|---|
| [docs/PRODUCT.md](docs/PRODUCT.md) | for whom it is, how we know that it helps, what we left out, what comes next |
| [ARCHITECTURE.md](ARCHITECTURE.md) | the parts, the data model, where the hot path ends, what happens when something fails |
| [docs/DECISIONS.md](docs/DECISIONS.md) | 121 decisions: what, why, and what was rejected. With a list of ten to read first |
| [docs/API.md](docs/API.md) | addresses, headers, errors |
| [docs/DEPLOY.md](docs/DEPLOY.md) | a free server, a server of your own |
| [docs/RUNBOOK.md](docs/RUNBOOK.md) | what to do when something is wrong |
| [docs/AI_USAGE_LOG.md](docs/AI_USAGE_LOG.md) | what AI did, and how it was checked |

## Where things are

```
tomato/
  gateway/      the hot path. Start with chat.py: one request, step by step
  providers/    one translator per AI company
  guardrails/   personal details, banned topics, JSON
  control/      the control room: admin API, dashboard numbers, MCP server, web pages (static/)
  agent/        the refund agent, and the box that answers questions about the platform
  workers/      what happens after the answer: records, comparisons, shadow tests, example teams
  tools/        check, tour, load test, pretend AI
  onebox.py     all of it in one program, for a small free server
db/             the tables
deploy/         containers, front door, installation
examples/       three small programs to copy
tests/          pytest
```
