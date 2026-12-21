"""agent: runs a role. One generic executor (executor.py) for every role in agents/roles/*.yaml; the tools come
from the mcp service, the model from an OpenAI-compatible endpoint through common.llm.

  GET  /roles                 the roles, each with its tools and examples; files that cannot be used are `problems`
  GET  /tools                 the tool catalogue (from mcp)
  POST /roles/{name}/run      {"input": "...", "stream": true}
       stream (default): server-sent events step / tool / result / answer / done (see executor.py), with a
       comment line every 10 s while the model works, so nothing on the way times out;
       "stream": false: one JSON object {role, answer, steps: [...], source, model, seconds}.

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
from collections.abc import Iterator
from contextlib import asynccontextmanager
from pathlib import Path as FilePath
from time import monotonic

import httpx
from fastapi import Depends, HTTPException, Path
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

import executor
import roles
from common.llm import ChatModel, ModelUnavailable, ThinkFilter
from common.service_auth import SignedClient, require_caller
from common.telemetry import create_app

log = logging.getLogger(__name__)
ROLES_DIR = FilePath(os.environ.get("ROLES_DIR", "/agents/roles"))
model = ChatModel(os.environ.get("AGENT_LLM_URL", ""), os.environ.get("AGENT_MODEL", "qwen3:8b"),
                  api_key=os.environ.get("AGENT_LLM_API_KEY", "not-needed"), timeout=600.0,
                  think=os.environ.get("AGENT_THINK", "false").lower() == "true")
one_at_a_time = threading.Lock()         # generations do not share the cores
HEARTBEAT = 10.0
state: dict = {"mcp": None, "tools": [], "tools_at": -1e9, "rpc_id": 0}


@asynccontextmanager
async def lifespan(_app):
    state["mcp"] = SignedClient(os.environ["MCP_URL"], timeout=30)
    yield
    state["mcp"].close()
    model.close()


app = create_app("agent", lifespan=lifespan)
auth = require_caller()


class RunIn(BaseModel):
    input: str = Field(min_length=1, max_length=2000, description="what the user asks the role")
    stream: bool = True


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


def call_tool(name: str, arguments: dict) -> tuple[bool, str]:
    try:
        result = rpc("tools/call", {"name": name, "arguments": arguments})
    except (httpx.HTTPError, ValueError) as e:
        log.warning("tool %s failed: %s", name, type(e).__name__)
        return False, "the tool service is not available right now"
    text = "\n".join(c.get("text", "") for c in result.get("content", []) if c.get("type") == "text")
    return not result.get("isError", False), text


# ------------------------------------------------------------------ roles
@app.get("/roles")
def list_roles(_caller: str = Depends(auth)) -> dict:
    found, problems = roles.load(ROLES_DIR)
    names = {t["name"] for t in catalogue()}
    return {"roles": [r.card() | {"missing_tools": roles.missing_tools(r, names)} for r in found.values()],
            "problems": problems,
            "model": {"name": model.model if model.configured else None, "configured": model.configured,
                      "think": model.think}}


@app.get("/tools")
def list_tools(_caller: str = Depends(auth)) -> dict:
    return {"tools": catalogue()}


def ask(role: roles.Role, messages: list[dict]) -> str:
    if not model.configured:
        raise ModelUnavailable("no model configured")
    with one_at_a_time:
        think = ThinkFilter()
        pieces = model.stream(messages, temperature=role.temperature,
                              max_tokens=role.max_tokens if not model.think else role.max_tokens + 2000,
                              json_mode=not model.think)
        return "".join(think.feed(p) for p in pieces) + think.flush()


def events_of(role: roles.Role, schemas: list[dict], user_input: str) -> Iterator[dict]:
    """The run's events, with `model` and `seconds` added to the last one."""
    t0 = monotonic()
    for ev in executor.run(role, schemas, user_input, lambda messages: ask(role, messages), call_tool):
        if ev["event"] == "done":
            ev["data"] |= {"role": role.name, "seconds": round(monotonic() - t0, 1),
                           "model": model.model if ev["data"]["source"] == "model" else None}
        yield ev


def in_background(events: Iterator[dict]) -> queue.Queue:
    """Run the events in a thread; the queue ends with None. A failure becomes an `error` event."""
    q: queue.Queue = queue.Queue()

    def work() -> None:
        try:
            for ev in events:
                q.put(ev)
        except (httpx.HTTPError, ValueError) as e:
            log.warning("run failed: %s", type(e).__name__)
            q.put({"event": "error", "data": {"detail": "the run failed; see the agent's log"}})
        finally:
            q.put(None)

    threading.Thread(target=work, name="agent-run", daemon=True).start()
    return q


@app.post("/roles/{name}/run")
def run_role(body: RunIn, name: str = Path(pattern=r"^[a-z][a-z0-9-]{1,40}$"),
             _caller: str = Depends(auth)) -> StreamingResponse:
    found, _problems = roles.load(ROLES_DIR)
    role = found.get(name)
    if role is None:
        raise HTTPException(status_code=404, detail=f"no role {name} (roles: {', '.join(found) or 'none'})")
    schemas = catalogue()
    if missing := roles.missing_tools(role, {t["name"] for t in schemas}):
        raise HTTPException(status_code=409, detail=f"role {name} uses unknown tool(s): {', '.join(missing)}")
    q = in_background(events_of(role, schemas, body.input))

    def sse() -> Iterator[str]:
        while True:
            try:
                ev = q.get(timeout=HEARTBEAT)
            except queue.Empty:
                yield ": keep-alive\n\n"
                continue
            if ev is None:
                return
            yield f"event: {ev['event']}\ndata: {json.dumps(ev['data'], ensure_ascii=False)}\n\n"

    def whole() -> Iterator[str]:
        out: dict = {"role": name, "answer": "", "steps": []}
        while True:
            try:
                ev = q.get(timeout=HEARTBEAT)
            except queue.Empty:
                yield " "                                  # leading JSON whitespace: keeps the connection alive
                continue
            if ev is None:
                break
            data = ev["data"]
            if ev["event"] == "tool":
                out["steps"].append({"n": data["n"], "tool": data["name"], "arguments": data["arguments"]})
            elif ev["event"] == "result":
                out["steps"][-1] |= {"ok": data["ok"], "result": data["text"]}
            elif ev["event"] == "answer":
                out["answer"] = data["text"]
            elif ev["event"] == "done":
                out |= {k: data[k] for k in ("source", "model", "seconds") if k in data}
                if "note" in data:
                    out["note"] = data["note"]
            elif ev["event"] == "error":
                out["error"] = data["detail"]
        yield json.dumps(out, ensure_ascii=False)

    if body.stream:
        return StreamingResponse(sse(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    return StreamingResponse(whole(), media_type="application/json")
