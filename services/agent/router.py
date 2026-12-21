"""Picking the role for a request. Cheapest first: the conversation's own role, then the roles' `route` keywords
(no model call), then one short question to the model, then the default role. Pure functions.

On a CPU a model call is the expensive part, so the keywords decide whenever they can: a role wins when it has
more keyword hits than any other.
"""
from __future__ import annotations

import json
import re

from roles import Role

SYSTEM = ("You route a request to the one assistant best suited to it. Reply with one JSON object and nothing "
          'else: {"role": "<name>"}. The assistants:\n')


def hits(role: Role, text: str) -> list[str]:
    """The role's keywords found in the text as whole words or phrases (case-insensitive)."""
    low = text.lower()
    return [k for k in role.route if re.search(rf"(?<![a-z0-9]){re.escape(k.lower())}(?![a-z0-9])", low)]


def by_keywords(roles: dict[str, Role], text: str) -> tuple[Role | None, list[str]]:
    """(the role with strictly the most keyword hits, those keywords), or (None, []) when none or a tie."""
    scored = sorted(((hits(r, text), r) for r in roles.values()), key=lambda x: (-len(x[0]), x[1].name))
    if not scored or not scored[0][0]:
        return None, []
    if len(scored) > 1 and len(scored[1][0]) == len(scored[0][0]):
        return None, []
    return scored[0][1], scored[0][0]


def prompt(roles: dict[str, Role], text: str) -> list[dict]:
    listing = "\n".join(f"- {r.name}: {r.description}" for r in roles.values())
    return [{"role": "system", "content": SYSTEM + listing}, {"role": "user", "content": text[:600]}]


def read(reply: str, roles: dict[str, Role]) -> Role | None:
    """The role the model named, or None when the reply names no known role."""
    start = reply.find("{")
    if start >= 0:
        try:
            data, _ = json.JSONDecoder().raw_decode(reply[start:])
        except ValueError:
            data = None
        if isinstance(data, dict) and isinstance(data.get("role"), str):
            return roles.get(data["role"].strip())
    return roles.get(reply.strip())
