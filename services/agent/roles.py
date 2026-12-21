"""Agent roles (agents/roles/*.yaml): one file per role, read on demand, so adding a role is adding a file.

A role says who the agent is (prompt), what it may use (tools, by name from the catalogue) and how far it may go
(max_steps). A file that is not usable does not stop the others: it is reported as a problem.

`kind: pipeline` is a prompt only: the wording of a fixed pipeline that lives in another service (Chat, the
planner's re-plan). It has no tools, is not run or routed here, and is used through POST /model/chat/completions.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

NAME = re.compile(r"^[a-z][a-z0-9-]{1,40}$")
FIELDS = {"name", "title", "description", "prompt", "tools", "max_steps", "max_tokens", "temperature", "examples",
          "without_model", "allow_writes", "route", "kind"}
KINDS = ("agent", "pipeline")


class RoleError(ValueError):
    """A role file that cannot be used; the message says which file and why."""


@dataclass(frozen=True)
class Role:
    name: str
    title: str
    description: str
    prompt: str
    tools: tuple[str, ...]
    max_steps: int = 4
    max_tokens: int = 700
    temperature: float = 0.2
    examples: tuple[str, ...] = ()
    without_model: tuple[dict, ...] = field(default_factory=tuple)
    allow_writes: bool = False             # may propose calls of tools that change data (a person approves each)
    route: tuple[str, ...] = ()            # words or phrases that send a request to this role (the router)
    kind: str = "agent"                    # "pipeline": a prompt for a fixed pipeline elsewhere, not a runnable agent

    def card(self) -> dict:
        """What a client shows before a run."""
        return {"name": self.name, "title": self.title, "description": self.description, "tools": list(self.tools),
                "max_steps": self.max_steps, "examples": list(self.examples), "allow_writes": self.allow_writes,
                "route": list(self.route)}


def parse(path: Path) -> Role:
    try:
        raw = yaml.safe_load(path.read_text())
    except (OSError, yaml.YAMLError) as e:
        raise RoleError(f"{path.name}: {' '.join(str(e).split())}") from None
    if not isinstance(raw, dict):
        raise RoleError(f"{path.name}: expected a mapping")
    if unknown := sorted(set(raw) - FIELDS):
        raise RoleError(f"{path.name}: unknown field(s) {', '.join(unknown)} (known: {', '.join(sorted(FIELDS))})")
    name = str(raw.get("name", ""))
    if not NAME.match(name) or name != path.stem:
        raise RoleError(f"{path.name}: name must match {NAME.pattern} and equal the file name")
    for key in ("title", "description", "prompt"):
        if not isinstance(raw.get(key), str) or not raw[key].strip():
            raise RoleError(f"{path.name}: {key} is required")
    kind = raw.get("kind", "agent")
    if kind not in KINDS:
        raise RoleError(f"{path.name}: kind is one of {', '.join(KINDS)}")
    if kind == "pipeline":
        if extra := sorted(set(raw) & {"tools", "without_model", "allow_writes", "route", "max_steps", "examples"}):
            raise RoleError(f"{path.name}: a pipeline role is a prompt only; remove {', '.join(extra)}")
        return Role(name, raw["title"].strip(), " ".join(raw["description"].split()), raw["prompt"].strip(), (),
                    kind="pipeline")
    tools = raw.get("tools")
    if not isinstance(tools, list) or not tools or not all(isinstance(t, str) for t in tools):
        raise RoleError(f"{path.name}: tools must be a non-empty list of tool names")
    steps, tokens = raw.get("max_steps", 4), raw.get("max_tokens", 700)
    if not (isinstance(steps, int) and 1 <= steps <= 12):
        raise RoleError(f"{path.name}: max_steps must be 1-12 (every step is a model call)")
    if not (isinstance(tokens, int) and 100 <= tokens <= 4000):
        raise RoleError(f"{path.name}: max_tokens must be 100-4000")
    plan = raw.get("without_model", [])
    if not isinstance(plan, list) or not all(isinstance(s, dict) and s.get("tool") in tools for s in plan):
        raise RoleError(f"{path.name}: without_model is a list of {{tool, arguments}} using the role's own tools")
    if not isinstance(raw.get("allow_writes", False), bool):
        raise RoleError(f"{path.name}: allow_writes is true or false")
    route = raw.get("route", [])
    if not isinstance(route, list) or not all(isinstance(k, str) and 2 <= len(k.strip()) <= 40 for k in route):
        raise RoleError(f"{path.name}: route is a list of words or phrases (2-40 characters each)")
    return Role(name, raw["title"].strip(), " ".join(raw["description"].split()), raw["prompt"].strip(),
                tuple(tools), steps, tokens, float(raw.get("temperature", 0.2)),
                tuple(str(e) for e in raw.get("examples", [])), tuple(plan), raw.get("allow_writes", False),
                tuple(k.strip() for k in route))


def load(directory: Path) -> tuple[dict[str, Role], list[str]]:
    """(roles by name, problems). Files are read in name order."""
    roles, problems = {}, []
    for path in sorted(directory.glob("*.yaml")):
        try:
            role = parse(path)
        except RoleError as e:
            problems.append(str(e))
            continue
        roles[role.name] = role
    return roles, problems


def missing_tools(role: Role, catalogue: set[str]) -> list[str]:
    return [t for t in role.tools if t not in catalogue]


def unallowed_writes(role: Role, writing: set[str]) -> list[str]:
    """Tools of the role that change data although the role does not say `allow_writes: true`."""
    return [] if role.allow_writes else [t for t in role.tools if t in writing]
