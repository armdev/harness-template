"""The agent's memory: conversations and their runs in Postgres (schema `agent`).

A conversation belongs to one role, and to the person who started it when they were signed in (`owner`): only
they and administrators see it. A conversation without an owner is open to everyone.
Its finished runs, oldest first, are what the next run reads as history.
A run that proposed a change waits in `awaiting_approval`; deciding it is one guarded UPDATE, so a change is
applied at most once however many times the decision is sent.
"""
from __future__ import annotations

import uuid

from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool


def new_id() -> str:
    return str(uuid.uuid4())


def conversation(pool: ConnectionPool, conversation_id: str) -> dict | None:
    with pool.connection() as conn:
        return conn.execute("SELECT id::text, role, title, origin, owner, created_at, updated_at "
                            "FROM agent.conversations WHERE id = %s", (conversation_id,)).fetchone()


def conversations(pool: ConnectionPool, role: str | None, limit: int, scheduled: bool | None = None,
                  viewer: str | None = None, see_all: bool = False) -> list[dict]:
    """Newest first. scheduled: True = only those a schedule started, False = only the others, None = all.
    Only what the viewer may see: conversations without an owner, their own, or everything with see_all."""
    with pool.connection() as conn:
        return conn.execute(
            """SELECT c.id::text, c.role, c.title, c.origin, c.owner, c.created_at, c.updated_at,
                      (SELECT count(*) FROM agent.runs r WHERE r.conversation_id = c.id) AS runs
                 FROM agent.conversations c
                WHERE (%s::text IS NULL OR c.role = %s)
                  AND (%s::boolean IS NULL OR COALESCE(c.origin LIKE 'schedule:%%', false) = %s)
                  AND (%s::boolean OR c.owner IS NULL OR c.owner = %s)
                ORDER BY c.updated_at DESC LIMIT %s""",
            (role, role, scheduled, scheduled, see_all, viewer, limit)).fetchall()


def runs(pool: ConnectionPool, conversation_id: str) -> list[dict]:
    with pool.connection() as conn:
        return conn.execute(
            """SELECT id::text, role, input, answer, steps, source, model, seconds::float AS seconds, status, pending,
                      decision, created_at
                 FROM agent.runs WHERE conversation_id = %s ORDER BY created_at, id""", (conversation_id,)).fetchall()


def run(pool: ConnectionPool, run_id: str) -> dict | None:
    with pool.connection() as conn:
        return conn.execute(
            """SELECT id::text, conversation_id::text, role, input, answer, status, pending, decision
                 FROM agent.runs WHERE id = %s""", (run_id,)).fetchone()


def save(pool: ConnectionPool, conversation_id: str, role: str, user_input: str, record: dict,
         origin: str | None = None, owner: str | None = None) -> str:
    """Store a finished run (creating its conversation on the first one); returns the run id."""
    run_id = new_id()
    with pool.connection() as conn:
        conn.execute(
            """INSERT INTO agent.conversations (id, role, title, origin, owner) VALUES (%s, %s, %s, %s, %s)
               ON CONFLICT (id) DO UPDATE SET updated_at = now()""",
            (conversation_id, role, " ".join(user_input.split())[:80], origin, owner))
        conn.execute(
            """INSERT INTO agent.runs (id, conversation_id, role, input, answer, steps, source, model, seconds,
                                      status, pending) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            (run_id, conversation_id, role, user_input, record["answer"], Jsonb(record["steps"]), record["source"],
             record.get("model"), record.get("seconds", 0),
             "awaiting_approval" if record.get("pending") else "done",
             Jsonb(record["pending"]) if record.get("pending") else None))
    return run_id


def claim(pool: ConnectionPool, run_id: str, approve: bool) -> dict | None:
    """Take the pending change of a run for deciding: the row, or None when it is not waiting (already decided,
    or never proposed anything). Rejecting finishes it here; approving leaves it `applying` for finish()."""
    with pool.connection() as conn:
        return conn.execute(
            """UPDATE agent.runs SET status = %s, decision = %s
                WHERE id = %s AND status = 'awaiting_approval'
            RETURNING id::text, conversation_id::text, role, pending""",
            ("applying" if approve else "rejected", None if approve else Jsonb({"approved": False}),
             run_id)).fetchone()


def finish(pool: ConnectionPool, run_id: str, ok: bool, result: str) -> None:
    with pool.connection() as conn:
        conn.execute("UPDATE agent.runs SET status = %s, decision = %s WHERE id = %s AND status = 'applying'",
                     ("approved" if ok else "failed", Jsonb({"approved": True, "ok": ok, "result": result}), run_id))


# ------------------------------------------------------------------ schedules
def schedule_state(pool: ConnectionPool) -> dict[str, dict]:
    with pool.connection() as conn:
        rows = conn.execute("SELECT name, last_run_at, last_status, last_run_id::text, last_conversation_id::text "
                            "FROM agent.schedules").fetchall()
    return {r["name"]: r for r in rows}


def claim_schedule(pool: ConnectionPool, name: str, seen_last_run_at) -> bool:
    """Take this firing of the schedule: true for exactly one caller per `seen_last_run_at` (None = never ran)."""
    with pool.connection() as conn:
        if seen_last_run_at is None:
            return conn.execute(
                """INSERT INTO agent.schedules (name, last_run_at) VALUES (%s, now())
                   ON CONFLICT (name) DO NOTHING""", (name,)).rowcount == 1
        return conn.execute(
            """UPDATE agent.schedules SET last_run_at = now(), last_status = 'running'
                WHERE name = %s AND last_run_at = %s""", (name, seen_last_run_at)).rowcount == 1


def finish_schedule(pool: ConnectionPool, name: str, status: str, run_id: str | None,
                    conversation_id: str | None) -> None:
    with pool.connection() as conn:
        conn.execute(
            """UPDATE agent.schedules SET last_status = %s, last_run_id = COALESCE(%s, last_run_id),
                      last_conversation_id = COALESCE(%s, last_conversation_id) WHERE name = %s""",
            (status, run_id, conversation_id, name))
