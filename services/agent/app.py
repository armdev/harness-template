"""agent: runs a role. One generic executor (executor.py) for every role in agents/roles/*.yaml; the tools come
from the mcp service, the model from an OpenAI-compatible endpoint through common.llm.

  GET  /roles                 the roles, each with its tools and examples; files that cannot be used are `problems`
  GET  /tools                 the tool catalogue (from mcp)
  POST /roles/{name}/run      {"input": "...", "stream": true, "conversation_id": "<uuid, optional>"}
       stream (default): server-sent events step / tool / result / approval / answer / done (see executor.py),
       with a comment line every 10 s while the model works, so nothing on the way times out;
       "stream": false: one JSON object {role, answer, steps: [...], source, model, seconds, ...}.
  GET  /conversations         recent conversations (one role's, or all)
  GET  /conversations/{id}    a conversation with its runs, oldest first
  POST /runs/{id}/decision    {"approve": true | false}: apply or drop the change a run proposed
  POST /run                   like /roles/{name}/run, but the router picks the role (router.py): first event `route`
  GET  /schedules             the scheduled agents (agents/schedules.yaml) with their last and next run
  POST /schedules/{name}/run  run a schedule now

  GET  /model/status          the model: name, configured, reachable, reasoning on or off, generations waiting
  POST /model/cancel          give up a generation by the id its caller gave it
  POST /model/chat/completions   the model for other services (Chat, the planner), in the OpenAI streaming format;
                                 `role` names a pipeline role whose prompt goes in front of the system message

This service is the only one that talks to the model. Every generation (an agent's step, a chat answer, a
re-plan) takes the same lock, so on a CPU they run one after the other instead of slowing each other down.

Scheduler: a background thread runs the schedules that are due (schedules.py). Each firing is claimed in the
database first, so it happens once across restarts; its result is a stored conversation. Scheduled runs cannot
propose changes: nobody is there to approve them.

Memory: every run is stored (store.py). A run with `conversation_id` continues that conversation: the model gets
its last turns as history. A conversation started by a signed-in person (named by the gateway, common.identity)
is theirs: only they and administrators can read it, continue it or decide its changes; others get 404.
Writes: a tool that changes data is never called by the model. The run ends with the
proposed call (`pending`), and only POST /runs/{id}/decision with approve=true makes it, once.

Built for a model on a CPU: one generation at a time, no reasoning tokens (AGENT_THINK=false), JSON replies, tool
results cut before the model sees them. Without a reachable model a run still answers: with what the role's
`without_model` tool calls returned.
"""
from __future__ import annotations

import json
import logging
import os
import queue
import threading
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path as FilePath
from time import monotonic

import httpx
import psycopg
import yaml
from fastapi import Depends, HTTPException, Path, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from pydantic import UUID4, BaseModel, Field

import executor
import roles
import router
import schedules
import store
from common import identity
from common.llm import ChatModel, ModelUnavailable, ThinkFilter
from common.service_auth import SignedClient, require_caller
from common.telemetry import create_app

log = logging.getLogger(__name__)
ROLES_DIR = FilePath(os.environ.get("ROLES_DIR", "/agents/roles"))
ROUTER_FILE, SCHEDULES_FILE = ROLES_DIR.parent / "router.yaml", ROLES_DIR.parent / "schedules.yaml"
SCHEDULER_ON = os.environ.get("AGENT_SCHEDULER", "true").lower() == "true"
TICK = 30.0                              # seconds between looks at the schedules
stopping = threading.Event()
model = ChatModel(os.environ.get("AGENT_LLM_URL", ""), os.environ.get("AGENT_MODEL", "qwen3:8b"),
                  api_key=os.environ.get("AGENT_LLM_API_KEY", "not-needed"), timeout=600.0,
                  think=os.environ.get("AGENT_THINK", "false").lower() == "true")
