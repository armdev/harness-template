# 9. Agents: roles that work with tools

An agent is a **role** running on one generic executor. A role is a YAML file: who the agent is, which tools it
may use, how many steps it gets. The tools are a catalogue, also a YAML file, served over JSON-RPC in the shape of
the Model Context Protocol (MCP). Adding an agent is adding a file; nothing is rebuilt or restarted.

```mermaid
flowchart LR
    client([Portal / API client]) --> gw[gateway]
    gw -->|signed · streamed| agent[agent<br/>roles · step loop]
    agent -.->|OpenAI-compatible| llm[(LLM)]
    agent -->|JSON-RPC tools/list · tools/call| mcp[mcp<br/>tool catalogue]
    mcp -->|signed GET| search & content & graph & planner
    roles[/agents/roles/*.yaml/] -.-> agent
    tools[/agents/tools.yaml/] -.-> mcp
```

## Try it

```bash
./app.sh up --llm && ./app.sh seed bank && ./app.sh seed planner
open http://localhost:8081/#/agents
curl -s localhost:8080/api/agents | jq '.roles[] | {name, tools}'
curl -sN localhost:8080/api/agents/team-lead/run -H 'content-type: application/json' \
     -d '{"input": "Who is overloaded this week and what should we move?"}'
```

## The roles that ship

| Role | What it does | Tools |
|---|---|---|
| `researcher` | answers questions from the knowledge posts, citing `[#id]` | `search_posts`, `get_post`, `related_posts`, `tag_overview` |
| `team-lead` | who is overloaded, what is urgent or overdue, what to move | `list_employees`, `list_tasks`, `get_plan` |
| `standup` | one person's stand-up note: today, next, blockers | `list_employees`, `get_plan`, `list_tasks`, `list_meetings` |
| `incident-commander` | open blockers plus what the knowledge posts say that helps | `list_tasks`, `search_posts`, `get_post`, `get_plan` |
| `task-desk` | changes one task on request (status or owner); you approve the change | `list_tasks`, `list_employees`, `set_task_status`, `reassign_task` |

`team-lead` may also propose `reassign_task` and `set_task_status`.

How to add a role or a tool, with every field: [`agents/README.md`](../../agents/README.md).

## How a run works

1. The executor builds the prompt: the role's prompt, the protocol, and one line per tool the role may use.
2. The model replies with one JSON object: `{"tool": "...", "arguments": {...}}` or `{"answer": "..."}`. This is
   plain JSON in text, so it works with any chat endpoint and needs no function-calling API.
3. A tool call goes to `mcp`, which checks the arguments, makes one signed `GET` to the service that owns the data
   and cuts the answer down to the fields the catalogue keeps. The result goes back to the model.
4. This repeats until the model answers or the role's `max_steps` are used; then the model is asked once more for
   an answer from what it has.

What keeps a run inside its role:

- A tool outside the role's list is not called; the model is told which tools it has.
- A repeated call (same tool, same arguments) is not made again.
- Arguments are validated against the catalogue: unknown names, wrong types and values outside the pattern or
  range are refused. A value placed in a path is percent-encoded, so an argument cannot reach another endpoint.
- A tool that changes data is never executed by the model (see below).
- `mcp` accepts calls only from `agent`, and the services accept `mcp` by name (`TRUSTED_CALLERS`).

**Without a model** (none configured, or it does not answer) a run makes the role's `without_model` tool calls
and returns their results as the answer, with `source: "tools"`.

## Memory

Every run is stored in Postgres (schema `agent`, role `agent_svc`, migration `V10__agent_memory.sql`). A run's
`done` event carries `run_id` and `conversation_id`. Send that `conversation_id` with the next request and the
role gets the last four turns as history (answers cut to 800 characters), including whether a proposed change was
approved or rejected. A conversation belongs to one role.

## Changes need your approval

Two tools change data: `set_task_status` and `reassign_task`. A role may use them only with `allow_writes: true`.

1. The model calls the tool. The executor checks the arguments with `mcp` (`tools/check`) and does **not** make
   the call. The run ends with an `approval` event and `pending: {tool, arguments}`; the run is stored as
   `awaiting_approval`.
