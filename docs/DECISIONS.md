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
