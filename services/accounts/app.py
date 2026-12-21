"""accounts: the people who can sign in. Checks passwords and issues signed tokens (common.identity).

  POST /login      {username, password} -> {token, expires_at, user}; 401 wrong, 429 locked after repeated failures
  GET  /me         the signed-in user (named by the gateway)
  POST /password   {current, new}: change one's own password
  GET  /users      everyone (admins only)
  POST /users      {name, password, role}: add a user (admins only)

The first start creates the administrator from ADMIN_USER / ADMIN_PASSWORD when there are no users at all.
Tokens are signed with this service's own key; the gateway checks them with the public half, so a request needs
no call here. A token lives TOKEN_TTL_HOURS and cannot be revoked earlier.
"""
from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import Depends, HTTPException, Request
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from pydantic import BaseModel, Field

import passwords
from common import identity
from common.service_auth import keys_dir, require_caller
from common.telemetry import create_app

log = logging.getLogger(__name__)
pool = ConnectionPool(os.environ.get("DB_DSN", ""), open=False, kwargs={"row_factory": dict_row})
TTL = int(float(os.environ.get("TOKEN_TTL_HOURS", "8")) * 3600)
MAX_FAILURES, LOCK = 5, timedelta(minutes=5)
signing: dict[str, Ed25519PrivateKey] = {}
# The same work is done for an unknown user as for a wrong password, so timing does not reveal who exists.
DUMMY_HASH = passwords.hash_password("no-such-user-placeholder")


@asynccontextmanager
async def lifespan(_app):
    key = serialization.load_pem_private_key((keys_dir() / "self" / "private.pem").read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError("the service key is not an Ed25519 private key")
    signing["key"] = key
    pool.open(wait=True, timeout=30)
    first_admin()
    yield
    pool.close()


app = create_app("accounts", lifespan=lifespan)
auth = require_caller()


def first_admin() -> None:
    """With no users at all, create the administrator from the environment."""
    name, password = os.environ.get("ADMIN_USER", "admin"), os.environ.get("ADMIN_PASSWORD", "")
    with pool.connection() as conn:
        if conn.execute("SELECT 1 FROM accounts.users LIMIT 1").fetchone():
            return
        if not identity.NAME.match(name) or passwords.problem(password):
            log.error("no users exist and ADMIN_USER / ADMIN_PASSWORD are not usable: nobody can sign in")
            return
        conn.execute("INSERT INTO accounts.users (name, password_hash, role) VALUES (%s, %s, 'admin') "
                     "ON CONFLICT (name) DO NOTHING", (name, passwords.hash_password(password)))
        log.info("created the first administrator %s", name)


class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=passwords.MAX_LENGTH)


class UserIn(BaseModel):
    name: str = Field(pattern=identity.NAME.pattern, description="lowercase letters, digits, dot, dash, underscore")
    password: str = Field(min_length=passwords.MIN_LENGTH, max_length=passwords.MAX_LENGTH)
    role: Literal["admin", "member"] = "member"


class PasswordIn(BaseModel):
    current: str = Field(min_length=1, max_length=passwords.MAX_LENGTH)
    new: str = Field(min_length=passwords.MIN_LENGTH, max_length=passwords.MAX_LENGTH)


def signed_in(request: Request, _caller: str = Depends(auth)) -> identity.User:
    user = identity.user_of(request)
    if user is None:
        raise HTTPException(status_code=401, detail="sign in first")
    return user


SignedIn = Annotated[identity.User, Depends(signed_in)]


def admin(user: SignedIn) -> identity.User:
    if not user.admin:
        raise HTTPException(status_code=403, detail="administrators only")
    return user


Admin = Annotated[identity.User, Depends(admin)]


@app.post("/login")
def login(body: LoginIn, _caller: str = Depends(auth)) -> dict:
    row, refused = check_password(body)
    if refused is not None:                       # raised after the transaction: the failure count must be kept
        raise refused
    token, exp = identity.issue(signing["key"], row["name"], row["role"], TTL)
    return {"token": token, "expires_at": datetime.fromtimestamp(exp, UTC),
            "user": {"name": row["name"], "role": row["role"]}}


def check_password(body: LoginIn) -> tuple[dict | None, HTTPException | None]:
    """(the user, None) when the password is right, else (None, the refusal). Counts failures and locks."""
    now = datetime.now(UTC)
    with pool.connection() as conn:
        row = conn.execute("SELECT name, password_hash, role, failed_logins, locked_until FROM accounts.users "
                           "WHERE name = %s FOR UPDATE", (body.username,)).fetchone()
        if row is not None and row["locked_until"] is not None and row["locked_until"] > now:
            return None, HTTPException(status_code=429,
                                       detail="too many wrong passwords; try again in a few minutes")
        if passwords.verify(body.password, row["password_hash"] if row else DUMMY_HASH) and row is not None:
            conn.execute("UPDATE accounts.users SET failed_logins = 0, locked_until = NULL WHERE name = %s",
                         (row["name"],))
            return row, None
        if row is not None:
            failures = row["failed_logins"] + 1
            conn.execute("UPDATE accounts.users SET failed_logins = %s, locked_until = %s WHERE name = %s",
                         (0 if failures >= MAX_FAILURES else failures,
                          now + LOCK if failures >= MAX_FAILURES else None, row["name"]))
    return None, HTTPException(status_code=401, detail="wrong user name or password")


@app.get("/me")
def me(user: SignedIn) -> dict:
    with pool.connection() as conn:
        row = conn.execute("SELECT name, role, created_at FROM accounts.users WHERE name = %s",
                           (user.name,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="this account no longer exists")
    return row


@app.post("/password")
def change_password(body: PasswordIn, user: SignedIn) -> dict:
    with pool.connection() as conn:
        row = conn.execute("SELECT password_hash FROM accounts.users WHERE name = %s", (user.name,)).fetchone()
        if row is None or not passwords.verify(body.current, row["password_hash"]):
            raise HTTPException(status_code=401, detail="the current password is wrong")
        conn.execute("UPDATE accounts.users SET password_hash = %s WHERE name = %s",
                     (passwords.hash_password(body.new), user.name))
    return {"name": user.name, "changed": True}


@app.get("/users")
def list_users(_admin: Admin) -> dict:
    with pool.connection() as conn:
        return {"users": conn.execute("SELECT name, role, created_at FROM accounts.users ORDER BY name").fetchall()}


@app.post("/users", status_code=201)
def create_user(body: UserIn, _admin: Admin) -> dict:
    with pool.connection() as conn:
        row = conn.execute(
            """INSERT INTO accounts.users (name, password_hash, role) VALUES (%s, %s, %s)
               ON CONFLICT (name) DO NOTHING RETURNING name, role, created_at""",
            (body.name, passwords.hash_password(body.password), body.role)).fetchone()
    if row is None:
        raise HTTPException(status_code=409, detail=f"user {body.name} already exists")
    return row