2. A person decides with `POST /api/agents/runs/{run_id}/decision`. With `{"approve": true}` the agent makes the
   call through `mcp` with a confirmation and stores the result; with `false` nothing happens.
3. A run is decided once (one guarded `UPDATE`), so a change cannot be applied twice; a second decision gets 409.

`mcp` enforces this too: it refuses a writing tool without the confirmation. The reason for the rule: the model
reads posts and task texts that anyone can write, so it can be talked into things. It may propose; a person acts.

## One path to the model

The agent service is the only one that talks to the language model. Chat and the planner's re-plan keep their
fixed pipelines (search → graph → answer; rules → model → rules), but reach the model through the agent service:

```mermaid
flowchart LR
    chat[chat<br/>fixed RAG pipeline] -->|"signed · POST /model/chat/completions"| agent
    planner[planner<br/>rules + re-plan] -->|"signed"| agent
    roles[agent roles<br/>step loop] --> agent[agent<br/>one queue · one model client]
    agent -.->|OpenAI-compatible| llm[(LLM)]
```

- **One queue.** An agent's step, a chat answer and a re-plan take the same lock, so on a CPU they run one after
  the other instead of slowing each other down. `GET /api/agents/model` shows the model and how many wait.
- **One place for the model's settings** (`CHAT_LLM_URL`, `CHAT_MODEL`, `CHAT_THINK`): the agent service.
- **Prompts are files.** The wording of Chat and of the re-plan are roles of `kind: pipeline`
  (`agents/roles/chat.yaml`, `replan.yaml`). The agent service puts the role's prompt in front of the system
  message the pipeline sends (the posts; the answer format). They are listed under `pipelines`, and are not run
  or routed as agents.
- **Keep-alives.** While a generation waits for its turn, the agent sends a comment line every 3 s and Chat
  passes it on, so a long wait does not cut the stream.
- **Nobody reading, no generation.** When the reader of a chat answer goes away (a closed tab), the gateway
  closes its stream to Chat, Chat ends the answer and tells the agent (`POST /model/cancel`), and the generation
  gives up its place in the queue or stops at the next piece of text: within a few seconds, not at the end of
  the answer. Agent runs and re-plans are not cancelled this way: their results are stored and reused.
- **Retries.** A model that answers 429 or 5xx (busy, still loading) is tried twice more, after 1 s and 3 s.

The endpoint is the OpenAI streaming format (`common.llm.AgentModel` is its client), signed like every call
between services. If the agent service is down, Chat lists the posts it found and the planner returns the rules'
plan, as they do without a model.

## The router

`POST /api/agents/run` takes a request without a role. The router (`services/agent/router.py`) picks the role,
cheapest way first: the conversation's own role; then the role whose `route` keywords match most (no model call);
then one short question to the model (`ask_model` in `agents/router.yaml`); then the `default` role. The run's
first event is `route` with the role and how it was picked.

## Scheduled agents

`agents/schedules.yaml` lists roles that run on their own: `daily: "08:30"` (UTC, optionally weekdays only) or
`every: 4h`. A background thread in the agent service checks every 30 s and runs what is due.

- Each firing is claimed in the database first (`agent.schedules`, migration `V11__agent_schedules.sql`), so it
  runs once across restarts; a daily run missed while the service was down is caught up within 12 hours.
- The result is a stored conversation with `origin: schedule:<name>`, listed in the portal under Scheduled.
- A scheduled run is read-only: it cannot propose changes, because nobody is there to approve them.
- `AGENT_SCHEDULER=false` stops automatic runs; `POST /api/agents/schedules/{name}/run` runs one by hand.

Two schedules ship: `morning-overload` (team-lead, weekdays 08:30 UTC) and `incident-watch` (every 4 h, off by default).

## API (gateway)

