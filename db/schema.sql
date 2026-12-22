-- Tomato AI Platform: control-plane database schema.
-- Every statement uses IF NOT EXISTS, so running this file twice is safe.
-- The services run it at startup (see tomato/db.py).

CREATE EXTENSION IF NOT EXISTS vector;     -- pgvector, used later by the semantic cache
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
    -- Topics this team's requests may not talk about (guardrail, filled in later).
    blocked_topics  TEXT[] NOT NULL DEFAULT '{}',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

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
