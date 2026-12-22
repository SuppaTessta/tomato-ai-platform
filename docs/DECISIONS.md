# Decision log

Every meaningful choice, what was rejected and why. Newest day at the bottom.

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

### D5. HTTP client: httpx, one shared client per provider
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

### D13. Hosting: one AWS VM with Docker Compose (details on deploy day)
- **Rejected:** Render free tier (sleeps after 15 min idle, free Postgres
  expires after 30 days); Oracle Always Free (capacity errors, idle reclaim);
  splitting across several free services (more to break, and Upstash's
  monthly command cap would not survive a load test).

### D14. Placeholder prices
- Rupee prices per million tokens are env settings with placeholder defaults.
  They must be set from each provider's pricing page before budgets (M3) go
  live.

## M2: routing and resilience (21 Dec 2026)

### D15. Three kinds of provider error, three reactions
- **Retry the same provider** after a backoff: 408, 409, 425, 429, 5xx, 529,
  timeouts, network errors (temporary trouble).
- **Skip straight to the next provider:** 401/403/404 and anything unexpected
  (our key or config for that provider is wrong; retrying can't fix it).
- **Stop and tell the client:** 400/413/422 (the request itself is bad, and
  every provider would refuse it).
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
- Closed → Open after 5 failures in 30 s → Half-open after a 20 s cooldown →
  exactly one probe request decides Closed or Open again.
- **Rejected:** in-process state (each of the gateway's worker processes would
  learn about an outage separately); counting failures forever (an old blip
  would trip the breaker days later, so failures expire after the window).
- The single probe uses Redis `SET NX` ("set only if not already set"): an
  atomic way to let exactly one request through, even across processes.
- If Redis is down, the breaker **fails open** (allows traffic). Losing the
  breaker is better than blocking every LLM call.

### D18. Chaos header does not trip the shared breaker (configurable)
- `X-Tomato-Chaos: fail-provider=<name>` fails that provider *for that request
  only*, which is what the brief says. If chaos failures counted, a test
  team could take a provider offline for all 40 real teams.
- `CHAOS_TRIPS_BREAKER=true` turns it on if we want to demo the breaker with
  chaos alone.

### D19. Pinned models still get fallbacks
- `"anthropic/claude-…"` tries Anthropic first, then others by policy.
- **Trade-off:** availability over exactness. The response header
  `X-Tomato-Fallback: true` makes the switch visible to the client.

### D20. Streaming fallback only before the first chunk; first-chunk timeout 15 s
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
  team's default policy, as the brief requires for `"model": "auto"`.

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
- The real cost is only known when the provider reports its token counts, so
  requests already in flight when a team hits its limit can overshoot a little.
- **Rejected for now: reserving an estimated cost up front.** It needs cleanup when
  a request crashes, and a wrong estimate refuses requests that would have fitted.
  It is the next step if overshoot ever matters (many expensive calls at once).

### D28. Usage comes from the provider's own numbers
- We only estimate (about 4 characters per token) if the final count never
  arrives, e.g. the client hangs up mid-stream. Hanging up early is still billed.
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
