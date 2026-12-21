-- Scheduled agents: where a conversation came from, and when each schedule last ran.

-- NULL = a person started it; otherwise 'schedule:<name>' or 'router' (the router picked the role).
ALTER TABLE agent.conversations ADD COLUMN origin text;
CREATE INDEX conversations_origin_idx ON agent.conversations (origin, updated_at DESC) WHERE origin IS NOT NULL;

-- One row per schedule that has run. `last_run_at` is the claim: a run starts only by moving it forward, so a
-- schedule fires once per due time however many instances or restarts there are.
CREATE TABLE agent.schedules (
    name                  text        PRIMARY KEY,
    last_run_at           timestamptz NOT NULL,
    last_status           text        NOT NULL DEFAULT 'running',
    last_run_id           uuid,
    last_conversation_id  uuid
);
GRANT SELECT, INSERT, UPDATE ON agent.schedules TO agent_svc;
