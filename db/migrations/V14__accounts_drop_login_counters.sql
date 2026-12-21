-- Failed logins are now counted in the accounts service's memory, per name as typed and whether or not the user
-- exists (so a refusal does not reveal who has an account). The per-user counters are no longer used.
ALTER TABLE accounts.users DROP COLUMN failed_logins, DROP COLUMN locked_until;
