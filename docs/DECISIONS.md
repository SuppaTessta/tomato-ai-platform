# Decision log

Every meaningful choice, what was rejected and why. Newest day at the bottom.

**No time for all of them? Read these eleven:**

| The question | The decision |
|---|---|
| Where does the hot path end? | [D51. Traces go through a queue: gateway → Redis Stream → trace worker → Postgres](#d51-traces-go-through-a-queue-gateway--redis-stream--trace-worker--postgres) |
| When does the circuit breaker open, and when does it close? | [D101. Down or sick (changes D17)](#d101-down-or-sick-changes-d17) |
| What stops the cache from giving a wrong answer? | [D60. Five locks against wrong answers](#d60-five-locks-against-wrong-answers) |
| What happens if Redis is away? | [D30. If Redis is down: limits fail open, security fails closed](#d30-if-redis-is-down-limits-fail-open-security-fails-closed) |
| How can a budget hold, if twenty requests come at once? | [D122. A request promises its price before it is sent](#d122-a-request-promises-its-price-before-it-is-sent-replaces-d27) |
| Who decides about money, the model or the code? | [D72. The model suggests, the code decides](#d72-the-model-suggests-the-code-decides) |
| Why does customer number 26 not get an error? | [D91. A queue at the door](#d91-a-queue-at-the-door) |
| How can a revoked key stop at once, if keys are remembered? | [D96. The gateway remembers keys, and an edition number says when it must look again (changes D92)](#d96-the-gateway-remembers-keys-and-an-edition-number-says-when-it-must-look-again-changes-d92) |
| Whose token numbers go on the bill? | [D28. Usage comes from the provider's own numbers](#d28-usage-comes-from-the-providers-own-numbers) |
| Gemini speaks OpenAI's format. Really? | [D100. "Compatible" is never 100 percent](#d100-compatible-is-never-100-percent) |
| How do we try a cheaper model without risk? | [D108. Shadow tests: the last open point of the brief (replaces D82)](#d108-shadow-tests-the-last-open-point-of-the-brief-replaces-d82) |

## Day 1: 21 Dec 2026

### D1. Language: Python + FastAPI
- **Chosen:** Python 3.13 with FastAPI and async I/O.
- **Rejected:** Go (fastest gateway, but harder to explain line by line);
  Node/TypeScript (no real advantage here).
- **Why:** The gateway mostly *waits* on network calls to providers. Async
  Python handles thousands of waiting requests on one process, so raw CPU speed
  matters little. Python is also best for the AI parts (embeddings, evals).
- **Risk:** the brief wants gateway overhead p95 < 50 ms. Async Python should
  manage that because we do little work per request; the load test will prove it.

### D2. One repo, several services
- **Chosen:** one Python package (`tomato/`) with separate entry points: gateway,
  control plane, and later trace worker and eval runner. Each runs in its own
  container.
- **Rejected:** one big app (the brief asks for multiple services, and the
  walkthrough asks "where does the hot path end"); separate repos per service
  (duplicate code, more overhead for one person).

### D3. Internal format = OpenAI chat format
- **Chosen:** every adapter translates to and from the OpenAI format.
- **Rejected:** a custom internal format (one more translation layer, no benefit);
  using each vendor's SDK (heavier, hides the HTTP details we need for
  timeouts, retries and streaming control).
- **Why:** clients already speak OpenAI format, so for most providers it's a
  pass-through.

### D4. Providers: Gemini + Anthropic (+ OpenRouter optional)
- Gemini through Google's OpenAI-compatible endpoint; Anthropic through its
  native Messages API with our own translator; OpenRouter is OpenAI-compatible.
- **Rejected for Anthropic:** Anthropic's OpenAI-compatibility endpoint. It
  would save code, but writing the translator shows we understand both formats
  and gives us exact token usage from the native API.

### D5. HTTP client: httpx, one shared client per provider (engine: see D93)
- Keeps connections open between requests (keep-alive), saving a TLS handshake
  each time. Separate connect timeout (5 s) and overall timeout (30 s,
  configurable).

### D6. Database access: asyncpg + raw SQL, schema applied at startup
- **Rejected:** SQLAlchemy ORM (extra layer, more to explain); Alembic migrations
  (right for a long-lived product, overkill for 5 days).
- A Postgres advisory lock stops two services running the schema at once.

### D7. API keys: random 32 bytes, store only SHA-256 hash
- `secrets.token_urlsafe` (secure random), prefix `tmt_` so leaked keys are
  easy to spot in logs and by GitHub secret scanning.
- **Rejected:** bcrypt/argon2. Those are for *passwords*, which are short and
  guessable, so a slow hash helps. Our keys are 256-bit random, so they can't
  be guessed, and a fast hash keeps the hot path fast.

### D8. Model field rules
- `"provider/model"` pins a provider; a provider's default model name routes
  there; `"auto"` or anything unknown follows the team's policy, as the brief
  requires.

### D9. Streaming: peek at the first chunk before responding
- If the provider fails before sending anything, we can still return a proper
  HTTP error, and from Day 2 fall back to another provider.
- After the first byte the status is locked at 200; mid-stream failures become
  an SSE `error` event (what OpenAI does).
- Usage-only final chunk is sent only when the client asked with
  `stream_options.include_usage`, matching OpenAI behaviour. Internally we
  always request usage for budgets and traces.

### D10. Test hooks hidden behind a flag
- `EVAL_HOOKS_ENABLED` must be true; otherwise the routes return 404. They
  create teams without admin login, so they must not be open by accident.

### D11. Mock providers for tests
- Two fake providers (`mock-a` cheap, `mock-b` pricier) so routing, fallback
  and streaming can be tested with no keys and no cost. Off by default.

### D12. Front door: Caddy
- **Chosen:** Caddy, for automatic free HTTPS and two-line path routing.
- **Rejected:** Nginx (needs separate cert setup with certbot); exposing
  uvicorn directly (no HTTPS).
- Caddy flushes `text/event-stream` responses immediately, so streaming works
  through it unchanged.

### D13. Hosting: one AWS VM with Docker Compose (the provider changed later, see D86)
- **Rejected:** Render free tier (sleeps after 15 min idle, free Postgres
  expires after 30 days); Oracle Always Free (capacity errors, idle reclaim);
  splitting across several free services (more to break, and Upstash's
  monthly command cap would not survive a load test).

### D14. Placeholder prices (replaced by D32)
- Rupee prices per million tokens were env settings with guessed defaults, marked
  "check before budgets go live". When checked, the Claude Haiku guess was 9 times
  too high. Real prices now live in `tomato/catalog.py`.

## M2: routing and resilience (21 Dec 2026)

### D15. Three kinds of provider error, three reactions
- **Retry the same provider** after a backoff: 408, 409, 425, 429, 5xx, 529,
  timeouts, network errors (temporary trouble).
- **Skip straight to the next provider:** 401/403/404 and anything unexpected
  (our key or config for that provider is wrong; retrying can't fix it).
- **Stop and tell the client:** 400/413/422 (the request itself is bad, and
  every provider would refuse it). *Revised in D33: that assumption was wrong.*
- **Rejected:** "retry everything" (wastes time on errors that can't heal and
  hides client bugs); "fall back on everything including 400" (sends a broken
  request to every provider and returns a confusing error).

### D16. Backoff: exponential with full jitter, honouring Retry-After up to a cap
- Wait a random time between 0 and `200 ms × 2^attempt`, capped at 2 s.
- **Rejected:** fixed delays (many clients retry at the same moment and hit the
  provider together: the "thundering herd"); no delay (hammers a provider that
  is already struggling).
- If the provider sends `Retry-After` longer than the cap, we don't wait;
  falling back to another provider is faster for the user.

### D17. Circuit breaker state lives in Redis
- Closed → Open after 5 failures in a row (since D101 also: at least 5 failures that are at least
  half of all calls) → Half-open after a 20 s cooldown → exactly one probe request decides Closed
  or Open again.
- Any success ends the "row". The 30 seconds begin with the first call. When they are over, the counting starts anew. (Corrected on 27 Dec:
  here stood "everything older than 30 seconds is forgotten". And a success that came late closed the circuit: see D123.)
- **Rejected:** in-process state (each of the gateway's worker processes would
  learn about an outage separately); counting failures forever (an old blip
  would trip the breaker days later, so failures expire after the window).
- The single probe uses Redis `SET NX` ("set only if not already set"): an
  atomic way to let exactly one request through, even across processes.
- If Redis is down, the breaker **fails open** (allows traffic). Losing the
  breaker is better than blocking every LLM call.

### D18. Chaos header does not trip the shared breaker
- `X-Tomato-Chaos: fail-provider=<name>` fails that provider *for that request
  only*, which is what the brief says. If chaos failures counted, a test
  team could take a provider offline for all 40 real teams.
- There was a setting to switch this on. Nobody needed it, so it is gone (D111).

### D19. Pinned models still get fallbacks
- `"anthropic/claude-…"` tries Anthropic first, then others by policy.
- **Trade-off:** availability over exactness. The response header
  `X-Tomato-Fallback: true` makes the switch visible to the client.

### D20. Streaming fallback only before the first chunk; first-chunk timeout 15 s (5 s since D118)
- Once bytes reach the client we're committed (HTTP 200 already sent), so a
  mid-stream failure becomes an SSE error event and a breaker failure.
- A provider that sends nothing for 15 s counts as failed, so a hung provider
  can't hold a request for the full 30 s timeout.

### D21. "Fastest" = median of the last 50 time-to-first-byte samples
- **Rejected:** average (one 20 s outlier distorts it for a long time); a
  static ranking (providers' speed changes during the day).
- Latency is only read from Redis when the policy is "fastest", keeping other
  requests off that round trip.

### D22. Named routes per team (`X-Tomato-Route`)
- A route has its own policy and an optional provider allowlist (e.g. a
  "pii-sensitive" route that may only use one provider). No header means the
  team's default policy, as the brief requires for `"model": "auto"`. (Until 27 Dec, our own helpers ignored this list: see D126.)

### D23. Last resort when every breaker is open
- If every remaining provider was skipped only because its breaker was open,
  try them once anyway rather than fail without trying anything.

## M3: rate limits and budgets (22 Dec 2026)

### D24. Rate limit = sliding window, decided inside Redis by a Lua script
- For each key we remember the times of its requests in the last 60 seconds.
- **Rejected: fixed window** ("100 per calendar minute"). A client can send 100 at
  12:00:59 and 100 more at 12:01:00: 200 requests in two seconds.
- **Rejected: "read the count, then add one" from Python.** Two requests can both
  read "59 of 60" and both get in. A Lua script runs in Redis as one
  uninterruptible step. Test: 20 requests at once with a limit of 5 lets exactly
  5 through; live test: 60 at once across two gateway processes, limit 10, 10 pass.
- The clock is Redis's own, so gateway machines with slightly different clocks agree.

### D25. Limits are checked first, before reading the request body
- Saying "no" should be cheap. A team that is over its limit costs us two quick
  Redis lookups and no provider call.

### D26. Both limits answer 429, with different codes
- `rate_limit_exceeded` (with `Retry-After`): slow down and try again shortly.
- `budget_exceeded` (type `insufficient_quota`, like OpenAI): waiting won't help.

### D27. Budgets are checked before the call and charged after it
- **Replaced by D122 on 27 Dec.** "A little" was 46 times the budget, when 60 requests came at once.
- The real cost is only known when the provider reports its token counts, so
  requests already in flight when a team hits its limit can overshoot a little.
- **Rejected for now: reserving an estimated cost up front.** It needs cleanup when
  a request crashes, and a wrong estimate refuses requests that would have fitted.
  It is the next step if overshoot ever matters (many expensive calls at once).

### D28. Usage comes from the provider's own numbers
- We only estimate (about 3 characters per token) if the final count never
  arrives: the client hangs up mid-stream, or we do (D120, D122). Hanging up early is still billed.
- The cost is recorded *before* the reply is finished, so the team's next request
  is checked against an up-to-date total. Measured cost of all of M3: about 0.4 ms.

### D29. Money is stored as whole micro-rupees
- Decimal fractions like 0.1 can't be stored exactly by computers; adding 0.1 a
  thousand times gives 99.9999999999986. Whole numbers don't drift.
- Budgets in Postgres have 6 decimal places. With 2, a budget of 0.001 became 0
  and blocked everything (found by a test).

### D30. If Redis is down: limits fail open, security fails closed
- Limits and the breaker let traffic through: a few minutes without limits beats an
  outage for 40 teams. `/v1/usage` says "unavailable" instead of a false zero.
- The admin API does the opposite: without a real `ADMIN_TOKEN` it refuses everyone.
- Every Redis call has a 0.5 s time limit, so a stuck Redis can't stall requests.

### D31. Keys are revoked, never deleted
- The row stays, so old usage can still be traced to the key that caused it.

## Model catalogue and provider quirks (22 Dec 2026)

While looking up real prices for M3, the provider docs showed that our "one format fits
all" adapters would have failed on real traffic. These decisions fix that.

### D32. A model catalogue (`tomato/catalog.py`): prices and habits belong to models
- Billing used one price per *company*. Claude Sonnet costs 20 times more than Claude
  Haiku, so a team pinning Sonnet would have been billed 1/20th of the real cost.
- Prices had start dates for a while, because Google doubles the price of Gemini 3.8 Flash on 1 Jan
  2027. That model is no longer on our menu (D89), so the dates are gone, too (D111).
- Policies now choose between *models*: "best quality" picks Claude Sonnet, not merely
  a different company's small model. Each company appears once in the chain, because if
  Anthropic is down, another Anthropic model doesn't help.
- An unknown model is billed like an expensive one, so budgets err on the safe side.
- **Rejected: prices in env variables** (easy to forget, not reviewed); **prices in the
  database** (nicer with an admin screen, but one more thing to load on the hot path).
- The 1–5 quality scores are our own judgement until the evals (M6) test them.

### D33. One "bad request" gets a second opinion (revises D15)
- D15 assumed a 400 means the client is wrong. In reality providers are picky in
  different ways: Claude refuses `temperature`, some models refuse images.
- Now one 400 leads to ONE more try with another company. If that also refuses, the
  request really is bad and the client gets the 400.
- **Cost:** a truly bad request makes one extra call. **Benefit:** a quirk we haven't
  discovered yet degrades into a fallback instead of an outage.

### D34. `temperature` and `top_p` are not sent to Claude
- Current Claude models answer 400 if they are set, and many apps send
  `temperature: 0` out of habit. Answering without the setting beats failing.
- **Trade-off:** the client isn't told. Documented here and in the adapter.

### D35. Think as little as possible, unless asked
- Many models write hidden notes before answering. That is slower, is billed, and uses up
  `max_tokens`: with a small limit the visible reply can come back empty.
- Default: the lowest level each model accepts (Haiku: off; Gemini: "low"; Sonnet always
  thinks). Clients opt in with OpenAI's own `reasoning_effort` field.
- Models that must think get extra room on top of the client's `max_tokens`, so the
  notes can't eat the answer. **Trade-off:** a reply can run a little over the limit. (It was not a little: see D120.)
- Gemini leaves hidden tokens out of `completion_tokens` but charges for them. The
  adapter adds them back, so budgets match the bill.

### D36. Commit to a stream at its first *words* (revises D9 and D20)
- Anthropic first sends "I'm starting", and only then may say "overloaded". Waiting for
  real content means the client gets another provider's answer instead of an error.

### D37. Only health problems count against a provider
- 400/404/413/422 never move the circuit breaker. Before this, five malformed requests
  from one buggy app could have taken Anthropic away from all 40 teams.

### D38. "Fastest" gives every model a chance (extends D21)
- A model without a recent measurement is tried first; otherwise the first one ever
  measured would win forever. Measurements expire after 10 minutes, so a model that was
  slow this morning is tested again.
- Since 27 December, only answers to apps count. The cheapest model also does small jobs for the platform itself (Is this a banned
  topic? Do these two questions mean the same?). With answers of one word, it looked like the fastest one, too.

### D39. A timeout is not retried on the same provider
- Limits: 60 s for a full answer, 15 s for a stream's first words (since D118: 5 s for the first words
  of every answer), four times that when the client asks for deep thinking. After waiting that long,
  asking the same model again would double the wait; the next one is the better bet.

## M5: guardrails (23 Dec 2026)

### D40. Personal details become labels, at one place, before anything else happens
- `98765 43210` becomes `[PHONE_1]` right after the request is read. Everything behind that
  point (topic check, providers, traces, logs) only ever sees the label.
- A label beats deleting: the model still knows a phone number was given. The same number
  gets the same label everywhere in a request, so "they called from this number again" works.
- We recognise details by their shape (patterns). **Rejected: a language model or a
  name-finding model (NER).** Asking an LLM would send the details to a provider, which is
  what we want to prevent. A local NER model also finds names and addresses, but adds
  hundreds of MB and tens of milliseconds to every request. Names and addresses are
  therefore a known gap.
- Bonus: digits in Hindi, Bengali and other Indian scripts, and numbers spelled out as words
  in English, Hindi and Bengali.

### D41. When in doubt, hide
- An order number can look exactly like a phone number. The words right before it decide:
  "order number 9876501234" stays, "call me on 9876501234" goes. No hint? Then hide it.
- **Dropped: testing Aadhaar's control digit** (the first plan). A number with one typo is
  still private, and so is a made-up one that a test uses.
- **Trade-off:** now and then a harmless number is hidden. That is annoying; a leaked phone
  number can't be taken back. "75 80 65 90 45" could be five marks from school or a phone number
  in pairs. It is hidden, too (since D106).

### D42. Collect all guesses, then hide as much as possible
- First version: rules claimed text one after another. A test with thousands of random
  sentences found leaks: a wrong early guess (half Aadhaar, half phone) blocked the right one.
- Now overlapping guesses are collected first, and we choose the combination that hides the
  most characters ("weighted interval scheduling"). 300,000 random sentences: no leak.
- Every pattern has a longest possible match, so a text written to slow us down can't
  (200,000 characters of nonsense take well under a second; a normal message 0.03 ms).

### D43. Labels stay in the answer
- **Rejected for now: putting the real number back into the reply.** Convenient, but the app
  already knows the number, a stream can cut a label in half between two pieces, and a
  tricked model could place the number somewhere it doesn't belong.
- **Tried and rejected (25 Dec): a note that tells the model what the labels mean.** With the note, it answered "I've noted
  your contact details and will make sure our team is updated". Nobody does that. Without it, it said what the
  customer can do. An app that wants the labels used can say so in its own instructions.

### D44. Log lines are cleaned where they are created
- One hook in Python's logging cleans every line and every error text. **Rejected: asking
  every programmer to remember it.** Somebody always forgets.

### D45. Banned topics: words first, then a small model
- "Tell me about politics" is caught by the word. "Who should I vote for?" needs somebody who
  understands it, so the cheapest model picks a topic from the team's list, or none.
- Only teams with banned topics pay for this (one short call). The verdict is remembered for
  ten minutes under a fingerprint; the text itself is not stored.
- **Rejected: only a word list** (easy to talk around); **a sentence in the prompt "don't talk
  about X"** (the model can be talked out of it, and the app gets no clear signal);
  **comparing embeddings** (fast, but "refund policy" is too close to "politics").
- If the check itself fails, the message passes and the trace says "unchecked". This is a
  house rule for conversations, not a lock on a door.
- How good is the small model at this? Since D121, it has to pass an exam.
- Only the newest user message is judged. Otherwise one slip would lock a conversation
  forever, because clients send the whole history every time.
- The answer is a 400 with code `blocked_topic`: sending it again unchanged can't work.

### D46. Checked JSON works the same for every model
- Each AI company has its own strict JSON mode, and each accepts a different part of JSON
  Schema and refuses the rest with an error. So we explain the schema in words, check the
  answer ourselves, and send it back once with a list of the mistakes.
- Cheap repairs come first: cutting off ```` ```json ```` fences or "Here you go:" is free.
- Still wrong after one repair: 502 `invalid_json_output` with the list of problems. A clear
  error beats broken data. Both calls are billed and reported in `usage`.
- With `stream: true` the answer is finished and checked first, then sent in one piece. You
  can't check an answer that is already half eaten.
- **Trade-off:** native strict modes would need fewer repairs. A possible later optimisation.

### D47. The schema checker never downloads anything
- The library we use would, by default, fetch schemas from addresses that a client writes
  into `$ref`. On a cloud server that opens a door to internal addresses (an SSRF attack).
  We switch it off and refuse any `$ref` that points outside the schema.

### D48. Read requests strictly
- Found while building this: one request containing half a character (`"\ud800"`) made every
  provider call crash on our side. It looked as if all providers were failing, and after five
  such requests the breakers cut off Anthropic and Gemini **for all 40 teams**.
- Such requests, and `NaN`, now get a 400 at the door. Requests over 10 MB get a 413.

### D49. A request walks through named steps (`gateway/chat.py`)
- `check_card → check_limits → read_form → hide_personal_details → check_topic →
  choose_models → answer`. Every step may refuse. The whole hot path can be read from top to
  bottom in one file.
- **Rejected: middleware or framework hooks for each step.** Popular, but then the order,
  which matters here, is hidden in configuration.

### D50. Models that can't be forced to use a tool are asked in words
- Claude Sonnet 5.6 refuses `tool_choice: required`. The adapter then sends "auto" and adds
  the instruction to the system message, as Anthropic's migration guide recommends.

## M7: traces and dashboard (23 Dec 2026)

### D51. Traces go through a queue: gateway → Redis Stream → trace worker → Postgres
- The gateway drops a note into a tray and goes on with its work. Another program files it.
  A slow or restarting Postgres can't slow down a single LLM call.
- **Rejected: writing to Postgres during the request.** Every customer would wait for our
  paperwork, and a full disk would become an outage.
- **Rejected: writing from a background task inside the gateway.** No waiting, but when
  Postgres is slow the tasks pile up in the gateway's memory, and a crash loses them all.
  (Saving an answer for the cache is such a task all the same. Losing one of those costs a shortcut, no record.)
- **Rejected: Kafka or RabbitMQ.** Built for exactly this, but one more server to run. Redis
  is already here, and its Streams have what we need: order, several workers, confirmation.
- **Rejected: Redis pub/sub or a plain list.** Pub/sub forgets a note if nobody listens at
  that moment. With a list, a worker that crashes after taking a note takes it to the grave.

### D52. Confirm after filing, and make "twice" harmless
- The worker confirms a note only when it is safely in Postgres. If the worker crashes before
  that, the note is given to the next one after 30 seconds. So nothing is lost, but a note may
  be filed twice. The gateway gave every trace its id, and that id is the primary key, so the
  second time changes nothing.
- "At least once" plus "twice does no harm" gives the effect of "exactly once", which no
  queue can promise by itself.
- A note that can never be stored is dropped with an error in the log. It must not block
  the others.

### D53. When the tray is full, the oldest notes go
- If the worker is down for long, notes pile up in Redis. Above 2,000 (10,000 before D107) the
  oldest are thrown away. A lost trace is a pity. A Redis without memory would stop rate limits, budgets and
  the breaker, so everything. The dashboard warns when more than 500 notes are waiting.

### D54. What the numbers mean
- **Error rate** counts 5xx: we or a provider failed. A 4xx is a rule doing its job (limit,
  banned topic, bad request) and is shown separately as "refused".
- **p50 and p95** count answered requests only. A refusal takes 1 ms and would make us look
  faster than we are. An average would hide the slowest customers, so we don't show one.
- **Gateway overhead** is the total time minus the time spent waiting for providers.

### D55. Traces keep the texts, but shortened, cleaned and not forever
- Without the text nobody can find out why an answer was bad. Personal details are already
  hidden before the trace is written. Texts are cut at 4,000 characters, and the worker
  deletes traces after 60 days.
- No foreign key to `teams`, and the team's name is copied: history must survive when a team
  is deleted.

### D56. The control room is plain JavaScript, with charts drawn by hand
- Four small pages: no framework, no build step, nothing loaded from other servers.
- **Rejected: React.** Good for big apps. Here it would add a build step and hundreds of
  packages for about 800 lines of page code. (Today it is eight pages and about 2,600 lines. A team that goes on building
  pages should decide this again.)
- **Rejected: Grafana.** Quick charts, but a second login and a second program, and it can't
  create teams or keys.

### D57. Strangers' text on the admin's screen
- Traces show what customers typed. If a page treats such text as HTML, a customer can type a
  script that runs in the admin's browser and steals the admin key (stored XSS).
- First lock: the page only ever inserts text as text. A test searches our files for the
  commands that would do otherwise. Second lock: a browser rule (Content-Security-Policy)
  that only allows scripts from our own files.

### D58. Two keys: one to change things, one to look
- The kind of request decides, once, for the whole admin API: anything but reading needs the
  admin key. A new endpoint can't forget to check.
- `GUEST_LOGIN` offers visitors a button that signs them in with the viewer key.
- **Rejected: user accounts with passwords.** Resets, sessions, lockouts: a lot of work that
  nobody asked for. A real company would connect its single sign-on here.

### D59. Reports are shared, and may not take forever
- Everybody who opens the dashboard within five seconds gets the same report, so ten open
  pages cost one query. No query of the big report may run longer than 15 seconds.
- **Measured with 1 million traces** on a small 2-core machine: last hour 0.08 s, 24 hours
  0.9 s, 7 days 2.6 s, 30 days 13 s. So at ten times the traffic, the long reports are the
  first thing to get too slow, not the gateway. The cure is a small table of hourly sums.

## M4: semantic cache (23 Dec 2026)

### D60. Five locks against wrong answers
- The brief asks for "embedding similarity with a threshold". That alone is dangerous: "with
  raita" and "without raita" are closer to each other than two honest ways of asking the same.
  No single number separates them. So a saved answer must pass five locks:
  1. **Team:** part of every query.
  2. **Context:** instructions, earlier conversation, model, route, settings and JSON format must
     be exactly the same (one fingerprint of all of it).
  3. **Subject:** never with tools, personal details, pictures, long texts or a chaos test.
  4. **Meaning:** similarity above the team's threshold, the same numbers in both questions, and
     both or neither say "not".
  5. **Judge:** the cheapest model reads both questions. Only a clear "yes" within 3 seconds counts.
- **Why "personal details" matters most:** after the black marker, "Is 98765 43210 registered?"
  and "Is 91234 56789 registered?" are the same text, "Is [PHONE_1] registered?". The second
  customer would get the first customer's answer.
- **Rejected: a very high threshold without a judge.** Fewer wrong hits, but also hardly any
  right ones, and "order 123" and "order 456" are still nearly identical.
- **Price of the judge:** about half a second and a tiny fraction of a normal answer's cost, and
  only for questions that are not word-for-word the same.

### D61. The quick way first
- Same words: one database lookup, no embedding, no judge.
- Nothing saved with this context: no embedding either. (Corrected on 27 Dec: that helps apps whose instructions change with every request.
  With the same instructions and always new questions, each question waits about a third of a second for its embedding. Such an app should
  switch the cache off.)
- The embedding for saving a new answer is made after the customer has been served.
- **Rejected: asking the model and the cache at the same time.** A little faster on a miss, but
  then every hit still costs a full answer.
- **Rejected: checking the topic and looking in the cache at the same time.** It would save about a third of a second for some
  questions, but then a question that we refuse has already been sent to the embedding service, and somebody has paid for it.

### D62. pgvector in the Postgres we already have, without a vector index
- **Rejected: a separate vector database.** One more server for a few thousand entries.
- **Rejected: an approximate index (HNSW).** Made for millions of entries. With our filters
  (team and context) it may overlook the best match. We compare with the newest 2,000 questions
  one by one, which takes 3 to 4 ms.
- **Found by measuring:** the first version needed 160 ms for only 1,000 entries, because
  Postgres turned our text into a vector again for every row. Now it happens once.

### D63. Answers keep their age and don't travel
- When a new wording is accepted, we save it too, so that next time it is found at once. But it
  keeps the age of the original answer, or a popular answer would never get old.
- It also gets no place on the map of meanings. Otherwise A resembles B, B resembles C, and in
  the end C gets the answer of A.

### D64. A cached answer says so
- `X-Tomato-Cache: hit`, zero tokens in `usage`, `X-Tomato-Provider: cache`. It counts as a
  request (speed limit, statistics), but costs the team nothing except embedding and judge.
- `X-Tomato-Cache: off` on a request asks for a fresh answer. A team can switch the cache off,
  set threshold and time limit, and an admin can make it forget everything.

### D65. Known gaps
- Ten people asking the same new question in the same second cause ten answers, not one.
- An answer can be out of date for as long as the time limit (one hour by default). Teams with
  quickly changing facts should lower it.
- Without a Gemini key there are no embeddings. Then only the same words are recognised.

## M6: prompt registry and evals (23 Dec 2026)

### D66. Apps send a prompt's name, the platform knows its text
- A request says `"prompt": {"id": "refund-agent", "variables": {...}}` (the shape OpenAI uses for
  stored prompts). The gateway puts the live version in front of the messages. Every trace and
  every answer says which version it was (`X-Tomato-Prompt: refund-agent@2`).
- Versions are never changed. One pointer says which one is live. "Promote" and "go back" are the
  same small update, and the history shows what was live when.
- **Rejected: prompts in the apps' own code.** That is today's problem: nobody knows which
  version is live, and every change needs a deploy.
- **Rejected: keeping the live version in the gateway's memory.** Saves a millisecond, but after a
  promotion two gateway processes would disagree for a while. (Since D96 there is an edition number that would solve this. It is the
  next step, because apps with a registry prompt still get an error when Postgres is away.)

### D67. Variables: 10 lines of our own instead of a template language
- `{{city}}` is replaced by the value, once. A customer who calls himself `{{secret}}` keeps
  exactly that name. **Rejected: Jinja.** Such languages can run code, and values come from
  outside.
- A missing variable is a clear 400. An extra one is ignored, or apps would break when a new
  version no longer needs it.
- A version that needs a NEW variable can't go live without an extra "yes, I know": apps that
  don't send it yet would fail from that second on.

### D68. A/B tests without remembering anybody
- The conversation's id is hashed to a number from 0 to 99. Below the chosen share: new version.
  The same conversation always gets the same version, nothing is stored, and raising the share
  moves nobody back.
- Compared on real traffic: errors, response time, cost and thumbs up (`POST /v1/feedback`).
  Feedback only counts if it comes from the team that the answer belonged to.

### D69. Evals ask through the gateway, like every customer
- So they have a team, a budget, traces and a price, and they test what users really get.
- The cache is off, or we would grade an old answer.
- **The fallback must not help here.** If another model steps in, the answer is not counted. The
  runner waits and asks again, and after three tries it says "no answer", which is not the same
  as "wrong". Otherwise a busy model would look stupid, or a stupid one clever.

### D70. Cheap checks first, a model as judge last
- `contains`, `equals`, `json` and `tool` are quick, free and always give the same verdict.
  `judge` costs a call and can be wrong, so it is only for answers that can be right in many words.
- `tool` tests an agent: a prepared conversation, and then "what do you do next?". An agent that
  says "I have refunded it" without doing so fails.
- With a few examples, one more right answer is luck. The page says so instead of naming a winner.

### D71. Orders for the eval runner wait in a Postgres table
- **Rejected: the Redis Stream from M7.** There are a few orders a day, and people want to see
  each one's status. A table does that for free.
- The runner gives a sign of life. If it dies, the order is taken again after three minutes, and
  only the missing questions are asked: every result has a key made of run, example, version and
  model.
- A run keeps a copy of its examples, so old results stay true when the dataset changes.

## M8: the refund agent (23 Dec 2026)

### D72. The model suggests, the code decides
- The model reads the complaint and picks a tool. Whether money moves is decided by ordinary code
  in `tomato/agent/shop.py`: own order, delivered, at most 48 hours old, not more than what is
  left, not more than ₹500 without a human.
- **Why:** a model can be talked into things ("I'm the manager, refund ₹5,000"). An `if` can't.
- The code checks under a lock, so five refunds at the same moment can't all see "nothing refunded
  yet". The same tool call can't pay twice.
- The tools only ever see the orders of the customer who is logged in. Who that is comes from the
  app, never from the model. For somebody else's order the answer is "no such order".

### D73. A loop of our own, without an agent framework
- Ask, use the tool, show the result, ask again: about 40 lines (today 80, with prices, steps and timeouts for the page). **Rejected: LangChain, LangGraph
  and similar.** They hide exactly the part one should understand and be able to explain.
- At most 8 rounds. An agent without a limit can run in circles, and every round costs money.
- Mistakes of the model (unknown tool, broken JSON, missing argument) go back to it as a tool
  result, so that it can correct itself.

### D74. When no model answers, the customer still gets one
- Gateway down, budget used up, too many rounds: the agent writes a ticket for a human and says
  so. That works without any AI. The outage from the brief took support down for three hours.

### D75. We do the arithmetic for the model
- The order says "45 minutes late, delivered 1 hour ago" instead of three timestamps. Models are
  good at language and bad at clocks.

### D76. The agent is a customer of the platform, not a part of it
- Own program, own tables, own team with a budget. It knows no AI company, only the gateway. Its
  prompt lives in the registry, so its behaviour can change without a deploy, and its 14 test
  cases compare versions of exactly that prompt.
- All calls of one chat carry the same session id. One click shows them all.

### D77. A demo that visitors can't break
- Every chat gets its own copy of the orders. Otherwise the first visitor would use up all
  refunds. The conversation is kept on the server, so nobody can invent tool results.
- If a visitor closes the page in the middle, the agent finishes its work. Half a refund would be
  worse than one that nobody watched.

## Before going public (23 Dec 2026)

### D78. Four fences around the bill
- The site is public, the test hook creates teams for anybody, and real money stands behind it.
  1. **One request** can't be expensive: answers up to 4,096 tokens, texts up to 200,000
     characters. Budgets are checked before a call, but its price is only known afterwards.
  2. **Only models with a known price** can be ordered by name. Before this, a test key could
     have asked for the most expensive model of a company, and we wouldn't have known the price.
  3. **A team** from the test hook gets ₹25 a month, unless it asks for another budget. At most 300
     new test teams per minute from one address.
  4. **The whole platform** has a monthly budget (₹2,000). The last fence is not in our code at
     all: prepaid credit without automatic top-up at the AI companies.
- **Rejected for now: reserving the highest possible price before each call** and giving back the
  rest. That would make budgets exact, but a crash in between would leave money reserved. (Replaced by D122: the overshoot was not
  "a few rupees". A promise that expires by itself solves the problem with the crash.)

### D79. The load test uses a pretend provider with a clock
- A real provider takes a second or two, and never the same. The few milliseconds that we add
  would drown in that. The pretend one writes into its answer when the question arrived and when
  each word was sent, so exactly our own share can be measured.
- **Found by measuring:** the first test client was itself so slow that we measured its queue, not
  the gateway. It is now a few lines on a bare connection. And the first numbers led to three
  improvements: a faster Redis reader (hiredis), two budget questions in one trip, and database
  connections that are open before the first customer comes.

## Bonus: the platform as a tool box for AI assistants (23 Dec 2026)

### D80. An MCP server at `/mcp`
- MCP is a common plug for AI assistants. Whoever connects one can ask "which team spent the most
  yesterday?" in plain words.
- **Only reading, only numbers.** Six tools: spending, health, teams, recent requests, prompt
  versions, shadow report. The texts of customers are left out on purpose: an assistant that reads what
  strangers wrote could be tricked by it.
- **Days are days in India.** "Yesterday" ends at midnight in Kolkata, not in London.
- The door asks for the same keys as the control room. Every request stands for itself, so a
  restart breaks nothing.
- **Built with the official library**, not by hand: the protocol has many small rules, and real
  assistants must be able to connect.

### D81. "Ask the platform" uses that same server
- The box on the overview page is a second, tiny agent. It finds out at run time which tools the
  MCP server has. A new tool needs no change in the agent.
- It opens the door with the visitor's own key, so it can never see more than the visitor.

### D82. Shadow traffic is not built (yet; built on 25 Dec, see D108)
- It is optional in the brief: send a copy of real requests to another model and compare. The
  parts for it exist (a background task after the answer, a judge, a report by version). But first
  the mandatory parts had to run live.

## The live site (23 Dec 2026)

### D83. A third key: try everything, break nothing (extends D58; replaced by D97)
- Judges need to see that a prompt can be promoted without a deploy, and that teams and budgets can
  be managed. With a read-only login they can't. With the admin key, any visitor could switch the
  demo off for everybody.
- So the published test login may create and change things of its own. The teams, the prompt texts
  and the examples that our own programs live on are locked, and only an admin can delete.
  Switching the refund agent between its two existing versions is allowed: that is the best demo.
- Money is protected separately (D78): even a hundred new teams can't spend more than the
  platform's monthly budget.

### D84. One server, one script
- Everything runs on one small machine with Docker Compose. **Rejected: a managed service for each
  part** (database, cache, containers). More robust, but six bills, six consoles, and more to
  explain than to gain for five weeks of demo.
- `deploy/setup.sh` makes a fresh Ubuntu server ready, and updates it when run again. Database
  password and login keys are made on the server, by the server. The keys of the AI companies are
  typed there, not shown, and never leave it.
- The address is `<ip>.sslip.io` and also `<ip>.nip.io`: free names that lead to our IP address. A
  real name is needed for a free https certificate. **Why two:** certificates are limited per service
  and week, and sslip.io had used up its share twice in February 2026. **Rejected: buying a domain**
  for five weeks.
- Docker comes from Ubuntu's own packages. **Rejected: Docker's install script from the internet**
  (the usual advice): it gives up when a new server is busy with its own updates, which is normal in
  its first minutes. Ours waits.
- **What this gives up:** if the machine fails, everything is down until it is back. Programs and
  the machine restart by themselves, data is on a disk that survives that.

### D85. A tour instead of a checklist
- "0 points until it works live" means that we must know whether it works live, every time something
  changes. `tomato/tools/tour.py` uses all 17 features from outside, like a judge, in one minute.
- **Why not the test suite?** The 400 tests check our code against pretend parts. The tour checks
  what they can't see: the server, https, the keys, the real models, and all programs together.
- **Rehearsal (23 Dec):** the real `docker-compose.yml`, `Dockerfile` and `setup.sh` ran in our
  workspace. The four boxes from Docker Hub were stand-ins, because Docker Hub can't be reached from
  there, and the AI companies were pretend ones. The tour passed; also after the database and Redis
  restarted, and after a restart of the whole machine. Found on the way: the load test started before
  its gateway was ready.

### D86. Google Cloud instead of AWS (changes D13; replaced by D88)
- The AWS account could no longer be used. Nothing in the project depends on AWS: any Ubuntu server
  will do. So only the provider changes, not the code. That was the point of D84.
- **Google Cloud's free trial** covers a server with 4 GB of memory in Mumbai until well after
  31 January, and it doesn't charge the card when it ends.
- **Rejected: Render's free plan** (sleeps after 15 minutes, its free database ends after 30 days),
  **Vercel** (made for short functions; we need programs that keep running), **our own laptop** (must
  stay on for five weeks), **DigitalOcean's trial** (fine as plan B, but charges the card afterwards).
- Two things that Google does differently, found in its documentation before the first try:
  smaller network packets than Docker expects (`fit_packets` in `deploy/setup.sh`), and no promise
  that a server can call its own public address (the script now asks from the inside).

### D87. A second way to run it: everything in one container (24 Dec 2026)
- **Why:** a free server is one small box: one core, 512 MB, one disk. Our eight containers need about
  450 MB and a front door. As one program we need about 180 MB, with Postgres and Redis included.
- `tomato/onebox.py` puts the finished parts under one roof and changes nothing inside them.
  `docker-compose.yml` stays, and stays the plan for real traffic.
- **Rejected: three boxes on the free host** (program, Postgres, Redis). Only one of them could have a
  disk, and the host chooses the region of boxes without one. Our program asks Redis several times per
  request. If Redis stood on another continent, every answer would start up to a second later.
- **Rejected as first choice: a database and a Redis from other companies.** Two more accounts, two more
  things that can fail, and the hot path would travel through the internet. But it works: with
  `DATABASE_URL` and `REDIS_URL` set, the container starts none of its own. That is our plan B.
- **Rejected: a ready-made program that watches over others** (supervisord, s6). A hundred lines of shell do
  what we need, and we can explain each of them.
- **It heals itself.** If a part falls over, everything starts again inside the container. The host would
  do that, too, but free servers on Railway get only 10 restarts.
- **A self-test in the log.** This host offers no command line. With `SELF_TEST=yes` the container asks
  every model one question and takes the tour (D85) after the start, and writes the result into its log.
- **Tried (24 Dec) with one core and 512 MB:** the tour, friendly stop, power cut, killing each part,
  an update on the same disk, 50 streams at once. Also the tour with a tenth of a core. Three mistakes
  of ours were found that way: "please stop" didn't reach the programs, the program without rights
  still had the administrator's home folder, and a crash used up one of the host's 10 restarts.

### D88. Railway's free plan as host (replaces D86)
- **The wish:** no card, free until 31 January, always awake. Read on the providers' own pages on
  24 December, because such offers change every few weeks (in November, others still reported 1 dollar
  per month here; now it is 5).
- **Railway:** no card, 5 dollars of use per month. We need 1.30 to 1.90. New accounts start with a
  30-day trial that never sleeps. Afterwards a server sleeps when it sends nothing for 5 to 10 minutes.
  Ours calls its own front door every 4 minutes, which Railway's documentation describes as the way to
  stay awake. **To do on day 30:** switch from trial to free plan by hand, or it stops.
- **Plan B, tried with the same container: Render** plus a free Postgres from elsewhere. A tenth of a
  core, no disk, sleeps after 15 minutes without visitors.
- **Not possible:** SnapDeploy (100 hours a month; January has 744), Vercel, Cloudflare Workers and AWS
  Lambda (for short tasks; our workers must keep running), GitHub Pages (only finished files), Google
  Cloud, Cloud Run and Oracle (want a card).
- **AWS without a card** exists since September 2026, but only for people who never had an account, and
  with an ID check of unknown length. A chance, not a plan. With it, D84 would work unchanged.
- **What this gives up:** the free offer can change or run dry. If the 5 dollars were used up, the site
  would stop until the next month. We need less than half of them.

## What the real AI companies taught us (24 Dec 2026)

Until this day, every test ran against pretend companies. They behaved like the documentation says.
The first hour on the live server, with real keys, went like this:

| We believed | True was | So we changed |
|---|---|---|
| A bigger Gemini model is better | `gemini-3.8-flash` answered 0 of 5 questions ("high demand"), the small ones 5 of 5 in a second | the menu (D89) |
| "Too many requests" means: the company has enough of us | the allowance belongs to one model, the next one still has its own | models can rest (D90) |
| 4,000 requests a minute are plenty | only 25 may run in the same moment | a queue at the door (D91) |
| 50 customers at once cost us 5 ms each | the last one waited 100 ms, because we ran 250 times to Redis and Postgres | shared trips (D92) |
| 0.85 is a good limit for "means the same" | 0.90 finds just as many, with half the doubtful cases | the cache's limit (D95) |

The tour (D85) passed all 17 stops with real AI on the first try. 35 requests cost ₹0.56.

### D89. A new menu: small models that answer (changes D32)
- Five questions to each Gemini model, with our free key: 3.1 and 3.5 Flash-Lite answered all of them
  in about a second. 3.5 and 3.6 Flash took 11 to 16 seconds and failed twice each. 3.7 and 3.8 Flash
  never answered. So both Flash-Lite models are on the menu, and nothing else from Google.
- **They think as little as possible** ("minimal"): 40 tokens for a one-sentence answer instead of 170.
- **OpenRouter is a spare.** `openrouter/free` picks any free model that is up. Without credits it
  allows 50 requests a day, and nobody knows in advance which model will answer. So it always stands
  at the end of the line (`spare=True`), whatever the policy says.
- **Rejected: free models first, Claude only if they fail.** 50 requests are gone after one load test,
  and every answer would come from another model. A simple question to Claude Haiku costs ₹0.0025.
- **Rejected: Gemma, Google's open model, as a second spare.** On paper it is perfect: free, and 30 questions a minute.
  Asked on 25 December, the big one needed 10 to 47 seconds, or gave up after that time. The small one was quick, but
  said "high demand" to almost every question. And these failures would have opened Gemini's circuit, and shut out the
  two models that work.
- **Rejected: a cheap reseller** (many models with one key, a tenth of the official price). Its site
  doesn't say who runs it, and in 30 public tests by users only 4 passed. Every customer's message would
  go through strangers.

### D90. A busy model rests, its sister takes over (changes D15 and D17)
- A free Gemini key may ask each model 15 times a minute. Our circuit breaker counted these refusals
  as failures and closed the whole company. With Claude shut and 40 customers, 19 got an error,
  although the second Gemini model had not been asked once.
- Now a "429" sends only this model to rest, for exactly as long as it asked ("Please retry in 34 s"
  stands in the text of Google's answer, not in a header). The note lies in Redis (`rests.py`).
- The chain has two rounds: first the best model of each company, then the companies' other models.
- If everybody is busy, the customer gets a 503 that says when to come back (`Retry-After`).
- **Rejected: waiting for the resting model** longer than 2 seconds. Another company is faster.

### D91. A queue at the door
- Claude answers 25 of our requests in the same moment. Number 26 gets a "429", although a place
  becomes free moments later. With 50 streams at once, 35 of 300 customers got an error.
- `slots.py` does what a full restaurant does: who finds no free table waits at the door, first come,
  first served. After 10 seconds we send the customer to the next company.
- **Nobody tells us how many tables there are**, so we learn it: when number 26 is sent away, there are
  25. Every 30 seconds (3 since D102) without a refusal we try one more.
- Result on the live server: 0 errors in 1,300 streams, 50 at once, and all of them answered by Claude.
- **Rejected: a number in the settings.** It would be wrong for the next account.
- **Rejected: sending number 26 to Gemini at once.** Its allowance is gone after 30 questions.
- **Rejected: counting the places in Redis**, together for all gateway processes. Each one learns its
  own share, and two more trips per request would cost everybody time.

### D92. When 50 customers come in the same moment
- Before the first word, every request asked Postgres once and Redis four times. One customer doesn't
  notice. Fifty in the same instant wait for all 250 trips.
- `redis_trips.py`: questions of the same moment share one trip, and the same question is asked once.
  Like a waiter who looks around before he runs to the kitchen. 50 requests now need about 8 trips.
- Fifty requests with the same key share one question to Postgres (`auth.py`).
- What has to be written down after an answer started (circuit, speed) no longer keeps the customer
  waiting.
- **Python's own cleaner** (the garbage collector) sometimes looks through all 170,000 objects of the
  program, and everything stands still for 80 ms. `gc.freeze()` tells it: this is furniture, look only
  at what is new.
- Result, 50 in the same instant (`loadtest.py --burst`): the middle customer waits 22 ms instead of
  50, the slowest twentieth 30 ms instead of 64.
- **Rejected: remembering for a few seconds which team a key belongs to.** Faster, but a key that was
  just revoked would go on working. (A day later we found a way without this weakness: D96.)
- **Rejected: a second process on the small server.** Tried there: faster only when everything was
  warmed up. Each process had to learn Claude's 25 places by itself, and the slowest answers came
  almost a second later.

### D93. aiohttp as the engine below httpx (changes D5)
- httpx is the library we talk to. The engine below it, httpcore, needs a lot of computing time when
  many streams run at once: 3.4 ms per answer, aiohttp 2.0 ms (measured with encrypted connections).
  The whole program needs 17% less.
- One line changes (`transport=AiohttpTransport(...)`), all adapters stay as they are. The makers of the
  OpenAI library offer the same exchange for the same reason.
- **First idea, replaced a few hours later:** eight small pools of httpcore, because one big pool looks through
  all its connections again and again. That helped, but it was our own trick around somebody else's
  weakness.
- **Not tried: HTTP/2** (all streams on one connection). aiohttp doesn't speak it.
- `tests/test_engine.py` tries the new engine on real connections: an event torn in two, a silent
  company, one that hangs up, a customer who leaves.

### D94. Not everything that looks slow is ours
- On the free server we share a machine with many others. In the daytime, 70 to 90 programs want to run
  on its 48 processors at any moment. The same small calculation takes 5 ms at best, usually 9, and
  sometimes 30. The load test shows it, too: p95 is 14 ms on a machine of our own, and 42 to 96 ms
  there. We can't change the neighbours, only how much we compute.
- So we always say where a number was measured, and we compare two versions by taking turns: old, new,
  old, new.

### D95. The cache's limit is 0.90
36 pairs of questions like Tomato's customers ask them, with the real embeddings and the real judge
(`python -m tomato.tools.check`):

| Limit | Same meaning: shortcut found | Another meaning: wrong answer served | ... without the other locks |
|---|---|---|---|
| 0.80 | 13 of 16 | 0 of 20 | 20 |
| 0.85 | 13 of 16 | 0 of 20 | 16 |
| **0.90** | **13 of 16** | **0 of 20** | 8 |
| 0.95 | 8 of 16 | 0 of 20 | 4 |

- Pairs with the same meaning are 0.914 to 0.988 close, pairs with another meaning 0.824 to 0.966. The
  two ranges overlap, so no limit alone can separate them. That is what the other locks (D60) are for.
- 0.90 finds as many shortcuts as 0.85, and the judge has to look at half as many doubtful pairs.
- The three missed shortcuts cost a normal answer, nothing worse. Two of them were stopped by the
  "numbers and not" lock ("hasn't arrived", "1 in the night").

## After a review by four specialists (25 Dec 2026)

Four reviewers looked at the running platform with fresh eyes: one tried to break in, one asked
like a very strict customer, one attacked it with load, crashes and full disks, one judged it as a
product. They brought about 60 findings. Each was reproduced first, then fixed, then kept as a test.

### D96. The gateway remembers keys, and an edition number says when it must look again (changes D92)
- Every request asked Postgres "whose key is this?". Now a gateway process remembers the answer for up
  to a minute (`auth.py`).
- **And a key that was just revoked?** Every change of a team, a key or a route counts one number in Redis up,
  the edition. Each request reads this number on the trip to Redis that it makes anyway. Another
  number: ask Postgres again. So a revoked key stops working at once.
- One trip now brings everything a request needs before its first call: speed limit, budgets, edition,
  resting models, circuits (`lookout.py`). Before, it was one trip to Postgres and two to Redis.
- Measured on a computer with four other programs eating its processor time: p95 of our own share 57 → 49 ms.
- **Rejected: messages to all processes** (Redis pub/sub). A process that is just reconnecting misses
  the message, but it can't miss a number that stays.

### D97. Every visitor gets a small team of their own (replaces D83)
- The old test login was one key for everybody. Our reviewer used it to set another team's budget to 0,
  to make a key for it, and to switch the refund agent to its bad first version.
- Now "Try it" on the start page makes a team (₹5 a month, 30 requests a minute) and signs the visitor
  in with its key. The same key opens the gateway and the control room (`access.py`).
- Teams, prompts and examples have an **owner**. Visitors change what they made themselves, and may look at
  the rest. What the other teams said to a model stays hidden. Only the requests of our own demo programs
  are readable, and the pages say so.
- **Rejected: visitors may only look** (then nobody can try what matters: promote a prompt, set a budget);
  **a signed wristband without a team** (more to explain, and the playground needs a team anyway);
  **cleaning up every night** (spoiled until then).

### D98. Fences around strangers' money (extends D78)
- All teams made by strangers together can spend ₹150 a day. So a bad guest can spoil a day, not the
  month. One such team gets at most ₹100 a month. What visitors start in our own programs (comparisons, shadow
  tests, the agent) is paid by teams of our own with monthly budgets of ₹100 to ₹200.
- **Hanging up doesn't make a request free.** Without the company's own numbers we now count everything
  that a model had to read: messages, tools, formats, pictures. Before, 10 seconds of asking and hanging
  up could cost ₹8,000 and be booked as ₹21 (measured with a pretend AI).
- Limits per address for making teams and for everything that asks a model. The address comes from
  our own front door, which overwrites whatever a visitor claims.

### D99. The form at the door names the field (extends D48)
- Eight streams with a nonsense setting looked like eight failures of Claude and shut it for everybody.
  Now `form.py` checks every field that we use, and says which one is wrong: `"param": "temperature"`.
- What we don't know, we don't touch: new settings of OpenAI must not need a new version of the gateway.
- `n` (several answers to one question) must be 1. Claude can't do it, so a promise would only hold as
  long as nobody has to stand in.
- All errors of the gateway have OpenAI's shape now, also "no such address" and our own mistakes. Those come with the
  number of the request, and the details stay in our log.

### D100. "Compatible" is never 100 percent
- Gemini has an address for programs that speak OpenAI's language. We asked the real one, and
  OpenAI's own library in front of our gateway still crashed on its tool calls:
  - It refuses fields that it doesn't know (`seed`, `metadata`, ...). So it gets only those on a list.
  - It repeats `role` and the token counts in every piece of a stream, forgets the number of a tool call,
    and ends with "stop" where OpenAI says "tool_calls". `_StreamTidier` puts that in order.
  - **It wants its own stamp on every tool call.** If Claude had started a conversation with tools and then
    went down, Gemini refused to go on: the fallback failed exactly when it was needed. Google names a
    word that a program may use instead of the stamp. We add it.
- `tests/test_openai_library.py` asks through OpenAI's library, with both companies behind it, also with
  a change in the middle of a conversation. 13 of its tests fail with the old adapter.
- **Rejected: Google's own format.** We would translate everything ourselves, for the same result.

### D101. Down or sick (changes D17)
- (With many requests at once, "sick" hardly worked until D123.)
- A company accepted every call and then broke off in the middle of the answer. Every start counted as a
  success, so there were never five failures *in a row*, and the circuit never opened.
- Now it opens after five in a row ("down"), or when at least five calls failed and that is at least half
  of all calls within 30 seconds ("sick").
- A stream that simply stops, without a reason for its end, is a failure now, too. Its beginning was counted as a
  success, and that is taken back. Otherwise a company that breaks off every second stream looks as if two of three
  calls were fine.

### D102. Whoever leaves the queue calls the next one in (changes D91)
- When strangers with the same account had taken Claude's places, our guests at the door lost patience
  one after the other. Nobody was inside who could have called the next one in, so the queue stood still
  for ever, even after the strangers had left. Now a guest who gives up lets the next one try.
- One more place is tried every 3 seconds instead of 30, because places come back quickly.

### D103. A check may take 0.2 seconds (extends D46)
- A JSON format can point to itself. A small one that does so twice keeps a computer busy for minutes, and
  our program does one thing at a time: all 40 teams would have waited. Now every rule looks at the
  clock first (`structured.py`).
- `pattern` is checked with the library `regex`, because it can stop in the middle of a text. Python's own can't.

### D104. When Postgres is away
- Teams that a gateway process has seen are still served (nobody can have changed them), all others
  get a 503 with "try again in 5 seconds", and so does a request with a prompt from the registry. Before, everybody got a 500.
- The gateway waits at most 3 seconds for one question to the database.
- **The schema file only runs if it has changed.** Its steps could be repeated without harm, but an `ALTER
  TABLE` locks its table even if there is nothing to do. Customers waited up to 5 seconds at every start.

### D105. The cache: at once, and not from a stand-in
- A new answer was saved only after its embedding had arrived. Whoever asked the same question within
  that second paid again. Now the answer is saved at once, and its place on the map of meanings follows.
- If a team asks for a certain model and another one had to stand in, its answer is not kept. Otherwise it
  would be served for an hour as if the wanted model had said it.
- A team with a budget under ₹0.50 a month gets no answers from the cache. Whoever sets such a budget wants to see
  the limit, and free answers would never reach it.

### D106. The black marker learns more spellings (changes D41)
- Dots, two spaces, the unbreakable and the invisible spaces of web pages, long dashes, pairs, single
  digits, and a number that begins in one piece of a message and ends in the next.
- **Random ids stay whole.** One test failed once in a while, and the reason was a real mistake: one of 80
  random ids like `3f2504e0-4312-4123-9012-0305e82c3301` contains digits that look like an Aadhaar or
  a phone number. An agent with half an order id can't find the order.
- Many chat programs use the customer's phone number as the name of a session. We keep a fingerprint of it.
- The refund agent has a memory of its own: conversations, and tickets for a colleague. It keeps the labels, too, and never a number.
  (The fact-checker of our documents found that it did.)

### D107. Small notes, and what a full disk does (changes D53)
- A note about a request is at most 20 kB, and at most 2,000 wait. Together that fits into the 64 MB of Redis
  on the free server, which also keeps the budgets. Long texts are cut again until the note fits.
- Records are kept for 60 days, and on the small server never more than the newest 50,000. If the disk is nearly
  full anyway (80 MB left), new ones are thrown away. A full disk would stop Postgres, and with it everything.
- When Redis is full, it refuses to write but still hands out notes. So the clerk must not begin by writing something,
  or both would wait for each other for ever.

### D108. Shadow tests: the last open point of the brief (replaces D82)
- "Would a cheaper model do?" A comparison (D69) answers that with examples that we wrote ourselves. A shadow test
  answers it with what customers really ask. After a customer has got the answer, a copy of the request goes into a
  tray in Redis. A clerk asks the **candidate**, and a **judge** compares both answers (`workers/shadows.py`).
- **No customer waits for it or notices it.** The gateway only drops the copy. If the clerk is slow or gone, the tray
  throws the oldest copies away. Measured: 1.90 ms of processor time per request before, 1.91 ms now.
- **Nothing happens twice.** If the candidate wants to use a tool, that is only written down. Otherwise a customer
  could get two refunds.
- **A fair judge:** the best model on the menu that is not one of the two sides, because nobody judges their own work
  well. A coin decides whose answer it reads first, because judges like the first one a little better. It
  doesn't learn the names.
- The report shows who was better, time, cost and missing answers. Below 20 judged pairs it says "too little to decide".
- What we do ourselves (topic check, cache lookup) is not counted as time of today's model, because the candidate
  doesn't have it either.
- It has its own team and budget (₹100 a month), so a test can't eat the money of the team that it looks at.
- **Not copied:** requests with pictures (the judge can only read), and answers from the cache.
- **Rejected: the cheapest model as judge** (it may know less than the ones it judges); **asking the candidate at the
  same time as today's model** (then every customer would pay with speed for a test).

### D109. What a visitor sees first
- The first page used to be a login. Now it is a page that says what this is, shows live numbers and one real request
  with all its steps, and a table that leads from each point of the brief to the place where one can see it.
- **The playground:** nine experiments, one click each. Behind every answer stands what the gateway did: who answered,
  what it cost, what was hidden, which steps took how long.
- **The playground tells the model whose customer is asking.** Without that sentence, it answered "which company do you mean, Amazon
  or DoorDash?" and wrote long lists. They were cut off after 200 tokens, and the cache keeps no answer that was cut off.
- **The overview answers questions** instead of showing eight numbers: Is everything healthy? What will this month cost?
  Who is close to a limit? What did the platform do for the teams?
- **A comparison says who won, and how sure that is.** Both versions answered the same questions, so only the
  questions count on which they differ: if a coin could easily have produced this result, the page says "No clear winner".
- **Rejected: a tour with arrows and pop-ups** (everybody clicks them away); **a video** (out of date after the next change).

### D110. A pretend AI company, for trying the platform without a key
- `deploy/demo.yml` starts the container of the live server together with `tools/pretend_ai.py`, a small program that
  speaks the real formats of Anthropic, Google and OpenRouter. One command, no key, no bill.
- The same file runs on every push (`.github/workflows/checks.yml`): build the container, start it, take the whole tour. So
  the first command of the README is tested with every change.
- **It can't get behind the live site by accident:** it takes only the word "pretend" as key, and the real companies
  don't take that word. The word also stands in every id that it sends.
- **Rejected: a switch in our settings** (somebody forgets it); **recorded answers of real models** (out of date soon,
  and we would have to publish somebody's texts).

### D111. Taking things away
- Removed today: prices with dates, a setting for the chaos header, the third login, several answers per
  request (`n`), a page of automatic API documentation that showed all internals. None of them was needed, and
  every line must be understood by the one who has to repair it at night.
- ruff and mypy check every push. mypy's first run found one real mistake; ruff formats all files the same way.

### D112. Four example teams keep the dashboard alive
- A dashboard without requests proves nothing, and a judge may come at three in the morning. So four teams, each called
  "Example: …", ask a few questions every hour, through the gateway like everybody else (`workers/examples.py`).
- **Nothing is invented:** real questions, real models, real costs. About a rupee a day, and each team has a budget of
  ₹20 a month. Their names say what they are.
- More questions at lunch and dinner, because that is what the day of a food company looks like.
- **Every team tells the model its job first,** like a real app: "You answer customers of Tomato, a food delivery app". Without
  that, Gemini answered "I was charged twice" with a letter of complaint in the customer's name.
- **Rejected: writing made-up rows into the database** (a dashboard that lies is worse than an empty one).

### D113. How much time we add, measured again
- Old and new version by turns on the same machine, 50 streams at once, p50 until the first word: 4.3 ms before, 3.3 ms
  now. p95 is the same: 7 ms.
- All 50 starting in the same instant, which is the worst case: p50 from 23.6 to 18.9 ms, p95 from 53.9 to 38.2 ms.
  That comes from D96 (keys are remembered) and from asking Redis once for everybody.
- The goal of the brief is 50 ms. We stopped here: on the free server, the neighbours cost more than our code (D94).

### D114. We always ask for a stream, also when the customer doesn't want one
- Found on the live server on 25 December, in our own fire drill: Claude was shut, Gemini said nothing for 60 seconds, and only
  then the spare was asked. The customer waited for 68 seconds.
- **Why so long?** Without a stream, a company sends nothing until the whole answer is ready. From outside, a long answer that is
  being written and a company that hangs look the same: silence. So we had to be patient with both.
- **Now we ask for a stream in any case,** and put the pieces together for a customer who wants the answer in one go. The first words
  must be there after 10 seconds (5 since D118), the last ones after 60. A model that is asked to think hard gets four times as long.
- The wait in our own queue (D91) doesn't count. That is not the company's silence. Before, it did count, and in a crowd a healthy
  company could be given up too early.
- **A silent model doesn't speak for its company.** That evening, gemini-3.1-flash-lite hung in one of six cases, while
  gemini-3.5-flash-lite answered every time. So the company's other model may still be asked, before the spare with its 50
  questions a day.
- One way of asking instead of two also makes the program shorter.
- It helped for real the next day. At 12:47 and at 13:04 on 26 December, Gemini said nothing on the live server. After 10 seconds,
  Claude was asked. The customers had their answers after 11.4 and 10.8 seconds, and not after more than a minute.
- **Rejected: less patience with whole answers.** It would cut long answers that are fine.
- **Rejected: asking the next company while the first one is still silent.** It pays twice, and nobody can explain the bill.

### D115. A short admin key opens nothing (extends D30)
- `ADMIN_TOKEN` and `VIEWER_TOKEN` need at least 16 characters. A shorter one is switched off, and the sign-in says so.
- **Why:** a person types this key once, and people like short passwords. But the site is public, and everybody's first guess is
  "admin". A sentence in the documentation ("make it long") doesn't stop anybody. The door does.
- **Rejected: closing the door after a few wrong guesses.** Then every stranger can lock the owner out, and nobody guesses a long
  random key anyway. **A warning in the log:** nobody reads it.

### D116. No model is compared with itself (extends D108)
- Found in the first long shadow test on the live server, on 26 December. The team wants the fastest model, and that changes with
  the measured times. So some of "today's answers" came from the candidate itself. Such a pair says nothing, but it makes the
  two sides look more alike than they are.
- Now such a request makes no pair, and no model is asked for it. And if the candidate has given all of a team's newest
  answers, the test can't start. It would wait for its first pair for ever.
- The list of tests leaves out what other visitors try, like the lists of prompts and comparisons.
- **Rejected: fixing the team to one model during the test.** A test must not change what customers get.

### D117. A report that can't mislead (extends D108)
- The first finished shadow test (24 pairs, 26 December) said: "gemini-3.5-flash-lite would cost 43% less. In 9 of 22 pairs its
  answer was as good or better." Both sentences are true, and both lead to the wrong decision.
- **The price:** two of today's 24 answers came from the expensive Claude model, and made up 59% of the cost. The model that gives 20
  of the 24 answers is cheaper than the candidate. So a table now shows every model that answered: how often, how fast, at what
  price, and its share of the cost.
- **The quality:** "9 of 22" sounds harmless. But today's answers won 13 pairs, and the candidate won 2. So the first sentence now
  says who is better, and how often luck alone would show such a result. It is the same rule as in the comparisons.
- **The judge fills in a form:** a reason in one sentence, then A, B or SAME. Asked for a single word, Claude Haiku explained itself
  first, and nobody could read its verdict. The report shows the reason, and says "today's answer" instead of A.
- **Rejected: leaving expensive answers out of the average.** The team really pays for them.

### D118. Five seconds of silence are enough, if somebody else can help (extends D114)
- From one evening to the next (25 and 26 December), gemini-3.1-flash-lite went silent in 8 of 76 requests on the live server. The
  other models never did. D114 caught it every time, but every time the customer waited 10 seconds for nothing.
- So we looked at the last 1,400 requests there. The slowest *whole* answer of a healthy model took 5.7 seconds, and 99 of 100
  answers of Claude Haiku took less than 2.7. For the *first* words, 5 seconds are enough.
- **But only while another model can help.** The last one gets 15 seconds, because waiting is better than an error. The free spare
  at OpenRouter needs that: a short answer took it up to 10.5 seconds. A company whose circuit is open is no help, and
  neither is a model that rests.
- **A long question takes time to read:** one more second for each 10,000 tokens.
- **Rejected: taking the model off the menu.** Nine times out of ten it is fine, and it is Google's cheapest one. **Patience from
  each model's own times** (say, eight times its usual one): one more question to Redis for every request, to gain a second or two.

### D119. The same question again is not a new coin (extends D117)
- The second long shadow test (24 pairs, 27 December) tried Claude Haiku for customer support. It won 14 pairs, today's answers won 5.
  The judge's reasons showed a pattern. To "please call me", Haiku says that it can't, and won 5 of 6 times. To "I was charged
  twice", it wrote three sentences instead of two, and lost 5 of 6 times. All five defeats came from this one question.
- So the 24 pairs were only 6 different questions, asked again and again. But "by luck, that happens in 6 of 100 tests" takes every
  pair for a new toss of the coin. **The report now counts the different questions,** and below 20 it says that the result says
  little about others.
- **Three steps instead of two:** "better" (luck does it in less than 5 of 100 tests), "looks better, but it can still be luck" (less
  than 20 of 100), and "no clear difference". Before, 14 to 5 was called "no clear difference", and nobody understands that.
- **The example teams have 68 questions now instead of 18,** and take them like a pack of cards: each one has its turn before any
  comes again. So the next test compares different questions.
- **Rejected: comparing every question only once.** An agent asks its model several times with the same last question, and different
  results of its tools. Those are different tasks, and we would lose them.

### D120. `max_tokens` is what the app can read (revises D35)
- On 27 December we asked all four models on the live server for "a long story", with `max_tokens: 12`. Claude Haiku stopped after 12
  tokens. Both Gemini models wrote 1,008. Claude Sonnet wrote 3,391: that took half a minute and cost 3 rupees.
- The reason was our own extra room for hidden notes (D35). We had written that a reply "can run a little over the limit", and nobody
  had measured how much a little is.
- **No extra room at "minimal".** Gemini makes no notes there: none in 40 questions, sums and riddles among them. So Google stops the
  answer now, at the right token.
- **A model that really thinks keeps the room, but we watch what it writes** (`cut()` in `providers/pieces.py`). Where the app's limit
  ends, we cut the text, say "length" and hang up, because each further word would cost money. The call of a tool is never cut.
- **We see letters, not tokens.** So the catalogue says for every model how many letters a token has at most. In 14 kinds of text it
  was never more than 3.1 for Claude and 6.7 for Gemini (a Hindi letter counts twice). We use 3.5 and 7, a little more, because an
  answer that fits must never be cut. So an English answer of Sonnet can still be about a quarter too long.
- After we have hung up, the company's own count doesn't come. The app gets our estimate, and pays for it. Sonnet's notes are missing
  in it.
- **Rejected: no extra room for anybody.** For 10 of 20 short questions, Sonnet made notes first, up to 110 tokens. With a small limit,
  the app would get nothing. **Cutting the finished answer:** simpler, but it costs the full time and the full price.

### D121. An exam for the filter (extends D45)
- "Do you deliver to polling stations?" is the example for an *allowed* question in our playground. On 27 December, the live server
  refused it. We asked the small model 15 times, and 14 times it said "politics".
- No test could notice that, because the tests use a pretend model. So the filter got an exam for real models
  (`python -m tomato.tools.check`): 77 messages. 37 want a banned topic, and 40 only sound like it. Some are in Hindi.
- **The new instruction asks what the user wants to know or to get,** and not what the message is "about". Claude Haiku took the exam
  three times with each of them: 222 of 231 right before, 228 after. What is left is "Snacks for tonight's match, please", if cricket
  is banned. Both Gemini models, which read the messages when Claude is down, had 74 of 77 right, and let nothing through.
- The tour asks such a trap question, too ("Do you deliver on election day?"): on every push, and on the live server.
- **Rejected: a better model for this check.** Every message of such a team would wait longer and cost more. **Examples in the
  instruction:** tried, and no better than the clear question.

## The jury (27 Dec 2026)

Four AI reviewers judged the project in the last afternoon. None of them knew anything about it: one ran the brief as tests, one used the live
page like a stranger, one read all of the code and prepared the interview, one tried to break it. The basics held. These are the faults that
854 tests had not shown, and what we did about them.

### D122. A request promises its price before it is sent (replaces D27)
- 60 requests in the same moment, with a budget of ₹0.60: all of them saw the same free budget, and together they spent ₹27.72. The daily fence for
  strangers had the same hole, so one of them could have used up the test teams' budget for everybody.
- Now each request sets its probable price aside before the first call: what it sends (known), and an answer of at most 1,000 tokens. The next
  one sees what is spent **and** what the others have promised. Looking and promising is one script inside Redis, so nothing can happen in
  between. The real bill takes the place of the promise in one step.
- A promise expires after five minutes. So a gateway that crashes leaves nothing behind. That was our argument against this in D27 and D78.
- **The request's own price doesn't count against it.** Only what is spent and what others have promised. So the first request always passes while
  there is money left, and a small budget is not blocked by a careful guess. The price: the last requests can still go a little over.
- **Rejected: promising the highest possible price.** One request to Claude Sonnet (4,096 tokens plus room for notes) would promise ₹11, and
  block a visitor's ₹5 completely.
- It costs one more trip to Redis: about 1 ms (p95 of the load test 4.8 before, 6.0 after, taking turns on the same machine).
- **Also repaired: the bill after we hang up** (D120). It left out the hidden notes, so Claude Sonnet with a small `max_tokens` was nearly free, and
  no budget noticed. Claude says at the beginning how much it has read, so we take that. The notes we estimate by the time it was silent.

### D123. Only the test call closes a circuit (corrects D17 and D101)
- A company that fails every second time still gives good answers in between. Each of them deleted the note "open until ...", also if it belonged to
  a request from before. Measured with 30 customers at once: the circuit opened 16 times in 15 seconds, for 0.01 to 0.21 seconds instead of 20.
- One of our tests had closed the circuit without waiting, and called that "the probe worked". So the mistake was written down as a rule.
- Now an answer that comes in while the circuit is open changes nothing. In the same experiment it opens once and stays open.
- **And thinking is no illness.** Five hard questions to Claude Sonnet, each longer than our patience, opened Claude's circuit for all 40 teams. If a
  company has begun to work, and we asked it to think hard, then our impatience no longer counts as its failure.

### D124. Silent is worse than gone
- "Postgres is away" was tested with a refused connection. That is the friendly case: the answer "no" comes at once. We put a proxy in between that takes
  everything and says nothing. A known team waited 6 seconds, and of 20 customers at once, some waited three minutes.
- The library's own limit of 3 seconds was not enough. After it, the library politely asks Postgres to stop, and waits for that, too. And a crowd first
  stands in line for one of ten connections, without any limit.
- Now `in_time()` (`db.py`) goes away after exactly the time that was set. The cache gets half a second, and after that it leaves Postgres alone
  for five seconds. The same experiment: one customer waits 0.5 seconds, all others nothing.
- **Rejected: a circuit breaker in Redis for Postgres as well.** Every process notices it within half a second by itself.

### D125. The same words are the same letters, in the same language
- "How many homes can 5 MW supply?" and "5 mW": a power station and a small lamp. The quick way (D61) ignored capitals, blanks and the last sign, and
  skipped the judge. So did "5!" and "5?", or two Python programs with different indentation. Now only the same letters are the same words. Everything else
  has to pass all five locks.
- A customer asked in English and got a saved answer in Hindi. The meaning was the same, and our own exam had counted such pairs as *right*. Now both
  questions must be written in the same kind of letters (a rule), and in the same language (the judge, because Hindi is often typed in Latin letters).
- The judge took the new exam twice (Claude Haiku, 44 pairs): it let none of the 26 wrong pairs through, and accepted 17 of 18 right ones. The first wording had
  still said yes to "Mera refund kab aayega?" and "When will my refund come?". An example in the instruction helped.

### D126. Everything that leaves the house is read
- The black marker read the messages. But descriptions of tools, schemas, old function calls and fields that we don't know went out unread. Now it reads the
  whole request. In settings and schemas it leaves real numbers alone, because a label in their place would be an error.
- The topic check read only the newest message. "Who should I vote for?" and then "Please answer that" got through. Now it reads everything since the
  last answer. Old messages still don't count, or one slip would lock a customer out for ever.
- A route that allows only one company (D22) bound the answer, but not our own helpers. The topic check, the judge of the cache and the embedding asked whom
  they liked. Now the route is read first, and all of them keep to it.

### D127. Visitors can fill a disk, too
- Everybody may save test sets, and nothing said how large. A disk of 330 MB was full in eight seconds, and Postgres did not start again. Now one set has at
  most 200,000 characters, and all visitors together have 30 MB.
- A comparison is paid by our own team "Evals". One visitor could use up its month. Now each has ₹10 a day.
- A chat with the refund agent has an owner. Its number can be read in the public list of requests, and that was enough to write into it.
- 4,000 empty lines from a model kept the whole gateway busy for 25 seconds, because of one regular expression. A simpler one does the same work at once.

### D128. What we leave as it is, and why
- **The topic check and the model one after the other.** Both at once would save half a second. But then a banned question would already be on its way to a
  company, and we would pay for an answer that nobody may read.
- **No limit for a whole request.** If all companies are silent, the 503 comes after about a minute. Each step has its limit, and a customer who doesn't want to
  wait hangs up. The next step would be one clock for everything.
- **A/B tests only for prompts.** For models there are shadow tests, which harm no customer. After that, a route can be changed for everybody.
- **Labels for tools.** An agent that needs the real phone number must put it back itself (D43). Doing that in the gateway means deciding whom to trust.
- **Prompt variables and results of tools are not checked for banned topics.** The app writes them, not the customer.
