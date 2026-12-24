# AGENTS.md — air-harness

You are working in a Python microservice system run by one `docker-compose.yml`. The compose file is the
architecture: services, their identities, who may call whom, and which database role each one uses.

```
browser ──HTTP──> web (rag-web portal) ──signed──┐
client ──HTTP──> gateway <───────────────────────┘ ──signed──> content ──Kafka: content.post.created──┬──> search
                    ├─────signed──────────────────────────────────────────────┼──> search
                    ├─────signed──────────────────────────────────────────────┼──> notify
                    ├─────signed──────────────────────────────────────────────└──> graph
                    ├─signed─> chat ──signed──> search, graph, content (retrieval); ──signed──> agent (the model)
                    ├─signed─> planner (employees, tasks, meetings; week plans); ──signed──> agent (the model)
                    ├─signed─> accounts (users, passwords; issues tokens the gateway checks by public key)
                    └─signed─> agent (roles: agents/roles/*.yaml) ──> LLM (OpenAI-compatible; the ONLY service that
                               calls it); ──signed──> mcp (tools: agents/tools.yaml)
                                                        mcp ──signed──> search, content, graph, planner (reads; a write
                                                        only after a person approved it)
        content, search, notify, planner, agent, accounts ─ postgres: one role and schema each (content_svc/content, search_svc/search,
                                  notify_svc/notify, planner_svc/planner, agent_svc/agent, accounts_svc/accounts)
        graph ─ neo4j: (:Author)-[:WROTE]->(:Post)-[:TAGGED]->(:Tag); its schema in db/graph (graph-init)
```

## Structure you must preserve
- One service per directory under `services/`; shared code only in `libs/common`.
- A language model is an external endpoint, called only through `common.llm` (never a raw HTTP client in a service),
  and only by the `agent` service. Every other service uses `common.llm.AgentModel` (AGENT_URL/model), so all
  generations wait in one queue. The wording of a fixed pipeline is a `kind: pipeline` role file, not code.
- An agent is a role file (`agents/roles/<name>.yaml`) on the generic executor in `services/agent`; a tool is an
  entry in `agents/tools.yaml` served by `services/mcp`. A new agent or tool is a file change, not a new service.
  A tool that changes data is marked `writes: true`; the model only proposes such a call and a person approves it
  (`POST /api/agents/runs/{id}/decision`). Never make a writing tool callable without that approval.
  Routing is `route` words in the role file plus `agents/router.yaml`; background runs are `agents/schedules.yaml`
  (read-only, claimed in the database so they fire once).
- Service-to-service calls are signed (Ed25519, `common.service_auth`). A callee accepts only the callers
  listed in its `TRUSTED_CALLERS`. New call = `SignedClient` + callee's `TRUSTED_CALLERS` + key in `service-keys`.
- A person is recognised only at the gateway (a token signed by `accounts`, `common.identity`). Downstream the
  user travels as `X-User`, set by `SignedClient` and covered by the request signature; read it with
  `identity.user_of(request)` after `require_caller()`. Never trust a user header from anywhere else.
- Each service has its own database role (`<name>_svc`) and schema. Schema changes go only into `db/migrations`
  (Flyway); a committed migration is never edited. The graph store's constraints go only into `db/graph/*.cypher`.
- Kafka topics are created by `kafka-init`; auto-create is off. New topic = new entry there.
- The `contract/` suite is the specification of the public API. Change it only when the task asks for new behaviour.
- Persistent data lives under `DATA_DIR`, never inside the repository.
- Configuration is an env var with a default in compose: `${NAME:-default}` plus a one-line comment, and an
  entry in `.env.example`.

## Skills (follow the one that matches your task)
| Task | Skill |
|---|---|
| new deployable, or a new caller → callee edge | `harness/skills/new-service/SKILL.md` |
| new or changed endpoint | `harness/skills/new-endpoint/SKILL.md` |
| schema change, new role | `harness/skills/db-migration/SKILL.md` |
| new event / producer / consumer | `harness/skills/new-topic/SKILL.md` |
| new agent role, or a new tool for agents | `agents/README.md` |
| a sensor failed, or before you say "done" | `harness/skills/harness-report/SKILL.md` |
| change the harness itself (only when asked) | `harness/skills/harness-steer/SKILL.md` |

## How you get feedback
1. After each change: `make harness-fast` (static sensors, no network, < 1 min; plus an advisory review).
2. Read `.harness/report.md`. Fix **blocking failures** first; each one says how to fix and how to re-run it alone.
3. **Blind sensors** in the report are harness problems, not your code: report them, do not work around them.
4. Before you declare a task done, with the stack up (`make up`): `make harness-integration` (unit + contract).

## Commands
`make up` (everything: services, Prometheus, local model, console; then URLs) · `make up-core` (services only) ·
`make urls` · `make console` · `make guide` · `make down` · `make ps` · `make logs s=<service>` · `make test` · `make contract` · `make eval` ·
`make harness-fast` · `make harness-one s=<sensor>` · `make help` for the rest.

## What reviewers check
`harness/review/RUBRIC.md` — read it before writing; the review agent applies the same rubric to your diff.

## Never
Edit `harness.yaml`, `harness/sensors/`, fixtures, `RUBRIC.md` or existing contract tests to make a sensor pass;
add `sleep`, broad `except`, `noqa` or `nosemgrep` to silence one; write data into the repository.
