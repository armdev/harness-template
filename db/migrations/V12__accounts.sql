-- accounts: its own role and schema. Password from the Flyway placeholder fed by ACCOUNTS_DB_PASSWORD (compose),
-- the same variable the service uses in its DB_DSN.
DO $$
BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'accounts_svc') THEN
    CREATE ROLE accounts_svc LOGIN PASSWORD '${accounts_db_password}';
  END IF;
END
$$;

CREATE SCHEMA accounts;
GRANT USAGE ON SCHEMA accounts TO accounts_svc;

-- People who can sign in. password_hash is scrypt with a salt per user (never the password).
-- failed_logins / locked_until: a few wrong passwords in a row lock the account for a while.
CREATE TABLE accounts.users (
    name           text        PRIMARY KEY,
    password_hash  text        NOT NULL,
    role           text        NOT NULL CHECK (role IN ('admin', 'member')),
    failed_logins  integer     NOT NULL DEFAULT 0,
    locked_until   timestamptz,
    created_at     timestamptz NOT NULL DEFAULT now()
);
GRANT SELECT, INSERT, UPDATE ON accounts.users TO accounts_svc;
