"""Who the person behind a request is, and how that travels between services.

Token: the accounts service signs a short claim set with its Ed25519 service key; the gateway checks it with the
accounts public key (KEYS_DIR/public/accounts.pem). No shared secret, no call to accounts per request.

  token = issue(private_key, "anna", "member", ttl=8 * 3600)     # accounts, at login
  user = read(public_key, token)                                 # gateway; raises TokenError

Between services the user travels as X-User / X-User-Role. SignedClient adds them from `current` (a context
variable the gateway sets per request) and covers them with the request signature, so a callee that trusts its
caller can trust the user it names:

  identity.current.set(user)          # gateway middleware
  user = identity.user_of(request)    # callee, after require_caller(); None for an anonymous request

A token cannot be revoked before it expires; keep the lifetime short.
"""
from __future__ import annotations

import base64
import json
import re
import time
from contextvars import ContextVar
from dataclasses import dataclass

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from fastapi import Request

HEADER_USER, HEADER_ROLE = "X-User", "X-User-Role"
NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{1,31}$")
ROLES = ("admin", "member")


@dataclass(frozen=True)
class User:
    name: str
    role: str

    @property
    def admin(self) -> bool:
        return self.role == "admin"

    def signed_part(self) -> str:
        return f"{self.name}:{self.role}"


current: ContextVar[User | None] = ContextVar("current_user", default=None)


class TokenError(Exception):
    """The token is malformed, not signed by accounts, or expired."""


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def issue(key: Ed25519PrivateKey, name: str, role: str, ttl: int, now: float | None = None) -> tuple[str, int]:
    """(token, expiry as unix time)."""
    if not NAME.match(name) or role not in ROLES:
        raise ValueError("invalid user name or role")
    exp = int(time.time() if now is None else now) + ttl
    payload = b64(json.dumps({"sub": name, "role": role, "exp": exp}, separators=(",", ":")).encode())
    return f"{payload}.{b64(key.sign(payload.encode()))}", exp


def read(key: Ed25519PublicKey, token: str, now: float | None = None) -> User:
    try:
        payload, signature = token.split(".")
        key.verify(unb64(signature), payload.encode())
        claims = json.loads(unb64(payload))
        name, role, exp = claims["sub"], claims["role"], int(claims["exp"])
    except (ValueError, KeyError, TypeError, InvalidSignature):
        raise TokenError("invalid token") from None
    if exp < (time.time() if now is None else now):
        raise TokenError("token expired")
    if not isinstance(name, str) or not NAME.match(name) or role not in ROLES:
        raise TokenError("invalid token")
    return User(name, role)


def user_of(request: Request, asserted_by: tuple[str, ...] = ("gateway",)) -> User | None:
    """The user a signed caller named, or None. Use after require_caller(): the headers are covered by the
    signature it checked, and only callers in `asserted_by` may speak for a user."""
    name, role = request.headers.get(HEADER_USER), request.headers.get(HEADER_ROLE)
    if not name or getattr(request.state, "caller", None) not in asserted_by:
        return None
    if not NAME.match(name) or role not in ROLES:
        return None
    return User(name, role)
