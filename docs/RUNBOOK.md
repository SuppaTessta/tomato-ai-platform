# When something is wrong

For whoever looks after the platform. `$SITE` is its address, `$ADMIN` the admin key.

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

**By itself:** the gateway tries again once, then asks the next company in the same request. After five failures in a row, or if half of
at least five calls fail, it stops asking this company and tests it with a single call every 20 seconds. When that works,
everything is as before.

**You:**
1. Look at the company's status page. `GET $SITE/v1/providers/health` shows what we see.
2. If it takes longer, watch the second company's allowance. With a free Gemini key it is only about 15 requests per minute and model. Then
   add a third company: `OPENROUTER_API_KEY` in the settings is enough, after the restart it joins by itself.
3. Is it our own key? The record says 401 or 403 then. Enter a new one and run the check:
   `python -m tomato.tools.check` inside the container.

**Practise it:** send `X-Tomato-Chaos: fail-provider=anthropic`, or press "Shut a provider down" in the playground.

## A team reaches its limit

The code in the error says which one.

- `rate_limit_exceeded`: too many requests in one minute. A program in an endless loop? Look at the team's requests. If it is honest
  growth: control room, Teams, the team, the key, a new speed limit. It counts from the next request on.
- `budget_exceeded`: the month's rupees or tokens are used up. The overview had warned: "Who is close to a limit?". Raise the budget
  on the same page, or let the team wait for the 1st of the month (Indian time).
- "The platform's budget for all teams is used up": that is the fence around everybody, `PLATFORM_BUDGET_INR` in the settings.

## Money

1. Overview, "What will this month cost?", then the spending by team and by model.
2. One team is the reason: open its requests, sort out why. A smaller budget works at once.
3. Strangers are the reason: they can't spend more than `STRANGERS_DAY_INR` a day, all of them together. To shut the doors for a while,
   set `GUEST_LOGIN=false` and `EVAL_HOOKS_ENABLED=false`.
4. We ourselves are the reason: `EXAMPLES_PER_HOUR=0` stops the example teams. Comparisons, shadow tests and the agent have budgets
   of their own (teams "Evals", "Shadow tests", "Refund agent").

## A key has leaked

- **A team's key:** Teams, the team, new key, give it to the team, then revoke the old one. A revoked key stops working with the next
  request. The team's records show what it was used for.
- **The admin key:** put a new `ADMIN_TOKEN` into the settings and restart. Then look for teams, keys and prompts you don't know.
- **The key of an AI company:** revoke it on their website first, then enter the new one in the settings. It was never in this repository or
  in a log: `git log -p | grep -E "sk-ant|AIza"` finds nothing.

## A bad prompt is live

Prompts, the prompt, the last good version, "Make version 1 live". That moves one pointer, and the next request uses it. The history on the same page says who
made which version live, and when. If only some conversations are strange, an A/B test may be running: end it there. Afterwards, add
the strange question to the examples, so that the next comparison catches it.

## A wrong answer comes from the cache

The request's record says "saved answer" and which question it was saved for. Teams, the team, "Forget all saved answers". If it happens
more than once, raise the similarity it needs (0.90 is normal), or switch the cache off for this team. One request alone can ask for a fresh
answer: `X-Tomato-Cache: off`.

## A personal detail was not hidden

1. Search the requests for it, and note the exact spelling.
2. Add the spelling to `tests/test_pii.py`, see the test fail, extend `tomato/guardrails/pii.py`.
3. Delete the records that contain it: `DELETE FROM traces WHERE id = '…'`. If the team uses the cache, forget its saved answers.

## Records don't arrive

If more than 500 are waiting, the overview says so. Apps don't notice any of this.

- **Many containers:** `docker compose ps`, then `docker compose logs trace-worker`. After a restart it continues where it stopped.
- **One container:** the log says "one of the programs ended" if something crashed. A restart helps.
- "The disk is nearly full" in the log: see below. Until there is room again, new records are thrown away on purpose.

## The disk is full

Records are what grows. They are deleted after `TRACE_DAYS` (60), and beyond `TRACES_MAX`. Set a smaller number and restart: the clerk
tidies up within five minutes.

## Nothing works

1. `curl $SITE/healthz`. No answer: the program or the host is away. Look at the host's log. After five failures in a row the one container
   gives up and says why.
2. It answers, but requests get a 503:
   - `database_unavailable`: Postgres is away. Teams we have seen a minute ago are still served.
   - `all_providers_failed`: the list `attempts` in the error says what each company answered.
3. It began with a new version? **Go back:** on Railway, Deployments, the last good one, "Redeploy". On a server of your own,
   `git checkout <last good commit> && docker compose up -d --build`. New versions only add tables and columns, so the old program works with the
   new database.

## Backup

What can't be made again: teams, keys, prompts and datasets. They are small.

```bash
# many containers
docker compose exec -T postgres pg_dump -U tomato -Fc --exclude-table-data='traces' tomato > tomato.dump
docker compose exec -T postgres pg_restore -U tomato -d tomato --clean --if-exists < tomato.dump
```

On Railway, the disk has backups of its own in the paid plans. In the one container, the same command runs in the console as
`pg_dump "$DATABASE_URL"`; the address is in [`deploy/onebox.sh`](../deploy/onebox.sh).

## In the calendar

| When | What |
|---|---|
| about 23 January 2027 | Railway's trial ends. Choose the free plan by hand, and deploy once more. Otherwise the live link goes dark |
| when a company changes its prices | `tomato/catalog.py` |
| after every trouble | write down what happened, and add the test that would have caught it |
