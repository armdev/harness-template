"""Planner: give a task to someone else."""
import uuid


def test_reassign_a_task(api):
    tag = uuid.uuid4().hex[:8]
    a, b, key = f"asg-{tag}-a", f"asg-{tag}-b", f"A{tag.upper()[:6]}-1"
    for h in (a, b):
        assert api.post("/api/planner/employees", json={"handle": h, "name": h, "role": "Engineer",
                                                        "team": f"asg-{tag}"}).status_code == 200
    assert api.post("/api/planner/tasks", json={"key": key, "title": "T", "severity": "major", "assignee": a,
                                                "estimate_hours": 2}).status_code == 200
    r = api.post(f"/api/planner/tasks/{key}/assignee", json={"assignee": b})
    assert r.status_code == 200 and r.json()["assignee"] == b and r.json()["key"] == key
    assert [t["key"] for t in api.get("/api/planner/tasks", params={"assignee": b}).json()["tasks"]] == [key]
    r = api.post(f"/api/planner/tasks/{key}/assignee", json={"assignee": None})
    assert r.status_code == 200 and r.json()["assignee"] is None
    assert api.post(f"/api/planner/tasks/{key}/assignee", json={"assignee": "nobody-" + tag}).status_code == 422
    assert api.post(f"/api/planner/tasks/{key}/assignee", json={}).status_code == 422
    assert api.post(f"/api/planner/tasks/ZZZ{tag.upper()[:4]}-9/assignee", json={"assignee": a}).status_code == 404
    assert api.post("/api/planner/tasks/not-a-key/assignee", json={"assignee": a}).status_code == 422
