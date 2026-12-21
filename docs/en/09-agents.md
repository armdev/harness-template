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
- Tools are read-only in this version.
- `mcp` accepts calls only from `agent`, and the services accept `mcp` by name (`TRUSTED_CALLERS`).

**Without a model** (none configured, or it does not answer) a run makes the role's `without_model` tool calls
and returns their results as the answer, with `source: "tools"`.

## API (gateway)

| Method and path | What it does |
|---|---|
| `GET /api/agents` | the roles (`name`, `title`, `description`, `tools`, `max_steps`, `examples`, `missing_tools`), `problems` (role files that could not be used, with the reason), and the `model` |
| `GET /api/agents/tools` | the tool catalogue: `name`, `description`, `inputSchema` (JSON schema of the arguments) |
| `POST /api/agents/{role}/run` | body `{"input": "...", "stream": true}`. Streams server-sent events; with `"stream": false` returns one JSON object `{role, answer, steps, source, model, seconds}` |

Events of a streamed run, in order:

| Event | Data |
|---|---|
| `step` | `{n, of}`: a model call starts |
| `tool` | `{n, name, arguments}`: the tool the model chose |
| `result` | `{n, name, ok, text}`: what the tool returned (cut to 1500 characters) |
| `answer` | `{text}` |
| `done` | `{role, steps, tools, source, model, seconds, note?}`; `source` is `model` or `tools` |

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
| roles and tools | `agents/roles/*.yaml`, `agents/tools.yaml`, `agents/README.md` |
| executor | `services/agent/app.py` (API, streaming), `executor.py` (the step loop, pure), `roles.py` (role files) |
| tools | `services/mcp/app.py` (JSON-RPC), `registry.py` (catalogue, argument checks, result shaping, pure) |
| tests | `services/agent/tests`, `services/mcp/tests` (unit, `make test`), `contract/test_agents.py` (API) |
| wiring | compose `agent` (trusts `gateway`) and `mcp` (trusts `agent`); `mcp` is a trusted caller of search, content, graph and planner; gateway routes `/api/agents*`; Prometheus jobs and alerts |
| portal | `services/web/static/app.js`: `pageAgents` (roles, run with live steps, answer) |

Not in this version: tools that change data, memory between runs, a router that picks the role, background
agents. Chat and the planner's re-plan still run on their own fixed pipelines.

Back to the [documentation index](../README.md) · previous: [Planner](08-planner.md)