pool = ConnectionPool(os.environ.get("DB_DSN", ""), open=False, kwargs={"row_factory": dict_row})
one_at_a_time = threading.Lock()         # generations do not share the cores: every model call takes this
waiting = {"n": 0}                       # generations waiting for or holding the lock
probe: dict = {"at": -1e9, "reachable": False}
HEARTBEAT = 10.0
MODEL_HEARTBEAT = 3.0                    # on /model: a caller that left is noticed at the next line sent to it
state: dict = {"mcp": None, "tools": [], "tools_at": -1e9, "rpc_id": 0}


@asynccontextmanager
async def lifespan(_app):
    state["mcp"] = SignedClient(os.environ["MCP_URL"], timeout=30)
    pool.open(wait=True, timeout=30)
    if SCHEDULER_ON:
        threading.Thread(target=scheduler, name="scheduler", daemon=True).start()
    yield
    stopping.set()
    pool.close()
    state["mcp"].close()
    model.close()


app = create_app("agent", lifespan=lifespan)
auth = require_caller()


class RunIn(BaseModel):
    input: str = Field(min_length=1, max_length=2000, description="what the user asks the role")
    stream: bool = True
    conversation_id: UUID4 | None = Field(None, description="continue this conversation (same role)")


class DecisionIn(BaseModel):
    approve: bool


# ------------------------------------------------------------------ tools (mcp)
def rpc(method: str, params: dict | None = None) -> dict:
    """One JSON-RPC call to mcp; its `result`. Raises httpx.HTTPError or ValueError (mcp answered with an error)."""
    state["rpc_id"] += 1
    r = state["mcp"].post("/rpc", json={"jsonrpc": "2.0", "id": state["rpc_id"], "method": method,
                                        "params": params or {}})
    r.raise_for_status()
    body = r.json()
    if "error" in body:
        raise ValueError(body["error"].get("message", "mcp error"))
    return body["result"]


def catalogue() -> list[dict]:
    """The tools mcp offers, asked again at most every 15 s."""
    if monotonic() - state["tools_at"] > 15:
        try:
            state["tools"], state["tools_at"] = rpc("tools/list")["tools"], monotonic()
        except (httpx.HTTPError, ValueError) as e:
            log.warning("mcp unavailable: %s", type(e).__name__)
            raise HTTPException(status_code=502, detail="mcp unavailable") from None
    return state["tools"]


def tool_rpc(method: str, name: str, arguments: dict, **extra) -> tuple[bool, str]:
    try:
        result = rpc(method, {"name": name, "arguments": arguments, **extra})
    except (httpx.HTTPError, ValueError) as e:
        log.warning("tool %s failed: %s", name, type(e).__name__)
        return False, "the tool service is not available right now"
    text = "\n".join(c.get("text", "") for c in result.get("content", []) if c.get("type") == "text")
    return not result.get("isError", False), text


def call_tool(name: str, arguments: dict) -> tuple[bool, str]:
    return tool_rpc("tools/call", name, arguments)


def check_write(name: str, arguments: dict) -> tuple[bool, str]:
    """Validate a proposed change without making it."""
    return tool_rpc("tools/check", name, arguments)


# ------------------------------------------------------------------ roles
@app.get("/roles")
def list_roles(_caller: str = Depends(auth)) -> dict:
    found, problems = roles.load(ROLES_DIR)
    tools = catalogue()
    names, writing = {t["name"] for t in tools}, {t["name"] for t in tools if t.get("writes")}
    return {"roles": [r.card() | {"missing_tools": roles.missing_tools(r, names),
                                  "unallowed_writes": roles.unallowed_writes(r, writing)}
                      for r in found.values() if r.kind == "agent"],
            "pipelines": [{"name": r.name, "title": r.title, "description": r.description}
                          for r in found.values() if r.kind == "pipeline"],
            "problems": problems,
            "model": {"name": model.model if model.configured else None, "configured": model.configured,
                      "think": model.think}}


@app.get("/tools")
def list_tools(_caller: str = Depends(auth)) -> dict:
    return {"tools": catalogue()}


