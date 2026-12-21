"""The tool catalogue (agents/tools.yaml): reading it, checking a call's arguments, turning the call into one HTTP
request, and shrinking the answer to what a model needs. Pure functions, no I/O besides reading the file.

A tool is data, not code: adding one is adding an entry to the file. Most tools read (GET). A tool that changes
data says so (`writes: true`, `method: POST`) and is only ever called with an explicit confirmation, which the agent
service gives after a person approved the change. Arguments are checked strictly (a model, or
whoever steers it, chooses them): unknown names are refused, values must fit their type, pattern and range, and a
value placed in the path is percent-encoded, so an argument can never reach another endpoint.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

import yaml

NAME = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
TYPES = {"string": str, "integer": int, "boolean": bool, "array": list}
PLACEHOLDER = re.compile(r"\{([a-z_]+)\}")


class CatalogueError(ValueError):
    """agents/tools.yaml is not usable."""


class ToolError(ValueError):
    """A call that cannot be made: unknown tool, bad arguments. The message is for the model."""


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    service: str
    path: str
    arguments: dict[str, dict] = field(default_factory=dict)
    result: dict = field(default_factory=dict)
    method: str = "GET"
    writes: bool = False
    body: tuple[str, ...] = ()               # arguments sent as the JSON body (POST); the rest go in the query

    def schema(self) -> dict:
        """The tool as MCP lists it: name, description, JSON schema of its arguments."""
        props, required = {}, []
        for name, spec in self.arguments.items():
            p: dict = {"type": spec["type"]}
            for ours, theirs in (("description", "description"), ("enum", "enum"), ("pattern", "pattern"),
                                 ("max_length", "maxLength"), ("minimum", "minimum"), ("maximum", "maximum"),
                                 ("default", "default")):
                if ours in spec:
                    p[theirs] = spec[ours]
            if spec["type"] == "array":
                p["items"] = {"type": "string", "enum": spec["items"]}
            props[name] = p
            if spec.get("required"):
                required.append(name)
        return {"name": self.name, "description": self.description, "writes": self.writes,
                "inputSchema": {"type": "object", "properties": props, "required": required,
                                "additionalProperties": False}}


def load(path: Path, services: set[str]) -> dict[str, Tool]:
    """Every tool of the file by name. `services`: the services this deployment can call."""
    try:
        raw = yaml.safe_load(path.read_text())
    except (OSError, yaml.YAMLError) as e:
        raise CatalogueError(f"{path}: {e}") from None
    entries = raw.get("tools") if isinstance(raw, dict) else None
    if not isinstance(entries, list):
        raise CatalogueError(f"{path}: expected a top-level `tools:` list")
    tools: dict[str, Tool] = {}
    for i, e in enumerate(entries):
        where = f"{path.name}: tool {i} ({e.get('name', '?') if isinstance(e, dict) else '?'})"
        if not isinstance(e, dict) or not NAME.match(str(e.get("name", ""))):
            raise CatalogueError(f"{where}: name must match {NAME.pattern}")
        if e["name"] in tools:
            raise CatalogueError(f"{where}: defined twice")
        if not str(e.get("description", "")).strip():
            raise CatalogueError(f"{where}: needs a description (the model chooses tools by it)")
        if e.get("service") not in services:
            raise CatalogueError(f"{where}: service must be one of {sorted(services)}")
        path_ = str(e.get("path", ""))
        args = e.get("arguments") or {}
        if not path_.startswith("/") or not isinstance(args, dict):
            raise CatalogueError(f"{where}: needs a path starting with / and an arguments mapping")
        for name, spec in args.items():
            if not isinstance(spec, dict) or spec.get("type") not in TYPES:
                raise CatalogueError(f"{where}: argument {name} needs a type of {sorted(TYPES)}")
            if spec["type"] == "array" and not (isinstance(spec.get("items"), list) and spec["items"]):
                raise CatalogueError(f"{where}: array argument {name} needs `items`: the allowed strings")
        for name in PLACEHOLDER.findall(path_):
            spec = args.get(name)
            if spec is None or not spec.get("required") or spec["type"] not in ("string", "integer"):
                raise CatalogueError(f"{where}: path placeholder {{{name}}} needs a required string or integer "
                                     "argument")
            if spec["type"] == "string" and "pattern" not in spec:
                raise CatalogueError(f"{where}: path argument {name} needs a pattern")
        method, writes, body = str(e.get("method", "GET")).upper(), bool(e.get("writes", False)), e.get("body") or []
        if method not in ("GET", "POST") or (method == "POST") != writes:
            raise CatalogueError(f"{where}: a tool is a GET, or a POST marked `writes: true` (and nothing else)")
        if not isinstance(body, list) or any(b not in args or b in PLACEHOLDER.findall(path_) for b in body):
            raise CatalogueError(f"{where}: body lists arguments (not path ones) to send as JSON")
        if body and not writes:
            raise CatalogueError(f"{where}: only a writing tool has a body")
        tools[e["name"]] = Tool(e["name"], " ".join(str(e["description"]).split()), e["service"], path_, args,
                                e.get("result") or {}, method, writes, tuple(body))
    return tools


def check(tool: Tool, given: object) -> dict:
    """The arguments as they will be sent: validated, defaults filled in. Raises ToolError."""
    if given is None:
        given = {}
    if not isinstance(given, dict):
        raise ToolError("arguments must be an object")
    if unknown := sorted(set(given) - set(tool.arguments)):
        raise ToolError(f"unknown argument(s) {', '.join(map(str, unknown))}; {tool.name} takes: "
                        f"{', '.join(tool.arguments) or 'none'}")
    out = {}
    for name, spec in tool.arguments.items():
        value = given.get(name, spec.get("default"))
        if value is None or value == "":
            if spec.get("required"):
                raise ToolError(f"argument {name} is required")
            continue
        out[name] = check_value(name, spec, value)
    return out


def check_value(name: str, spec: dict, value: object) -> object:
    kind = spec["type"]
    if kind == "integer" and isinstance(value, str) and re.fullmatch(r"-?\d{1,18}", value.strip()):
        value = int(value)                                   # models often quote numbers
    if kind == "array" and isinstance(value, str):
        value = [value]
    if not isinstance(value, TYPES[kind]) or (kind == "integer" and isinstance(value, bool)):
        raise ToolError(f"argument {name} must be of type {kind}")
    if kind == "string":
        if len(value) > spec.get("max_length", 500):
            raise ToolError(f"argument {name} is too long (at most {spec.get('max_length', 500)} characters)")
        if "pattern" in spec and not re.fullmatch(spec["pattern"], value):
            raise ToolError(f"argument {name} must match {spec['pattern']}")
    if kind == "integer" and not spec.get("minimum", -2**63) <= value <= spec.get("maximum", 2**63 - 1):
        raise ToolError(f"argument {name} must be between {spec.get('minimum')} and {spec.get('maximum')}")
    if "enum" in spec and value not in spec["enum"]:
        raise ToolError(f"argument {name} must be one of {', '.join(map(str, spec['enum']))}")
    if kind == "array" and (not value or len(value) > 20 or any(v not in spec["items"] for v in value)):
        raise ToolError(f"argument {name} must be a list of: {', '.join(spec['items'])}")
    return value


def request(tool: Tool, args: dict) -> tuple[str, dict, dict | None]:
    """(path, query parameters, JSON body or None) of the request that answers the call; path values are
    percent-encoded."""
    in_path = set(PLACEHOLDER.findall(tool.path))
    path = PLACEHOLDER.sub(lambda m: quote(str(args[m.group(1)]), safe=""), tool.path)
    params = {k: v for k, v in args.items() if k not in in_path and k not in tool.body}
    return path, params, ({k: args.get(k) for k in tool.body} if tool.writes else None)


def shape(tool: Tool, data: object) -> object:
    """The answer cut down to what the tool's `result` keeps (the whole answer when it says nothing)."""
    spec = tool.result
    if not spec or not isinstance(data, dict):
        return data
    out = {k: data[k] for k in spec.get("keep", []) if k in data}
    for key, chars in (spec.get("text") or {}).items():
        if isinstance(out.get(key), str) and len(out[key]) > chars:
            out[key] = out[key][:chars] + "…"
    if (key := spec.get("list")) and isinstance(data.get(key), list):
        rows, fields = data[key], spec.get("fields")
        limit = spec.get("limit", len(rows))
        out[key] = [{f: r[f] for f in fields if f in r} if fields and isinstance(r, dict) else r
                    for r in rows[:limit]]
        if len(rows) > limit:
            out["more"] = len(rows) - limit
    return out
