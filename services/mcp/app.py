"""mcp: the tools agents may use, served over JSON-RPC 2.0 in the shape of the Model Context Protocol.

  POST /rpc  {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
             {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "...", "arguments": {...}}}

The catalogue is data (agents/tools.yaml, re-read when the file changes): each tool is one read-only GET to the
service that owns the data, signed as `mcp`. A call that cannot be made or that the service refuses comes back as
a tool result with `isError: true` and a message the model can act on; only a malformed request is a JSON-RPC error.
"""
from __future__ import annotations

import json
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import Depends
from pydantic import BaseModel

import registry
from common.service_auth import SignedClient, require_caller
from common.telemetry import create_app

log = logging.getLogger(__name__)
CATALOGUE = Path(os.environ.get("TOOLS_FILE", "/agents/tools.yaml"))
SERVICES = ("search", "content", "graph", "planner")          # each needs <NAME>_URL and trusts `mcp`
clients: dict[str, SignedClient] = {}
loaded: dict = {"mtime": None, "tools": {}}


@asynccontextmanager
async def lifespan(_app):
    for name in SERVICES:
        clients[name] = SignedClient(os.environ[f"{name.upper()}_URL"], timeout=15)
    tools()                                                    # a broken catalogue stops the service at start
    yield
    for c in clients.values():
        c.close()


app = create_app("mcp", lifespan=lifespan)
auth = require_caller()


def tools() -> dict[str, registry.Tool]:
    """The catalogue, re-read when the file changed; a file that became unusable keeps the last good one."""
    mtime = CATALOGUE.stat().st_mtime_ns if CATALOGUE.exists() else None
    if mtime != loaded["mtime"]:
        try:
            loaded["tools"] = registry.load(CATALOGUE, set(SERVICES))
        except registry.CatalogueError as e:
            if loaded["mtime"] is None:
                raise
            log.error("tool catalogue not reloaded: %s", e)
        loaded["mtime"] = mtime
    return loaded["tools"]


class Rpc(BaseModel):
    jsonrpc: str = "2.0"
    id: int | str | None = None
    method: str
    params: dict | None = None


def call(name: str, arguments: object) -> dict:
    """Run one tool. Always a tool result: {"content": [{"type": "text", "text": ...}], "isError": bool}."""
    def result(text: str, error: bool = False) -> dict:
        return {"content": [{"type": "text", "text": text}], "isError": error}

    tool = tools().get(name)
    if tool is None:
        return result(f"no tool {name}; the tools are: {', '.join(tools())}", True)
    try:
        args = registry.check(tool, arguments)
    except registry.ToolError as e:
        return result(str(e), True)
    path, params = registry.request(tool, args)
    try:
        r = clients[tool.service].get(path, params=params)
    except httpx.HTTPError as e:
        log.warning("upstream %s unavailable: %s", tool.service, type(e).__name__)
        return result(f"the {tool.service} service is not available right now", True)
    if r.status_code == 404:
        return result(f"not found: {name} {json.dumps(args)}", True)
    if r.status_code != 200:
        return result(f"{tool.service} refused the call ({r.status_code}): {r.text[:300]}", True)
    return result(json.dumps(registry.shape(tool, r.json()), ensure_ascii=False, separators=(",", ":")))


@app.post("/rpc")
def rpc(req: Rpc, _caller: str = Depends(auth)) -> dict:
    def reply(**body) -> dict:
        return {"jsonrpc": "2.0", "id": req.id, **body}

    if req.method == "tools/list":
        return reply(result={"tools": [t.schema() for t in tools().values()]})
    if req.method == "tools/call":
        params = req.params or {}
        if not isinstance(params.get("name"), str):
            return reply(error={"code": -32602, "message": "tools/call needs params.name"})
        return reply(result=call(params["name"], params.get("arguments")))
    return reply(error={"code": -32601, "message": f"unknown method {req.method}"})
