"""Who may call what at the gateway. Pure functions.

Open mode (AUTH_REQUIRED=false, the default): everything works without signing in, as before; a signed-in person
additionally gets private conversations. Required mode: every /api call needs a valid token except signing in
and asking who one is. A token that is sent but not valid is always refused: it is never silently ignored.
"""
from __future__ import annotations

OPEN = {"/api/auth/login", "/api/auth/me"}


def bearer(header: str | None) -> str | None:
    """The token of an `Authorization: Bearer <token>` header, or None when there is no such header."""
    if not header:
        return None
    scheme, _, token = header.partition(" ")
    return token.strip() if scheme.lower() == "bearer" and token.strip() else ""


def needs_login(path: str, signed_in: bool, required: bool) -> bool:
    """Must this request be refused with 401 because nobody is signed in?"""
    return required and not signed_in and path.startswith("/api/") and path not in OPEN
