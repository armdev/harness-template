"""Password hashing: scrypt (standard library) with a random salt per password. Pure functions.

Stored form: scrypt$<n>$<r>$<p>$<salt b64>$<hash b64>. The parameters travel with the hash, so they can be raised
later without breaking existing accounts.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os

N, R, P, KEY_LEN = 2**14, 8, 1, 32            # about 16 MB and tens of milliseconds per check
MIN_LENGTH, MAX_LENGTH = 8, 200


def problem(password: object) -> str | None:
    """Why this cannot be a password, or None when it can."""
    if not isinstance(password, str) or not MIN_LENGTH <= len(password) <= MAX_LENGTH:
        return f"a password is {MIN_LENGTH}-{MAX_LENGTH} characters"
    return None


def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or os.urandom(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=N, r=R, p=P, dklen=KEY_LEN)
    return f"scrypt${N}${R}${P}${base64.b64encode(salt).decode()}${base64.b64encode(digest).decode()}"


def verify(password: str, stored: str) -> bool:
    """True when the password matches the stored hash. Never raises on a malformed hash."""
    try:
        scheme, n, r, p, salt, digest = stored.split("$")
        if scheme != "scrypt":
            return False
        expected = base64.b64decode(digest)
        got = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p),
                             dklen=len(expected))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got, expected)