def generate(messages: list[dict], temperature: float, max_tokens: int, json_mode: bool,
             cancelled: threading.Event | None = None) -> Iterator[str]:
    """One generation, alone on the model: the answer's text piece by piece, reasoning removed.
    `cancelled` (set when nobody reads the answer any more) gives the turn up while it waits, and stops the model
    at the next piece: leaving the loop closes the stream to the model, which then stops generating."""
    gone = cancelled.is_set if cancelled is not None else (lambda: False)
    waiting["n"] += 1
    try:
        while not one_at_a_time.acquire(timeout=1.0):
            if gone():
                return
        try:
            think = ThinkFilter()
            pieces = model.stream(messages, temperature=temperature, max_tokens=max_tokens, json_mode=json_mode)
            for piece in pieces:
                if gone():
                    pieces.close()
                    return
                if out := think.feed(piece):
                    yield out
            if rest := think.flush():
                yield rest
        finally:
            one_at_a_time.release()
    finally:
        waiting["n"] -= 1


def ask(role: roles.Role, messages: list[dict]) -> str:
    if not model.configured:
        raise ModelUnavailable("no model configured")
    return "".join(generate(messages, role.temperature,
                            role.max_tokens if not model.think else role.max_tokens + 2000, not model.think))


def events_of(role: roles.Role, schemas: list[dict], text: str, conversation_id: str, history: list[dict],
              origin: str | None = None, may_propose: bool = True, first: dict | None = None,
              owner: str | None = None) -> Iterator[dict]:
    """The run's events (after `first`, when given). The run is stored before `done`, which carries its id, the
    conversation's, the model and the seconds."""
    t0 = monotonic()
    record: dict = {"answer": "", "steps": []}
    if first is not None:
        yield first
    for ev in executor.run(role, schemas, text, lambda messages: ask(role, messages), call_tool, history,
                           check_write if may_propose else executor.no_writes):
        data = ev["data"]
        if ev["event"] == "tool":
            record["steps"].append({"n": data["n"], "tool": data["name"], "arguments": data["arguments"]})
        elif ev["event"] == "result":
            record["steps"][-1] |= {"ok": data["ok"], "result": data["text"]}
        elif ev["event"] == "answer":
            record["answer"] = data["text"]
        elif ev["event"] == "done":
            data |= {"role": role.name, "seconds": round(monotonic() - t0, 1),
                     "model": model.model if data["source"] == "model" else None}
            record |= {k: data[k] for k in ("source", "model", "seconds")} | {"pending": data.get("pending")}
            data |= {"conversation_id": conversation_id,
                     "run_id": store.save(pool, conversation_id, role.name, text, record, origin, owner)}
        yield ev


def in_background(events: Iterator[dict]) -> queue.Queue:
    """Run the events in a thread; the queue ends with None. A failure becomes an `error` event."""
    q: queue.Queue = queue.Queue()

    def work() -> None:
        try:
            for ev in events:
                q.put(ev)
        except (httpx.HTTPError, ValueError, psycopg.Error) as e:
            log.warning("run failed: %s", type(e).__name__)
            q.put({"event": "error", "data": {"detail": "the run failed; see the agent's log"}})
        finally:
            q.put(None)

    threading.Thread(target=work, name="agent-run", daemon=True).start()
    return q


def usable(name: str) -> tuple[roles.Role, list[dict]]:
    """The role and the tool catalogue, or the HTTP error that says why the role cannot run."""
    found, _problems = roles.load(ROLES_DIR)
    role = found.get(name)
    if role is None:
        raise HTTPException(status_code=404, detail=f"no role {name} (roles: {', '.join(found) or 'none'})")
    if role.kind != "agent":
        raise HTTPException(status_code=409, detail=f"{name} is the prompt of a fixed pipeline, not an agent to run")
    schemas = catalogue()
    if missing := roles.missing_tools(role, {t["name"] for t in schemas}):
        raise HTTPException(status_code=409, detail=f"role {name} uses unknown tool(s): {', '.join(missing)}")
    if writes := roles.unallowed_writes(role, {t["name"] for t in schemas if t.get("writes")}):
        raise HTTPException(status_code=409, detail=f"role {name} uses tool(s) that change data without "
                                                    f"`allow_writes: true`: {', '.join(writes)}")
    return role, schemas


