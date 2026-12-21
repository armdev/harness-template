# 10. Accounts: signing in and what it protects

People sign in with a user name and password and get a token. The gateway recognises the person on every request,
and a signed-in person's agent conversations are private.

```mermaid
flowchart LR
    client([Portal / API client]) -->|"POST /api/auth/login"| gw[gateway]
    gw -->|signed| accounts[accounts<br/>users · passwords · tokens]
    accounts -->|"token, signed with accounts' key"| gw --> client
    client -->|"Authorization: Bearer token"| gw
    gw -.->|"checks the token with accounts' public key"| gw
    gw -->|"signed call + X-User (covered by the signature)"| agent[agent<br/>owner of a conversation]
```

## Two modes

| | `AUTH_REQUIRED=false` (default) | `AUTH_REQUIRED=true` |
|---|---|---|
| Calls without a token | work, as before | 401 on every `/api` path except `/api/auth/login` and `/api/auth/me` |
| Agent conversations started without signing in | open to everyone | cannot happen |
| Agent conversations of a signed-in person | private to them and to administrators | the same |
| Docs, health and metrics pages | open | open |

The default keeps development, the seed tool, the contract suite and existing clients working unchanged. Set
`AUTH_REQUIRED=true` in `.env` before anyone else can reach the application, and change `ADMIN_PASSWORD`.
A token that is sent but not valid (expired, altered, wrong format) is refused with 401 in both modes; it is
never silently ignored.

## Try it

```bash
API=http://localhost:8080/api
TOKEN=$(curl -s -X POST $API/auth/login -H 'content-type: application/json' \
        -d '{"username": "admin", "password": "admin-dev"}' | jq -r .token)
curl -s $API/auth/me -H "authorization: Bearer $TOKEN"                    # who am I
curl -s -X POST $API/users -H "authorization: Bearer $TOKEN" -H 'content-type: application/json' \
     -d '{"name": "anna", "password": "a long password"}'                 # administrators add users
```

In the portal: **Sign in** at the top right. Administrators add users on the same page.

## What signing in protects

- A conversation with an agent started by a signed-in person belongs to them (`owner`). Only the owner and
  administrators can read it, continue it, or approve or reject a change it proposed. For anyone else it does
  not exist (404), and it is left out of their conversation lists.
- A conversation started without signing in, or by a schedule, has no owner and is open to everyone.
- Managing users is for administrators (403 for members, 401 without signing in).

Posts, search, the knowledge graph and the planner have no per-person data yet: in open mode they are public, in
required mode any signed-in person may use them.

## How it works

- **Passwords** are stored as scrypt hashes with a salt per user. A wrong user name and a wrong password get the
  same answer and take the same time. Five wrong passwords for a name within five minutes refuse that name for
  five minutes (429), whether or not it exists, so the refusal does not reveal who has an account.
- **The first administrator** is created at the first start from `ADMIN_USER` / `ADMIN_PASSWORD`, when there are
  no users at all. Changing those variables later does not change an existing account.
- **Tokens** are signed by the accounts service with its own Ed25519 service key. The gateway checks them with
  the public half (`KEYS_DIR/public/accounts.pem`), so a request needs no call to accounts and no shared secret.
  A token lasts `TOKEN_TTL_HOURS` (8) and cannot be revoked earlier.
- **Between services** the user travels as `X-User` and `X-User-Role`. `SignedClient` adds them from a context
  variable the gateway sets, and they are part of what the request signature covers. A callee that trusts the
  gateway can therefore trust the user it names; headers a client sends itself are dropped.
- The portal keeps the token in the browser's local storage and sends it with every call.

## API (gateway)

| Method and path | What it does |
|---|---|
| `POST /api/auth/login` | `{username, password}` → `{token, expires_at, user}`; 401 wrong name or password; 429 locked |
| `GET /api/auth/me` | `{user: {name, role} \| null, auth_required}`; always open |
| `POST /api/auth/password` | `{current, new}`: change my password (8–200 characters) |
| `GET /api/users` | the users (administrators only) |
| `POST /api/users` | `{name, password, role}`: add a `member` or an `admin` (administrators only); 409 when the name exists |

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `AUTH_REQUIRED` | `false` | `true`: every `/api` call needs a signed-in user |
| `ADMIN_USER`, `ADMIN_PASSWORD` | `admin`, `admin-dev` | the first administrator; **change the password outside development** |
| `TOKEN_TTL_HOURS` | `8` | how long a sign-in lasts |
| `ACCOUNTS_DB_PASSWORD` | `accounts-dev` | password of the database role `accounts_svc` |

With `AUTH_REQUIRED=true`, `./app.sh` (smoke test) and `./app.sh seed` sign in as the administrator from `.env`.
The contract suite specifies the open mode and is meant to run against it.

## Where it lives

| Part | Files |
|---|---|
| service | `services/accounts/app.py` (login, users), `passwords.py` (scrypt, pure), `throttle.py` (guess limiting, pure) |
| tokens and the user between services | `libs/common/common/identity.py`, `service_auth.py` (the user is signed with the path) |
| gateway | `services/gateway/app.py` (`authenticate`, `/api/auth/*`, `/api/users`), `auth.py` (who needs a login, pure) |
| ownership | `services/agent/app.py` (`visible`), `store.py`; migrations `V12__accounts.sql`, `V13__agent_conversation_owner.sql`, `V14__accounts_drop_login_counters.sql` |
| tests | `libs/common/tests/test_identity.py`, `services/accounts/tests`, `services/gateway/tests` (unit), `contract/test_accounts.py` (API) |

## Limits of this version

- No self-registration, no password reset by e-mail, no single sign-on: an administrator adds users.
- A user cannot be disabled or deleted through the API yet, and a token stays valid until it expires.
- Two roles only: `admin` and `member`. There are no per-team permissions.
- Someone who knows a user name can keep it locked by guessing passwords (true of any lockout). The count is kept
  in memory, so a restart of `accounts` clears it.
- The token is in the browser's local storage, so a script injected into the page could read it.

Back to the [documentation index](../README.md) · previous: [Agents](09-agents.md)
