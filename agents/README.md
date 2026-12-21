# Agents: roles and tools as files

An agent here is a **role** running on one generic executor (`services/agent`). The role says who the agent is,
which tools it may use and how many steps it gets. The tools come from one catalogue served by `services/mcp`.
Both are plain YAML in this folder, so adding an agent or a tool is adding text, not code.

```
agents/
  tools.yaml          the tool catalogue: every call an agent may make
  roles/<name>.yaml   one file per role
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

`make test` checks every shipped role: valid file, tools in the catalogue, examples and a `without_model` plan.

## Add a tool

Add an entry to `tools.yaml` (the header of that file describes every field). A tool is one read-only `GET` to
an internal service; `mcp` re-reads the file when it changes.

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

## Limits of this version

- Tools are read-only: no role can change data.
- A run is one request and one answer; it keeps no memory between runs.
- One generation at a time per service, so runs queue behind each other on a CPU.