| Method and path | What it does |
|---|---|
| `GET /api/agents` | the roles (`name`, `title`, `description`, `tools`, `max_steps`, `examples`, `missing_tools`), `pipelines` (prompts of fixed pipelines), `problems` (role files that could not be used, with the reason), and the `model` |
| `GET /api/agents/model` | the model behind chat, planner and agents: `name`, `configured`, `reachable`, `think`, `waiting` |
| `GET /api/agents/tools` | the tool catalogue: `name`, `description`, `inputSchema` (JSON schema of the arguments) |
| `POST /api/agents/{role}/run` | body `{"input": "...", "stream": true, "conversation_id": "<optional>"}`. Streams server-sent events; with `"stream": false` returns one JSON object `{role, answer, steps, source, model, seconds, run_id, conversation_id, pending?}` |
| `POST /api/agents/run` | the same, but the router picks the role; first event `route` `{role, by, keywords?}` (also in the JSON answer) |
| `GET /api/agents/schedules` | the schedules: `name`, `role`, `input`, `when`, `enabled`, `last_run_at`, `last_status`, `last_conversation_id`, `next_run_at`; `problems`; `running` |
| `POST /api/agents/schedules/{name}/run` | run a schedule now; answers when finished with `{schedule, role, status, answer, steps, run_id, conversation_id}` |
| `GET /api/agents/conversations?role=&scheduled=&limit=` | recent conversations, newest first, with the number of runs and `origin`; `scheduled=true` only those a schedule started |
| `GET /api/agents/conversations/{id}` | a conversation with its runs, oldest first (`input`, `answer`, `steps`, `status`, `pending`, `decision`) |
| `POST /api/agents/runs/{run_id}/decision` | `{"approve": true}` applies the proposed change once and returns its `result`; `false` rejects it. 409 when the run has nothing waiting |

Events of a streamed run, in order:

| Event | Data |
|---|---|
| `step` | `{n, of}`: a model call starts |
| `tool` | `{n, name, arguments}`: the tool the model chose |
| `result` | `{n, name, ok, text}`: what the tool returned (cut to 1500 characters) |
| `approval` | `{n, name, arguments}`: a change the role proposes; nothing is changed yet |
| `answer` | `{text}` |
| `done` | `{role, steps, tools, source, model, seconds, run_id, conversation_id, note?, pending?}`; `source` is `model` or `tools` |

A comment line (`: keep-alive`) is sent every 10 s while the model works, so proxies on the way do not time out.

## On a CPU

The agent uses the chat's model settings (`CHAT_LLM_URL`, `CHAT_MODEL`, `CHAT_THINK`) and the same measures as
the planner ([Planner: on a CPU](08-planner.md#on-a-cpu-tuned-for-linux-with-64-gb-of-ram)):

- no reasoning tokens and JSON replies;
- one generation at a time in the service;
- tool results cut to the catalogue's fields, and to 3000 characters, before the model reads them;
- a per-role cap on steps (`max_steps`) and on reply length (`max_tokens`).

Every step is a model call, so a run takes about `steps × one answer`. Keep `max_steps` low and tool results small.

## Where it lives

| Part | Files |
|---|---|
| roles and tools | `agents/roles/*.yaml`, `agents/tools.yaml`, `agents/router.yaml`, `agents/schedules.yaml`, `agents/README.md` |
| executor | `services/agent/app.py` (API, streaming, scheduler thread), `executor.py` (the step loop, pure), `roles.py` (role files), `router.py` (picking a role), `schedules.py` (when a schedule is due), `store.py` (conversations, runs, schedule state) |
| tools | `services/mcp/app.py` (JSON-RPC), `registry.py` (catalogue, argument checks, result shaping, pure) |
| tests | `services/agent/tests`, `services/mcp/tests` (unit, `make test`), `contract/test_agents.py`, `contract/test_agents_memory.py`, `contract/test_agents_router.py` (API) |
| wiring | compose `agent` (trusts `gateway`) and `mcp` (trusts `agent`); `mcp` is a trusted caller of search, content, graph and planner; gateway routes `/api/agents*`; Prometheus jobs and alerts |
| portal | `services/web/static/app.js`: `pageAgents` (roles, run with live steps, answer) |

Privacy: a conversation started by a signed-in person is private to them and administrators, including the
decision on a change it proposed; one started without signing in is open to everyone ([Accounts](10-accounts.md)).

Not in this version: chaining several roles for one request, and delivery of a scheduled result anywhere
but the portal. Chat and the planner's re-plan keep their fixed steps on purpose (one model call, predictable); only their model
access and wording moved to the agent service.

Back to the [documentation index](../README.md) · previous: [Planner](08-planner.md) · next: [Accounts](10-accounts.md)