def collect(events: Iterator[dict], out: dict) -> Iterator[None]:
    """Fold a run's events into one object (`out`), yielding after each event."""
    for ev in events:
        data = ev["data"]
        if ev["event"] == "route":
            out |= {"role": data["role"], "route": data}
        elif ev["event"] == "tool":
            out["steps"].append({"n": data["n"], "tool": data["name"], "arguments": data["arguments"]})
        elif ev["event"] == "result":
            out["steps"][-1] |= {"ok": data["ok"], "result": data["text"]}
        elif ev["event"] == "answer":
            out["answer"] = data["text"]
        elif ev["event"] == "done":
            out |= {k: data[k] for k in ("source", "model", "seconds", "conversation_id", "run_id", "note",
                                         "pending") if k in data}
        elif ev["event"] == "error":
            out["error"] = data["detail"]
        yield


def respond(events: Iterator[dict], role_name: str, stream: bool) -> StreamingResponse:
    """The run as server-sent events, or as one JSON object; either way with a heartbeat while the model works."""
    q = in_background(events)

    def queued() -> Iterator[dict | None]:
        """The events as they arrive; None when nothing came for HEARTBEAT seconds."""
        while True:
            try:
                ev = q.get(timeout=HEARTBEAT)
            except queue.Empty:
                yield None
                continue
            if ev is None:
                return
            yield ev

    def sse() -> Iterator[str]:
        for ev in queued():
            yield ": keep-alive\n\n" if ev is None else (
                f"event: {ev['event']}\ndata: {json.dumps(ev['data'], ensure_ascii=False)}\n\n")

    def whole() -> Iterator[str]:
        out: dict = {"role": role_name, "answer": "", "steps": []}
        for ev in queued():
            if ev is None:
                yield " "                                  # leading JSON whitespace: keeps the connection alive
            else:
                for _ in collect(iter([ev]), out):
                    pass
        yield json.dumps(out, ensure_ascii=False)

    if stream:
        return StreamingResponse(sse(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    return StreamingResponse(whole(), media_type="application/json")


def visible(conversation: dict | None, user: identity.User | None) -> bool:
    """May this person see the conversation? Without an owner: everyone. With one: the owner and administrators."""
    if conversation is None:
        return False
    owner = conversation["owner"]
    return owner is None or (user is not None and (user.admin or user.name == owner))


def continued(conversation_id: str, role_name: str | None, user: identity.User | None) -> tuple[dict, list[dict]]:
    """The conversation to continue and its history; 404 when unknown or someone else's, 409 when it is with
    another role."""
    known = store.conversation(pool, conversation_id)
    if not visible(known, user):
        raise HTTPException(status_code=404, detail=f"no conversation {conversation_id}")
    if role_name is not None and known["role"] != role_name:
        raise HTTPException(status_code=409, detail=f"conversation {conversation_id} is with the role "
                                                    f"{known['role']}, not {role_name}")
    return known, executor.history(store.runs(pool, conversation_id))


@app.post("/roles/{name}/run")
def run_role(body: RunIn, request: Request, name: str = Path(pattern=r"^[a-z][a-z0-9-]{1,40}$"),
             _caller: str = Depends(auth)) -> StreamingResponse:
    role, schemas = usable(name)
    user = identity.user_of(request)
    history: list[dict] = []
    conversation_id = str(body.conversation_id) if body.conversation_id else store.new_id()
    if body.conversation_id:
        _known, history = continued(conversation_id, name, user)
    return respond(events_of(role, schemas, body.input, conversation_id, history,
                             owner=user.name if user else None), name, body.stream)


# ------------------------------------------------------------------ router
def router_settings() -> dict:
    try:
        raw = yaml.safe_load(ROUTER_FILE.read_text()) if ROUTER_FILE.exists() else {}
    except (OSError, yaml.YAMLError):
        raw = {}
    raw = raw if isinstance(raw, dict) else {}
    return {"default": str(raw.get("default", "")), "ask_model": raw.get("ask_model", True) is True}


def pick(text: str) -> tuple[str, dict]:
    """(role name, how it was picked) for a new request."""
    found = {n: r for n, r in roles.load(ROLES_DIR)[0].items() if r.kind == "agent"}
    if not found:
        raise HTTPException(status_code=409, detail="there are no roles (agents/roles is empty)")
    settings = router_settings()
    role, words = router.by_keywords(found, text)
    if role is not None:
        return role.name, {"role": role.name, "by": "keywords", "keywords": words}
    if settings["ask_model"] and model.configured:
        try:
            reply = "".join(generate(router.prompt(found, text), 0.0, 40, not model.think))
            if (role := router.read(reply, found)) is not None:
                return role.name, {"role": role.name, "by": "model"}
        except ModelUnavailable:
            log.info("router: no model answered, using the default role")
    name = settings["default"] if settings["default"] in found else next(iter(found))
    return name, {"role": name, "by": "default"}


@app.post("/run")
def run_routed(body: RunIn, request: Request, _caller: str = Depends(auth)) -> StreamingResponse:
    """Run the request with the role the router picks; a continued conversation keeps its role."""
    user = identity.user_of(request)
    if body.conversation_id:
        conversation_id = str(body.conversation_id)
        known, history = continued(conversation_id, None, user)
        name, how, origin = known["role"], {"role": known["role"], "by": "conversation"}, None
    else:
        conversation_id, history, origin = store.new_id(), [], "router"
        name, how = pick(body.input)
    role, schemas = usable(name)
    first = {"event": "route", "data": how}
    return respond(events_of(role, schemas, body.input, conversation_id, history, origin, first=first,
                             owner=user.name if user else None), name, body.stream)


# ------------------------------------------------------------------ the model, for the other services
class Completion(BaseModel):
    """The part of an OpenAI chat-completions request this service honours."""
    messages: list[dict] = Field(min_length=1, max_length=60)
    temperature: float = Field(0.2, ge=0, le=2)
    max_tokens: int = Field(2048, ge=1, le=8192)
    response_format: dict | None = None
    role: str | None = Field(None, pattern=r"^[a-z][a-z0-9-]{1,40}$", description="a pipeline role: its prompt leads")
    id: str | None = Field(None, pattern=r"^[0-9a-f]{32}$", description="the caller's name for this generation, "
                                                                       "to cancel it with POST /model/cancel")


class CancelIn(BaseModel):
    id: str = Field(pattern=r"^[0-9a-f]{32}$")


running: dict[str, threading.Event] = {}     # generations a caller may cancel, by the id it gave


def with_role_prompt(messages: list[dict], name: str | None) -> list[dict]:
    """The messages with the pipeline role's prompt in front of the system message (or as it, when there is none)."""
    if name is None:
        return messages
    role = roles.load(ROLES_DIR)[0].get(name)
    if role is None or role.kind != "pipeline":
        raise HTTPException(status_code=409, detail=f"no pipeline role {name} in agents/roles")
    if messages[0].get("role") == "system":
        return [{"role": "system", "content": f"{role.prompt}\n\n{messages[0].get('content', '')}"}, *messages[1:]]
    return [{"role": "system", "content": role.prompt}, *messages]


@app.get("/model/status")
def model_status(_caller: str = Depends(auth)) -> dict:
    if monotonic() - probe["at"] > 15:
        probe["at"], probe["reachable"] = monotonic(), model.available()
    return {"name": model.model if model.configured else None, "configured": model.configured,
            "reachable": probe["reachable"], "think": model.think, "waiting": waiting["n"]}


@app.post("/model/chat/completions")
async def completions(body: Completion, request: Request, _caller: str = Depends(auth)) -> StreamingResponse:
    """The answer as OpenAI-style stream chunks. While the generation waits for its turn or the model reads the
    prompt, a comment line is sent every MODEL_HEARTBEAT seconds. A failure after the start is a `data: {"error": ...}`
    line, since the status line has already been sent. A caller that stops reading says so with POST
    /model/cancel (AgentModel does), and the generation is given up, so the one queue is not held by an answer
    nobody will read; a disconnect that is noticed here has the same effect."""
    if not model.configured:
        raise HTTPException(status_code=503, detail="no language model is configured")
    messages = with_role_prompt(body.messages, body.role)
    q: queue.Queue = queue.Queue()
    gone = threading.Event()                 # set when the caller stopped reading: the generation is given up
    if body.id:
        running[body.id] = gone

    def work() -> None:
        try:
            for piece in generate(messages, body.temperature, body.max_tokens, body.response_format is not None,
                                  gone):
                q.put(piece)
        except ModelUnavailable as e:
            log.warning("model unavailable: %s", e)
            q.put(e)
        finally:
            running.pop(body.id or "", None)
            q.put(None)

    threading.Thread(target=work, name="completion", daemon=True).start()

    async def chunks() -> AsyncIterator[str]:
        try:
            while True:
                if await request.is_disconnected():      # asked, not assumed: the caller closed the connection
                    return
                try:
                    item = await run_in_threadpool(q.get, True, MODEL_HEARTBEAT)
                except queue.Empty:
                    yield ": waiting\n\n"
                    continue
                if item is None:
                    yield "data: [DONE]\n\n"
                    return
                if isinstance(item, ModelUnavailable):
                    yield f"data: {json.dumps({'error': {'message': 'the model is unavailable'}})}\n\n"
                    return
                yield f"data: {json.dumps({'choices': [{'delta': {'content': item}}]})}\n\n"
        finally:                             # finished, or cancelled because the caller disconnected: either way
            gone.set()                       # the generation stops (an async generator is closed at once)

    return StreamingResponse(chunks(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "X-Model": model.model})


@app.post("/model/cancel")
def cancel_completion(body: CancelIn, _caller: str = Depends(auth)) -> dict:
    """Give up a generation started with this id: it leaves the queue, or stops at the next piece of text.
    The caller sends this when it stops reading an answer (its own reader went away), because a closed connection
    alone is not noticed reliably here."""
    gone = running.get(body.id)
    if gone is not None:
        gone.set()
    return {"cancelled": gone is not None}


# ------------------------------------------------------------------ scheduler
def fire(s: schedules.Schedule) -> dict:
    """Run a schedule once, now: a new conversation, read-only. Returns the run as one object."""
    out: dict = {"schedule": s.name, "role": s.role, "answer": "", "steps": []}
    try:
        role, schemas = usable(s.role)
        for _ in collect(events_of(role, schemas, s.input, store.new_id(), [], f"schedule:{s.name}",
                                   may_propose=False), out):
            pass
        status = "done"
    except HTTPException as e:
        out["error"], status = str(e.detail), "failed"
    except (httpx.HTTPError, ValueError, psycopg.Error) as e:
        log.warning("schedule %s failed: %s", s.name, type(e).__name__)
        out["error"], status = "the run failed; see the agent's log", "failed"
    store.finish_schedule(pool, s.name, status, out.get("run_id"), out.get("conversation_id"))
    return out | {"status": status}


def scheduler() -> None:
    """Every TICK: run the schedules that are due, one after the other. A firing is claimed first, so it runs once."""
    while not stopping.wait(TICK):
        try:
            found, _problems = schedules.load(SCHEDULES_FILE)
            state = store.schedule_state(pool)
            now = datetime.now(UTC)
            for s in found.values():
                last = state.get(s.name, {}).get("last_run_at")
                if schedules.due(s, last, now) and store.claim_schedule(pool, s.name, last):
                    log.info("schedule %s: running", s.name)
                    fire(s)
        except psycopg.Error as e:
            log.warning("scheduler: database unavailable: %s", type(e).__name__)


@app.get("/schedules")
def list_schedules(_caller: str = Depends(auth)) -> dict:
    found, problems = schedules.load(SCHEDULES_FILE)
    state, now = store.schedule_state(pool), datetime.now(UTC)
    known, _ = roles.load(ROLES_DIR)
    out = []
    for s in found.values():
        st = state.get(s.name, {})
        out.append({"name": s.name, "role": s.role, "input": s.input, "when": s.when(), "enabled": s.enabled,
                    "role_exists": s.role in known and known[s.role].kind == "agent",
                    "last_run_at": st.get("last_run_at"),
                    "last_status": st.get("last_status"), "last_conversation_id": st.get("last_conversation_id"),
                    "next_run_at": schedules.next_run(s, st.get("last_run_at"), now) if SCHEDULER_ON else None})
    return {"schedules": out, "problems": problems, "running": SCHEDULER_ON}


@app.post("/schedules/{name}/run")
def run_schedule(name: str = Path(pattern=r"^[a-z][a-z0-9-]{1,40}$"),
                 _caller: str = Depends(auth)) -> StreamingResponse:
    """Run a schedule now, whether or not it is due or enabled. Answers when the run is finished."""
    found, _problems = schedules.load(SCHEDULES_FILE)
    s = found.get(name)
    if s is None:
        raise HTTPException(status_code=404, detail=f"no schedule {name}")
    usable(s.role)                                             # 404 / 409 now, not inside the run
    if not store.claim_schedule(pool, name, store.schedule_state(pool).get(name, {}).get("last_run_at")):
        raise HTTPException(status_code=409, detail=f"schedule {name} was just started by someone else")
    result: queue.Queue = queue.Queue()
    threading.Thread(target=lambda: result.put(fire(s)), name="schedule-run", daemon=True).start()

    def body() -> Iterator[str]:
        while True:
            try:
                out = result.get(timeout=HEARTBEAT)
            except queue.Empty:
                yield " "
                continue
            yield json.dumps(out, ensure_ascii=False)
            return

    return StreamingResponse(body(), media_type="application/json")


# ------------------------------------------------------------------ memory and decisions
@app.get("/conversations")
def list_conversations(request: Request, role: str | None = Query(None, pattern=r"^[a-z][a-z0-9-]{1,40}$"),
                       scheduled: bool | None = None, limit: int = Query(20, ge=1, le=100),
                       _caller: str = Depends(auth)) -> dict:
    user = identity.user_of(request)
    return {"conversations": store.conversations(pool, role, limit, scheduled, user.name if user else None,
                                                 bool(user and user.admin))}


@app.get("/conversations/{conversation_id}")
def get_conversation(conversation_id: UUID4, request: Request, _caller: str = Depends(auth)) -> dict:
    found = store.conversation(pool, str(conversation_id))
    if not visible(found, identity.user_of(request)):
        raise HTTPException(status_code=404, detail=f"no conversation {conversation_id}")
    return found | {"runs": store.runs(pool, str(conversation_id))}


@app.post("/runs/{run_id}/decision")
def decide(body: DecisionIn, run_id: UUID4, request: Request, _caller: str = Depends(auth)) -> dict:
    """Apply (approve) or drop (reject) the change a run proposed. A run is decided once: 409 after that.
    Only someone who may see the run's conversation can decide it; for anyone else the run does not exist."""
    known = store.run(pool, str(run_id))
    if known is None or not visible(store.conversation(pool, known["conversation_id"]), identity.user_of(request)):
        raise HTTPException(status_code=404, detail=f"no run {run_id}")
    claimed = store.claim(pool, str(run_id), body.approve)
    if claimed is None:
        known = store.run(pool, str(run_id))
        raise HTTPException(status_code=409, detail=f"run {run_id} has no change waiting for a decision "
                                                    f"(status: {known['status']})")
    pending = claimed["pending"]
    if not body.approve:
        return {"run_id": str(run_id), "status": "rejected", "pending": pending}
    ok, text = tool_rpc("tools/call", pending["tool"], pending["arguments"], confirm=True)
    store.finish(pool, str(run_id), ok, text)
    return {"run_id": str(run_id), "status": "approved" if ok else "failed", "pending": pending, "result": text}
