-- Tomato AI Platform: control-plane database schema.
-- Every statement uses IF NOT EXISTS, so running this file twice is safe.
-- The services run it at startup (see tomato/db.py).

CREATE EXTENSION IF NOT EXISTS vector;     -- pgvector: the semantic cache compares meanings with it
CREATE EXTENSION IF NOT EXISTS pgcrypto;   -- gives gen_random_uuid()

-- A team is one of Tomato's 40 product teams. Budgets and routing are per team.
CREATE TABLE IF NOT EXISTS teams (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name            TEXT NOT NULL UNIQUE,
    -- How "auto" requests are routed: 'cheapest', 'fastest' or 'best_quality'.
    routing_policy  TEXT NOT NULL DEFAULT 'cheapest'
                    CHECK (routing_policy IN ('cheapest', 'fastest', 'best_quality')),
    -- Monthly limits. NULL means "no limit", 0 means "nothing allowed".
    -- 6 decimal places, not 2: one LLM call can cost a fraction of a paisa, and
    -- with 2 decimals a tiny budget like 0.001 would silently become 0.
    budget_inr      NUMERIC(14, 6),
    token_budget    BIGINT,
    -- Topics this team's requests may not talk about.
    blocked_topics  TEXT[] NOT NULL DEFAULT '{}',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Who may change the team (see tomato/control/access.py): 'admin', 'platform' (it belongs to one of our
-- own programs), or a visitor. Visitors are called like their first team, and they own that one, too.
ALTER TABLE teams ADD COLUMN IF NOT EXISTS owner TEXT NOT NULL DEFAULT 'admin';
UPDATE teams SET owner = name WHERE owner = 'admin' AND name LIKE 'eval-%';   -- from before we had this column

-- Settings of the team's semantic cache (see tomato/gateway/cache.py).
ALTER TABLE teams ADD COLUMN IF NOT EXISTS cache_enabled   BOOLEAN NOT NULL DEFAULT true;
ALTER TABLE teams ADD COLUMN IF NOT EXISTS cache_threshold REAL    NOT NULL DEFAULT 0.90;   -- 1 = same meaning
ALTER TABLE teams ALTER COLUMN cache_threshold SET DEFAULT 0.90;    -- it was 0.85 until we tested with real AI
ALTER TABLE teams ADD COLUMN IF NOT EXISTS cache_ttl_s     INTEGER NOT NULL DEFAULT 3600;   -- how long answers count

-- API keys. We never store the key itself, only a SHA-256 hash of it.
-- If the database leaks, nobody can use the hashes to call the gateway.
CREATE TABLE IF NOT EXISTS api_keys (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    team_id     UUID NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    key_hash    TEXT NOT NULL UNIQUE,
    key_prefix  TEXT NOT NULL,            -- first few characters, so humans can tell keys apart
    name        TEXT NOT NULL DEFAULT 'default',
    rpm         INTEGER,                  -- requests per minute allowed for this key; NULL = no limit
    revoked_at  TIMESTAMPTZ,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS api_keys_team_idx ON api_keys(team_id);

-- Named routes: a team can give different parts of its app different policies,
-- e.g. "support-chat" = fastest, "nightly-summary" = cheapest.
-- A request picks one with the header  X-Tomato-Route: <name>.
-- Without the header, the route is "default" and the team's routing_policy applies.
CREATE TABLE IF NOT EXISTS routes (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    team_id     UUID NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    name        TEXT NOT NULL,
    policy      TEXT NOT NULL CHECK (policy IN ('cheapest', 'fastest', 'best_quality')),
    providers   TEXT[],           -- allowed providers, in no particular order; NULL = all
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (team_id, name)
);

-- One row per LLM request: its life story. Written by the trace worker, never by the gateway.
-- No foreign key to teams on purpose: a trace must be storable whatever happens to the team,
-- and history should survive when a team is deleted (that's also why the name is copied).
CREATE TABLE IF NOT EXISTS traces (
    id                UUID PRIMARY KEY,           -- made by the gateway; filing twice changes nothing
    created_at        TIMESTAMPTZ NOT NULL,
    team_id           UUID NOT NULL,
    team_name         TEXT NOT NULL,
    key_id            UUID,
    session_id        TEXT,                       -- groups the calls of one agent run
    route             TEXT,
    policy            TEXT,
    requested_model   TEXT,
    stream            BOOLEAN NOT NULL,
    provider          TEXT,                       -- NULL: refused before any provider was asked
    model             TEXT,
    status            INTEGER NOT NULL,           -- 200 ok, 4xx refused, 499 client left, 5xx failed
    error_code        TEXT,
    prompt_tokens     INTEGER NOT NULL,
    completion_tokens INTEGER NOT NULL,
    cost_inr          NUMERIC(14, 6) NOT NULL,
    latency_ms        REAL NOT NULL,              -- from the request to the last piece of the answer
    first_words_ms    REAL,                       -- streams: until the client saw something
    overhead_ms       REAL,                       -- our own share, without waiting for providers
    cache             TEXT NOT NULL,              -- off, miss, hit
    fallback          BOOLEAN NOT NULL,
    attempts          JSONB NOT NULL,
    guardrails        JSONB NOT NULL,
    request           JSONB,                      -- personal details already hidden
    response          JSONB
);
CREATE INDEX IF NOT EXISTS traces_time_idx ON traces (created_at DESC);
CREATE INDEX IF NOT EXISTS traces_team_time_idx ON traces (team_id, created_at DESC);
CREATE INDEX IF NOT EXISTS traces_session_idx ON traces (session_id) WHERE session_id IS NOT NULL;
-- What the cache did: how it recognised the question, or why it wasn't asked. And what it saved.
ALTER TABLE traces ADD COLUMN IF NOT EXISTS cache_info JSONB;
ALTER TABLE traces ADD COLUMN IF NOT EXISTS saved_inr  NUMERIC(14, 6) NOT NULL DEFAULT 0;

-- The semantic cache: answers that may be used again.
CREATE TABLE IF NOT EXISTS cache_entries (
    team_id    UUID NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    context    TEXT NOT NULL,             -- fingerprint of everything around the question
    words      TEXT NOT NULL,             -- fingerprint of the question's words
    question   TEXT NOT NULL,             -- never contains personal details: such requests aren't saved
    embedding  vector(768),               -- NULL: found by the same words only
    answer     JSONB NOT NULL,
    cost_inr   NUMERIC(14, 6) NOT NULL,   -- what the answer cost, so we know what a hit saves
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (team_id, context, words)
);
CREATE INDEX IF NOT EXISTS cache_entries_newest_idx ON cache_entries (team_id, context, created_at DESC);
-- Keep the vectors inside the row. By default Postgres moves values over 2 kB to another place,
-- and fetching thousands of them from there is slow.
ALTER TABLE cache_entries ALTER COLUMN embedding SET STORAGE PLAIN;

-- Prompts: the instructions that apps give to a model. Every change is a new version, versions
-- are never changed, and one pointer says which one is live. So "promote" and "go back" are one
-- small update here, and no app has to be deployed.
CREATE TABLE IF NOT EXISTS prompts (
    name         TEXT PRIMARY KEY,
    description  TEXT NOT NULL DEFAULT '',
    live_version INTEGER NOT NULL,
    -- A/B test: this version goes to this share of the conversations. NULL = no test.
    test_version INTEGER,
    test_percent INTEGER NOT NULL DEFAULT 0 CHECK (test_percent BETWEEN 0 AND 100),
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE prompts ADD COLUMN IF NOT EXISTS owner       TEXT NOT NULL DEFAULT 'admin';   -- like teams.owner
ALTER TABLE prompts ADD COLUMN IF NOT EXISTS copied_from TEXT;                             -- the prompt it began as
CREATE TABLE IF NOT EXISTS prompt_versions (
    prompt     TEXT NOT NULL REFERENCES prompts(name) ON DELETE CASCADE,
    version    INTEGER NOT NULL,
    template   TEXT NOT NULL,                 -- with {{variables}}
    note       TEXT NOT NULL DEFAULT '',      -- what is new, in the author's words
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (prompt, version)
);
-- "Which version was live on Tuesday?"
CREATE TABLE IF NOT EXISTS prompt_history (
    id      BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    prompt  TEXT NOT NULL REFERENCES prompts(name) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    live_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE prompt_history ADD COLUMN IF NOT EXISTS who TEXT;    -- like teams.owner. NULL: from before we had this column
ALTER TABLE traces ADD COLUMN IF NOT EXISTS prompt         TEXT;
ALTER TABLE traces ADD COLUMN IF NOT EXISTS prompt_version INTEGER;
CREATE INDEX IF NOT EXISTS traces_prompt_idx ON traces (prompt, created_at DESC) WHERE prompt IS NOT NULL;

-- Thumbs up or down for one answer, sent by an app. Lets us compare versions on real users.
CREATE TABLE IF NOT EXISTS feedback (
    trace_id   UUID NOT NULL,
    team_id    UUID NOT NULL,                 -- counted only if the trace belongs to this team
    good       BOOLEAN NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (trace_id, team_id)
);

-- Datasets: example questions with the right answers.
CREATE TABLE IF NOT EXISTS datasets (
    name        TEXT PRIMARY KEY,
    description TEXT NOT NULL DEFAULT '',
    examples    JSONB NOT NULL,               -- see tomato/evals.py for the format
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

ALTER TABLE datasets ADD COLUMN IF NOT EXISTS owner TEXT NOT NULL DEFAULT 'admin';

-- Eval runs: every example, asked with every chosen version, on every chosen model.
CREATE TABLE IF NOT EXISTS eval_runs (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    prompt      TEXT NOT NULL,
    dataset     TEXT NOT NULL,
    versions    INTEGER[] NOT NULL,
    models      TEXT[] NOT NULL,
    examples    JSONB NOT NULL,               -- a copy, so that old results stay true when the dataset changes
    status      TEXT NOT NULL DEFAULT 'waiting' CHECK (status IN ('waiting', 'running', 'done', 'stopped')),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ,
    alive_at    TIMESTAMPTZ                   -- the runner's sign of life; if it gets old, another one takes over
);
ALTER TABLE eval_runs ADD COLUMN IF NOT EXISTS owner TEXT NOT NULL DEFAULT 'admin';
CREATE TABLE IF NOT EXISTS eval_results (
    run_id     UUID NOT NULL REFERENCES eval_runs(id) ON DELETE CASCADE,
    example    INTEGER NOT NULL,              -- position in eval_runs.examples
    version    INTEGER NOT NULL,
    model      TEXT NOT NULL,
    passed     BOOLEAN,                       -- NULL: this model gave no answer at all
    why        TEXT NOT NULL DEFAULT '',
    answer     TEXT NOT NULL DEFAULT '',
    latency_ms REAL,
    cost_inr   NUMERIC(14, 6),
    trace_id   UUID,
    PRIMARY KEY (run_id, example, version, model)
);

-- Shadow tests: a candidate model gets copies of a team's real requests, and we compare its answers
-- with the ones that the customers got (see tomato/workers/shadows.py).
CREATE TABLE IF NOT EXISTS shadow_tests (
    id         UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    team_id    UUID NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    model      TEXT NOT NULL,                 -- the candidate, e.g. 'gemini/gemini-3.5-flash-lite'
    percent    INTEGER NOT NULL CHECK (percent BETWEEN 1 AND 100),    -- how many of the team's answers are copied
    wanted     INTEGER NOT NULL CHECK (wanted BETWEEN 1 AND 500),     -- after so many pairs the test ends by itself
    owner      TEXT NOT NULL,                 -- who started it, like teams.owner
    status     TEXT NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'done', 'stopped')),
    why        TEXT NOT NULL DEFAULT '',      -- if the platform had to stop it, e.g. no budget left
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    ended_at   TIMESTAMPTZ
);
-- At most one running test per team. Also the quick way for the gateway to find it.
CREATE UNIQUE INDEX IF NOT EXISTS shadow_tests_running_idx ON shadow_tests (team_id) WHERE status = 'running';

-- One row per pair: what the customer got ("live"), and what the candidate would have said.
CREATE TABLE IF NOT EXISTS shadow_results (
    test_id              UUID NOT NULL REFERENCES shadow_tests(id) ON DELETE CASCADE,
    trace_id             UUID NOT NULL,       -- the customer's request
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    question             TEXT NOT NULL,       -- what the user said last. Personal details are already hidden
    live_model           TEXT NOT NULL,
    live_answer          TEXT NOT NULL,
    live_latency_ms      REAL NOT NULL,
    live_cost_inr        NUMERIC(14, 6) NOT NULL,
    candidate_answer     TEXT NOT NULL,
    candidate_latency_ms REAL,                -- NULL: it gave no answer
    candidate_cost_inr   NUMERIC(14, 6),
    candidate_trace_id   UUID,
    verdict              TEXT NOT NULL CHECK (verdict IN ('same', 'candidate', 'live', 'unclear', 'no_answer')),
    why                  TEXT NOT NULL,
    PRIMARY KEY (test_id, trace_id)           -- filing a pair twice changes nothing
);
