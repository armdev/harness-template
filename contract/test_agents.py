"""Agents: roles (files in agents/roles) that answer a request by working in steps with tools from a catalogue.

Holds with or without a reachable model: without one a run makes the role's fixed tool calls and lists their
results (`source: tools`). So the tests check the roles, the tools and the protocol, never the model's wording.
"""
import json
import uuid

from conftest import eventually

ROLES = {"researcher", "team-lead", "standup", "incident-commander"}


def events(r) -> list[tuple[str, dict]]:
    """Parse a text/event-stream body into (event, data) pairs; comment lines (keep-alives) are skipped."""
    out = []
    for block in r.text.strip().split("\n\n"):
        fields = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line and not line.startswith(":"))
        if "event" in fields:
            out.append((fields["event"], json.loads(fields["data"])))
    return out


def test_roles_are_listed_with_tools_from_the_catalogue(api):
    r = api.get("/api/agents")
    assert r.status_code == 200
    body = r.json()
    assert body["problems"] == []
    roles = {x["name"]: x for x in body["roles"]}
    assert set(roles) >= ROLES
    catalogue = {t["name"] for t in api.get("/api/agents/tools").json()["tools"]}
    for role in roles.values():
        assert set(role) >= {"name", "title", "description", "tools", "max_steps", "examples", "missing_tools"}
        assert role["tools"] and set(role["tools"]) <= catalogue and role["missing_tools"] == []
        assert 1 <= role["max_steps"] <= 12 and role["examples"]
    assert isinstance(body["model"]["configured"], bool)


def test_tools_describe_their_arguments_as_json_schema(api):
    r = api.get("/api/agents/tools")
    assert r.status_code == 200
    tools = {t["name"]: t for t in r.json()["tools"]}
    assert {"search_posts", "get_post", "list_tasks", "get_plan", "list_employees"} <= set(tools)
    search = tools["search_posts"]
    assert search["description"] and search["inputSchema"]["required"] == ["q"]
    assert search["inputSchema"]["properties"]["limit"]["maximum"] == 10
    assert search["inputSchema"]["additionalProperties"] is False


def test_a_run_streams_steps_tool_calls_and_an_answer(api, author):
    word = "zq" + uuid.uuid4().hex[:10]
    post = api.post("/api/posts", json={"title": f"About {word}", "body": f"The {word} runbook.", "author": author,
                                        "tags": ["runbooks"]}).json()
    assert eventually(lambda: any(h["id"] == post["id"] for h in api.get("/api/search", params={"q": word}).json()[
        "hits"]))
    r = api.post("/api/agents/researcher/run", json={"input": word}, timeout=300)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    ev = events(r)
    names = [e for e, _ in ev]
    assert names[-2:] == ["answer", "done"] and names.count("answer") == 1
    assert set(names) <= {"step", "tool", "result", "answer", "done"}
    assert names.count("tool") == names.count("result")
    done = ev[-1][1]
    assert done["role"] == "researcher" and done["source"] in ("model", "tools")
    allowed = {"search_posts", "get_post", "related_posts", "tag_overview"}
    assert {d["name"] for e, d in ev if e == "tool"} <= allowed and set(done["tools"]) <= allowed
    assert isinstance(ev[-2][1]["text"], str) and ev[-2][1]["text"]
    if done["source"] == "tools":                     # no model: the role's fixed search ran, and found the post
        assert done["model"] is None
        results = [d for e, d in ev if e == "result"]
        assert results and results[0]["ok"] and f'"id":{post["id"]}' in results[0]["text"]
        assert f"About {word}" in ev[-2][1]["text"]


def test_a_run_as_one_json_object(api):
    r = api.post("/api/agents/team-lead/run", json={"input": "Who is overloaded?", "stream": False}, timeout=300)
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/json")
    body = r.json()
    assert body["role"] == "team-lead" and body["answer"] and body["source"] in ("model", "tools")
    assert isinstance(body["steps"], list) and body["seconds"] >= 0
    for step in body["steps"]:
        assert step["tool"] in ("list_employees", "list_tasks", "get_plan")
        assert isinstance(step["arguments"], dict) and isinstance(step["ok"], bool) and "result" in step


def test_run_errors(api):
    assert api.post("/api/agents/no-such-role/run", json={"input": "x"}).status_code == 404
    assert api.post("/api/agents/researcher/run", json={"input": ""}).status_code == 422
    assert api.post("/api/agents/researcher/run", json={"input": "x" * 2001}).status_code == 422
    assert api.post("/api/agents/researcher/run", json={}).status_code == 422
    assert api.post("/api/agents/Bad_Role/run", json={"input": "x"}).status_code == 422
