# When something is wrong

For whoever looks after the platform. `$SITE` is its address, `$ADMIN` the admin key. On a server that was made by
[`setup.sh`](../deploy/setup.sh), go to `~/tomato-ai-platform` first and put `sudo` in front of every `docker`.

**The first two minutes:** open the [overview](https://tomato-ai-platform-production.up.railway.app/#overview). Its first box, "Is
everything healthy?", shows for each AI company whether we use it and how the last 24 hours were. Then look at the newest failed
requests: `#requests/only/failed`. Each of them says step by step what happened.

| What you see | Go to |
|---|---|
| Answers come from another model than usual, or are slow | [An AI company is down](#an-ai-company-is-down) |
| Teams complain about "429" | [A team reaches its limit](#a-team-reaches-its-limit) |
| The bill grows too fast | [Money](#money) |
| A key was published somewhere | [A key has leaked](#a-key-has-leaked) |
| Answers are suddenly strange | [A bad prompt is live](#a-bad-prompt-is-live), [the cache](#a-wrong-answer-comes-from-the-cache) |
| The dashboard stands still, but apps work | [Records don't arrive](#records-dont-arrive) |
| Every request fails | [Nothing works](#nothing-works) |

## An AI company is down

**By itself:** the gateway tries once more, then asks the next company in the same request. After five failures in a row, or five
failures that are at least half of all calls (both within 30 seconds), it stops asking this company. Every 20 seconds a single
call tests whether it is back. When that works, everything is as before. (Fire drills with the chaos header don't open the circuit, because
other teams would notice. To see it open and close, stop the pretend AI of the demo: `docker compose -f deploy/demo.yml stop pretend-ai`.)

**You:**
1. Look at the company's status page. `GET $SITE/v1/providers/health` shows what we see.
2. If it takes longer, watch the second company's allowance. A free Gemini key allows only about 15 requests per minute and model. A
   paid key helps most. `OPENROUTER_API_KEY` adds a free spare, but only a small one: 50 requests a day.
3. Is it our own key? The record says 401 or 403 then. Enter a new one, start again, and run `python -m tomato.tools.check` inside the
   container.

**Practise it:** send `X-Tomato-Chaos: fail-provider=anthropic`, or press "Shut a provider down" in the playground.

## A team reaches its limit

The code in the error says which one.

- `rate_limit_exceeded`: too many requests in one minute. A program in an endless loop? Look at the team's requests. If it is honest
  growth, give the key a new limit. It counts from the next request on:

  ```bash
  curl $SITE/api/admin/teams -H "Authorization: Bearer $ADMIN"           # shows the id of every key
  curl -X PATCH $SITE/api/admin/keys/<key id> -H "Authorization: Bearer $ADMIN" -H "Content-Type: application/json" -d '{"rpm": 120}'
  ```
- `budget_exceeded`: the month's rupees or tokens are used up. The overview had warned: "Who is close to a limit?". Click on the team
  there and raise its budget, or let it wait for the 1st of the month (Indian time).
- "What is left of the budget is set aside for requests that are being answered right now": many requests at once, and little left. It passes
  within seconds. If it comes often, the budget is too small.
- "The platform's budget for all teams is used up": that is the fence around everybody, `PLATFORM_BUDGET_INR` in the settings.

## Money

In these settings, **0 means "no limit"**, not "no rupee".

1. Overview, "What will this month cost?", then the spending by team and by model.
2. One team is the reason: open its requests and find out why. A smaller budget works at once.
3. Strangers are the reason: their own teams can't spend more than `STRANGERS_DAY_INR` a day together. To let nobody new in, set
   `GUEST_LOGIN=false` and `EVAL_HOOKS_ENABLED=false`. Whoever is already in keeps the key.
4. Our own programs are the reason: comparisons, shadow tests, the refund agent and the question box are paid by teams of ours ("Evals",
   "Shadow tests", "Refund agent", "Platform analyst"), also when a visitor uses them. Each of them has a monthly budget.
   `EXAMPLES_PER_HOUR=0` stops the example teams.

**What nobody sees yet:** a request with a wrong key gets a 401, but leaves no record and has no speed limit. Each one costs one question to
Postgres. If somebody tries keys by the thousand, stop them at the front door.

## A key has leaked

- **A team's key:** Teams, the team, "Add a key", give it to the team, then "Revoke" the old one. A revoked key stops working with the next
  request. The team's records show what it was used for.
- **The admin key:** put a new `ADMIN_TOKEN` (at least 16 characters) into the settings. On Railway: Deploy. On a server: `docker compose up -d` (a plain `restart`
  keeps the old settings!). Then look for teams, keys and prompts you don't know.
- **The key of an AI company:** revoke it on their website first, then enter the new one in the settings. It was never in this repository:
  `git log -p | grep -E "sk-ant-[A-Za-z0-9]{8}|AIza[A-Za-z0-9_-]{20}"` finds nothing.

## A bad prompt is live

Prompts, the prompt, the last good version, "Make version 1 live". That moves one pointer, and the next request uses it. The history on the
same page says who made which version live, and when. If only some conversations are strange, an A/B test may be running: end it
there. Afterwards, add the strange question to the examples, so that the next comparison catches it.

## A wrong answer comes from the cache

The record's stop "Cache" says how similar the earlier question was. The question itself is in the database:
`SELECT question, answer FROM cache_entries WHERE team_id = '…' ORDER BY created_at DESC`.

Teams, the team, "Forget all saved answers". If it happens more than once, raise the similarity it needs (0.90 is normal), or switch
the cache off for this team. One request alone can ask for a fresh answer: `X-Tomato-Cache: off`.

## A personal detail was not hidden

1. Find it: `SELECT id, created_at FROM traces WHERE request::text LIKE '%43210%' OR response::text LIKE '%43210%'`. Texts also stand in
   `cache_entries`, `shadow_results`, `eval_results`, `agent_chats` and `agent_tickets`.
2. Add the exact spelling to `tests/test_pii.py`, see the test fail, extend `tomato/guardrails/pii.py`.
3. Delete what you found.

## Records don't arrive

If more than 500 are waiting, the overview says so. Apps don't notice any of this.

- **Many containers:** `docker compose ps`, then `docker compose logs trace-worker`. After a restart it continues where it stopped.
- **One container:** look into the log for "filing paused, trying again" (Postgres or Redis has trouble) or "the filing clerk stumbled".
- "The disk is nearly full" in the log: see below. Until there is room again, new records are thrown away on purpose.

## The disk is full

Records are what grows. They are deleted after `TRACE_DAYS` (60), and beyond `TRACES_MAX`. Set a smaller number and start again: the
clerk deletes the old ones within five minutes. Postgres keeps the empty room for new records. To give it back to the disk:
`VACUUM FULL traces` (the dashboard waits meanwhile, and it needs a little free room to work).

## Nothing works

1. `curl $SITE/v1/models` asks the gateway. (`/healthz` asks the control room, if every part has a container of its own.)
   - No answer at all: the host or the front door is away. Look at the host's log. After five failures in a row, the one container gives up
     and says why.
   - 502: the gateway's container is away: `docker compose logs gateway`.
2. It answers, but requests get a 503:
   - `database_unavailable`: Postgres is away. Teams that the gateway has seen are still served, but not with prompts from the registry. Don't
     restart the gateway now, it can't start without Postgres.
   - `all_providers_failed`: the list `attempts` in the error says what each company answered.
3. It began with a new version? **Go back:** on Railway, Deployments, the last good one, "Redeploy". On a server,
   `git checkout <last good commit> && docker compose up -d --build` (and `git checkout main` before the next update). New versions only add
   tables and columns, so the old program works with the new database.

## Backup

What can't be made again: teams, keys, prompts and datasets. They are small. The records stay out, because they are big.

```bash
docker compose exec -T postgres pg_dump -U tomato -Fc --exclude-table-data='traces' tomato > tomato.dump
```

Bringing it back **deletes all tables first**, also the records:

```bash
docker compose stop gateway control trace-worker eval-runner shadow-clerk agent
docker compose exec -T postgres pg_restore -U tomato -d tomato --clean --if-exists < tomato.dump
docker compose up -d
```

What each team has spent this month is counted in Redis, not in this file. In the one container, the console runs
`pg_dump -Fc --exclude-table-data=traces "postgresql://tomato@/tomato?host=/run/postgresql" > /data/tomato.dump`.

## In the calendar

| When | What |
|---|---|
| about 23 January 2027 | Railway's trial ends. Choose the free plan by hand, and deploy once more. Otherwise the live link goes dark |
| when a company changes its prices | `tomato/catalog.py` |
| after every trouble | write down what happened, and add the test that would have caught it |
