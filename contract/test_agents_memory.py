"""Agents remember and may propose changes: every run is stored, a conversation continues with `conversation_id`,
and a tool that changes data is only ever proposed: a person approves or rejects the exact call.

Holds with or without a reachable model. Without one the `task-desk` role proposes closing the task named last in
the request, so the approval flow is exercised either way; what a model would word differently is never checked.
"""
import uuid

import pytest


@pytest.fixture()
def task(api):
    """A fresh employee with one open task."""
    tag = uuid.uuid4().hex[:8]
    handle, key = f"mem-{tag}", f"M{tag.upper()[:6]}-1"
    assert api.post("/api/planner/employees", json={"handle": handle, "name": "Mem", "role": "Engineer",
                                                    "team": f"mem-{tag}"}).status_code == 200
    assert api.post("/api/planner/tasks", json={"key": key, "title": "Rotate the keys", "severity": "minor",
                                                "assignee": handle, "estimate_hours": 1}).status_code == 200
    return {"key": key, "handle": handle}


def run(api, role, text, **extra):
    r = api.post(f"/api/agents/{role}/run", json={"input": text, "stream": False, **extra}, timeout=300)
    assert r.status_code == 200, r.text
    return r.json()


def status_of(api, key):
    return api.get(f"/api/planner/tasks/{key}").json()["status"]


def test_runs_are_stored_and_a_conversation_continues(api):
    word = "zq" + uuid.uuid4().hex[:8]
    first = run(api, "researcher", f"What do we know about {word}?")
    cid = first["conversation_id"]
    assert uuid.UUID(cid) and uuid.UUID(first["run_id"])
    second = run(api, "researcher", "And what else?", conversation_id=cid)
    assert second["conversation_id"] == cid and second["run_id"] != first["run_id"]
    r = api.get(f"/api/agents/conversations/{cid}")
    assert r.status_code == 200
    conv = r.json()
    assert conv["role"] == "researcher" and word in conv["title"]
    assert [x["input"] for x in conv["runs"]] == [f"What do we know about {word}?", "And what else?"]
    stored = conv["runs"][0]
    assert stored["id"] == first["run_id"] and stored["answer"] == first["answer"] and stored["status"] == "done"
    assert set(stored) >= {"id", "role", "input", "answer", "steps", "source", "model", "seconds", "status",
                           "pending", "decision", "created_at"}
    listed = api.get("/api/agents/conversations", params={"role": "researcher", "limit": 100}).json()
    mine = next(c for c in listed["conversations"] if c["id"] == cid)
    assert mine["runs"] == 2 and mine["role"] == "researcher"


def test_conversation_errors(api):
    cid = run(api, "researcher", "anything")["conversation_id"]
    r = api.post("/api/agents/standup/run", json={"input": "x", "conversation_id": cid})
    assert r.status_code == 409 and "researcher" in r.text                       # a conversation has one role
    unknown = str(uuid.uuid4())
    assert api.post("/api/agents/researcher/run", json={"input": "x", "conversation_id": unknown}).status_code == 404
    assert api.post("/api/agents/researcher/run", json={"input": "x", "conversation_id": "nope"}).status_code == 422
    assert api.get(f"/api/agents/conversations/{unknown}").status_code == 404
    assert api.get("/api/agents/conversations/nope").status_code == 422
    assert api.get("/api/agents/conversations", params={"limit": 0}).status_code == 422


def test_writing_tools_are_marked_and_need_a_role_that_allows_them(api):
    tools = {t["name"]: t for t in api.get("/api/agents/tools").json()["tools"]}
    assert tools["set_task_status"]["writes"] is True and tools["reassign_task"]["writes"] is True
    assert tools["search_posts"]["writes"] is False
    roles = {r["name"]: r for r in api.get("/api/agents").json()["roles"]}
    assert roles["task-desk"]["allow_writes"] is True and roles["researcher"]["allow_writes"] is False
    writing = {n for n, t in tools.items() if t["writes"]}
    for role in roles.values():
        assert role["unallowed_writes"] == []
        assert role["allow_writes"] or not (set(role["tools"]) & writing), role["name"]


def test_a_change_is_proposed_then_applied_once_on_approval(api, task):
    body = run(api, "task-desk", f"Close {task['key']}")
    assert status_of(api, task["key"]) == "todo"                      # a run never changes data by itself
    if body["source"] == "tools":                                     # no model: the role's fixed proposal
        assert body.get("pending")
    if not body.get("pending"):
        pytest.skip("the model did not propose the change; nothing to approve")
    assert body["pending"] == {"tool": "set_task_status", "arguments": {"key": task["key"], "status": "done"}}
    assert "Nothing has been changed yet" in body["answer"]
    stored = api.get(f"/api/agents/conversations/{body['conversation_id']}").json()["runs"][-1]
    assert stored["status"] == "awaiting_approval" and stored["pending"] == body["pending"]

    r = api.post(f"/api/agents/runs/{body['run_id']}/decision", json={"approve": True})
    assert r.status_code == 200, r.text
    decided = r.json()
    assert decided["status"] == "approved" and decided["pending"] == body["pending"]
    assert task["key"] in decided["result"]
    assert status_of(api, task["key"]) == "done"
    again = api.post(f"/api/agents/runs/{body['run_id']}/decision", json={"approve": True})
    assert again.status_code == 409 and "approved" in again.text      # decided once
    stored = api.get(f"/api/agents/conversations/{body['conversation_id']}").json()["runs"][-1]
    assert stored["status"] == "approved" and stored["decision"]["ok"] is True


def test_a_rejected_change_is_not_applied(api, task):
    body = run(api, "task-desk", f"Close {task['key']}")
    if not body.get("pending"):
        assert body["source"] == "model"
        pytest.skip("the model did not propose the change; nothing to reject")
    r = api.post(f"/api/agents/runs/{body['run_id']}/decision", json={"approve": False})
    assert r.status_code == 200 and r.json()["status"] == "rejected"
    assert status_of(api, task["key"]) == "todo"
    assert api.post(f"/api/agents/runs/{body['run_id']}/decision", json={"approve": True}).status_code == 409
    assert status_of(api, task["key"]) == "todo"


def test_decision_errors(api):
    body = run(api, "researcher", "anything")
    r = api.post(f"/api/agents/runs/{body['run_id']}/decision", json={"approve": True})
    assert r.status_code == 409 and "done" in r.text                  # this run proposed nothing
    assert api.post(f"/api/agents/runs/{uuid.uuid4()}/decision", json={"approve": True}).status_code == 404
    assert api.post("/api/agents/runs/nope/decision", json={"approve": True}).status_code == 422
    assert api.post(f"/api/agents/runs/{body['run_id']}/decision", json={}).status_code == 422
