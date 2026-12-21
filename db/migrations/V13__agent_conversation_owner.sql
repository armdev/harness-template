-- A conversation started by a signed-in person belongs to them: only they (and admins) can read it, continue it
-- or decide a change it proposed. NULL = started without signing in (or by a schedule): open to everyone.
ALTER TABLE agent.conversations ADD COLUMN owner text;
CREATE INDEX conversations_owner_idx ON agent.conversations (owner, updated_at DESC) WHERE owner IS NOT NULL;
