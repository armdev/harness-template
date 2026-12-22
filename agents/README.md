# Agents: roles and tools as files

An agent here is a **role** running on one generic executor (`services/agent`). The role says who the agent is,
which tools it may use and how many steps it gets. The tools come from one catalogue served by `services/mcp`.
Both are plain YAML in this folder, so adding an agent or a tool is adding text, not code.

```
agents/
  tools.yaml          the tool catalogue: every call an agent may make
  roles/<name>.yaml   one file per role
  router.yaml         how a request without a role finds one
  schedules.yaml      roles that run on their own, on a schedule
```

## Add a role

Create `agents/roles/<name>.yaml`. It is live on the next request: no rebuild, no restart.

```yaml
name: release-manager            # must equal the file name; lowercase letters, digits, dashes
title: Release manager           # shown in the portal
description: Checks whether the release is ready.     # one line: what it is for
prompt: |                        # who the agent is and how it should answer
  You prepare the go/no-go for a release. List what blocks it and who owns each item.
tools: [list_tasks, get_plan]    # names from tools.yaml; the role can call nothing else
max_steps: 4                     # optional, 1-12 (default 4): every step is a model call
max_tokens: 700                  # optional, 100-4000: the most tokens per model reply
allow_writes: false              # optional: true lets the role propose tools that change data (you approve each)
route: [release, go/no-go]       # optional: words or phrases that send a request to this role (the router)
temperature: 0.2                 # optional
examples:                        # optional: shown as one-click requests
  - Is release 5.4 ready?
without_model:                   # optional: the calls made when no model answers; their results are the answer
  - {tool: list_tasks, arguments: {q: "{input}", limit: 10}}
```

In `without_model` arguments, `{input}` is the user's request and `{last_word}` its last word.

Check it: `curl -s localhost:8080/api/agents` lists the role. A file that cannot be used appears under `problems`
with the reason, and the other roles keep working. A tool name that is not in the catalogue appears under the
role's `missing_tools`, and running that role answers 409. Then run it:

```bash
curl -sN localhost:8080/api/agents/release-manager/run -H 'content-type: application/json' \
     -d '{"input": "Is release 5.4 ready?"}'
```

`make test` checks every shipped role: valid file, tools in the catalogue, examples, a `without_model` plan, and
`allow_writes: true` wherever a tool changes data.

## Add a tool

Add an entry to `tools.yaml` (the header of that file describes every field). A tool is one request to an
internal service, normally a read-only `GET`; `mcp` re-reads the file when it changes.

```yaml
  - name: list_notifications
    description: Notifications recorded for an author's posts, newest first.
    service: notify              # must be a service mcp may call (see below)
    path: /outbox
    arguments:
      author: {type: string, required: true, pattern: "^[A-Za-z0-9._-]{1,64}$"}
      limit: {type: integer, minimum: 1, maximum: 20, default: 10}
    result: {list: notifications, fields: [post_id, created_at], limit: 20}
```

Arguments are checked before the call: unknown names, wrong types, values outside the pattern or range are
refused with a message the model can act on. Keep `result` small: every token of a tool result is read by the
model, and on a CPU that is where the time goes.

A tool on a **service mcp does not call yet** is a new edge in the call graph, so it is a code change
(`harness/skills/new-service/SKILL.md`, step 4): add the service to `SERVICES` in `services/mcp/app.py`,
`<SERVICE>_URL` to mcp in `docker-compose.yml`, and `mcp` to that service's `TRUSTED_CALLERS`.

## Tools that change data

A tool may change data. It then says so, and it is never executed by the model:

```yaml
  - name: set_task_status
    description: Change the status of a task. Changes data - a person approves it first.
    service: planner
    method: POST                 # a writing tool is a POST ...
    writes: true                 # ... marked as writing
    path: /tasks/{key}/status
    body: [status]               # these arguments are sent as the JSON body
    arguments:
      key: {type: string, required: true, pattern: "^[A-Z][A-Z0-9]{1,9}-[0-9]{1,6}$"}
      status: {type: string, required: true, enum: [todo, in_progress, review, done]}
```

- Only a role with `allow_writes: true` may list it; otherwise the role shows `unallowed_writes` and does not run.
- When the model calls it, the arguments are checked and the run **ends with a proposal** (`pending`). Nothing
  has changed.
- A person decides: `POST /api/agents/runs/{run_id}/decision {"approve": true}` makes the call once;
  `false` drops it. A second decision answers 409.

The model reads posts and task texts that anyone can write, so it can be talked into things. That is why it may
propose a change but a person makes it.

## Memory

Every run is stored. `done` (or the JSON answer) carries `run_id` and `conversation_id`; send that
`conversation_id` with the next request and the role sees the last four turns of the conversation, including
whether a proposed change was approved. A conversation belongs to one role.

## Pipeline prompts

Chat and the planner's re-plan are fixed pipelines in their own services: their steps are code, because they
must stay fast and predictable. Their **wording** is here, as roles of `kind: pipeline`:

```yaml
name: chat
kind: pipeline                   # a prompt only: no tools, not run or routed as an agent
title: Chat
description: The prompt of the Chat page.
prompt: |
  You are the assistant of a knowledge base of short posts. ...
```

Edit `roles/chat.yaml` or `roles/replan.yaml` and the next answer uses the new wording. The data (the posts, the
tasks) and any answer format the code parses stay in the service. `GET /api/agents` lists them under `pipelines`.

All of them use one model through the agent service, one generation at a time (`GET /api/agents/model` shows the
model and how many are waiting).

## The router

`POST /api/agents/run` takes a request without a role and picks one, cheapest way first:

1. the role of the conversation, when the request continues one;
2. the role whose `route` words match the request most (whole words or phrases; a tie decides nothing);
3. one short question to the model, when `ask_model: true` in `router.yaml` and a model answers;
4. the `default` role of `router.yaml`.

The first event of the run is `route`: the role and how it was picked (`by`: `conversation`, `keywords`, `model`
or `default`). Keywords cost no model call, so give each role a few distinctive `route` words.

## Schedules

`schedules.yaml` lists roles that run on their own. The file is re-read when it changes.

```yaml
schedules:
  - name: morning-overload
    role: team-lead
    input: Who is overloaded this week and what should we move?
    daily: "08:30"               # once a day at or after this time (UTC)
    weekdays: true               # optional: Monday to Friday only
  - name: incident-watch
    role: incident-commander
    input: What are the open blockers and what do we know that helps?
    every: 4h                    # or an interval: <number>m, h or d, at least 5m
    enabled: false               # optional: listed and runnable by hand, never on its own
```

- Each run is a new stored conversation (`origin: schedule:<name>`), shown in the portal under Agents > Scheduled.
- A scheduled run is **read-only**: it cannot propose changes, because nobody is there to approve them.
- The last run is kept in the database and each firing is claimed there first, so a restart neither repeats a run
  nor loses one. A daily run missed while the service was down runs when it is back, unless more than 12 hours late.
- `POST /api/agents/schedules/<name>/run` runs one now. `AGENT_SCHEDULER=false` in `.env` stops automatic runs.

## Limits of this version

- A conversation is private only when its owner was signed in. One started without signing in can be read, and
  its pending change decided, by anyone who can reach the API. Set `AUTH_REQUIRED=true` to rule that out
  (`docs/en/10-accounts.md`).
- A run proposes at most one change, and the run ends there; ask again to continue.
- The router picks one role per request; it does not chain roles.
- Schedule times are UTC, and a result is stored, not sent anywhere (no e-mail or chat message).
- One generation at a time per service, so runs queue behind each other on a CPU.
