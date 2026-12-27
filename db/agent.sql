-- The refund agent's own little world: a pretend shop. It is a separate app, so it has its own tables
-- and never touches the platform's. The agent runs this file at startup.
-- Every chat gets its own copy of the demo orders, so visitors can't use up each other's refunds.
CREATE TABLE IF NOT EXISTS agent_chats (
    id         UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    customer   TEXT NOT NULL,
    messages   JSONB NOT NULL DEFAULT '[]',   -- kept here, so that a visitor can't invent tool results
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- Which instructions does the agent follow in this chat? A prompt of the registry, and a version of it (NULL: the live one).
ALTER TABLE agent_chats ADD COLUMN IF NOT EXISTS prompt  TEXT NOT NULL DEFAULT 'refund-agent';
ALTER TABLE agent_chats ADD COLUMN IF NOT EXISTS version INTEGER;
-- Who has opened it (see control/access.py). Others can read about a chat in the list of requests, and must not write into it.
ALTER TABLE agent_chats ADD COLUMN IF NOT EXISTS owner   TEXT;
CREATE TABLE IF NOT EXISTS agent_orders (
    chat_id      UUID NOT NULL REFERENCES agent_chats(id) ON DELETE CASCADE,
    id           TEXT NOT NULL,
    customer     TEXT NOT NULL,
    restaurant   TEXT NOT NULL,
    items        JSONB NOT NULL,              -- [{"name", "price_inr", "quantity"}]
    delivery_inr INTEGER NOT NULL,
    status       TEXT NOT NULL CHECK (status IN ('on the way', 'delivered', 'cancelled')),
    promised_at  TIMESTAMPTZ NOT NULL,
    delivered_at TIMESTAMPTZ,
    PRIMARY KEY (chat_id, id)
);
CREATE TABLE IF NOT EXISTS agent_refunds (
    chat_id    UUID NOT NULL,
    order_id   TEXT NOT NULL,
    call_id    TEXT NOT NULL,                 -- the same tool call can't pay twice
    amount_inr NUMERIC(10, 2) NOT NULL CHECK (amount_inr > 0),
    reason     TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (chat_id, call_id),
    FOREIGN KEY (chat_id, order_id) REFERENCES agent_orders (chat_id, id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS agent_tickets (    -- handed over to a human
    id         BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    chat_id    UUID NOT NULL REFERENCES agent_chats(id) ON DELETE CASCADE,
    summary    TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
