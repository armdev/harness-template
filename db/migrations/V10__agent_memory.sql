-- agent: its own role and schema. Password from the Flyway placeholder fed by AGENT_DB_PASSWORD (compose),
-- the same variable the service uses in its DB_DSN.
DO $$
BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'agent_svc') THEN
    CREATE ROLE agent_svc LOGIN PASSWORD '${agent_db_password}';
  END IF;
END
$$;

CREATE SCHEMA agent;
GRANT USAGE ON SCHEMA agent TO agent_svc;

-- A conversation with one role: its runs, in order, are the memory the next run reads.
CREATE TABLE agent.conversations (
    id          uuid        PRIMARY KEY,
    role        text        NOT NULL,
    title       text        NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX conversations_role_updated_idx ON agent.conversations (role, updated_at DESC);
GRANT SELECT, INSERT, UPDATE ON agent.conversations TO agent_svc;

-- One request and its answer. A run that proposes a change keeps it in `pending` with status awaiting_approval
-- until a person decides; `decision` then records what was applied (or that it was rejected).
CREATE TABLE agent.runs (
    id               uuid        PRIMARY KEY,
    conversation_id  uuid        NOT NULL REFERENCES agent.conversations (id),
    role             text        NOT NULL,
    input            text        NOT NULL,
    answer           text        NOT NULL,
    steps            jsonb       NOT NULL DEFAULT '[]',
    source           text        NOT NULL CHECK (source IN ('model', 'tools')),
    model            text,
    seconds          numeric(8,1) NOT NULL DEFAULT 0,
    status           text        NOT NULL CHECK (status IN ('done', 'awaiting_approval', 'applying', 'approved',
                                                            'rejected', 'failed')),
    pending          jsonb,
    decision         jsonb,
    created_at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX runs_conversation_idx ON agent.runs (conversation_id, created_at);
GRANT SELECT, INSERT, UPDATE ON agent.runs TO agent_svc;
