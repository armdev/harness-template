"""One service talks to the language model: the agent service. Chat and the planner's re-plan reach it there, with
their prompts as pipeline roles (files in agents/roles), and every generation waits in one queue.

Holds with or without a reachable model.
"""


def test_the_model_is_described_in_one_place(api):
    r = api.get("/api/agents/model")
    assert r.status_code == 200
    m = r.json()
    assert set(m) == {"name", "configured", "reachable", "think", "waiting"}
    assert isinstance(m["configured"], bool) and isinstance(m["reachable"], bool) and isinstance(m["think"], bool)
    assert isinstance(m["waiting"], int) and m["waiting"] >= 0
    planner = api.get("/api/planner/status").json()["model"]                   # the planner reports the same model
    assert (planner["name"], planner["configured"], planner["think"]) == (m["name"], m["configured"], m["think"])


def test_pipeline_prompts_are_listed_apart_from_the_agents(api):
    body = api.get("/api/agents").json()
    pipelines = {p["name"]: p for p in body["pipelines"]}
    assert {"chat", "replan"} <= set(pipelines)
    assert all(set(p) == {"name", "title", "description"} and p["description"] for p in pipelines.values())
    assert not set(pipelines) & {r["name"] for r in body["roles"]}             # not offered as agents to run


def test_a_pipeline_prompt_is_not_an_agent_to_run_or_route_to(api):
    r = api.post("/api/agents/chat/run", json={"input": "hello"})
    assert r.status_code == 409 and "pipeline" in r.json()["detail"]
    routed = api.post("/api/agents/run", json={"input": "chat replan hello", "stream": False}, timeout=300).json()
    assert routed["role"] not in ("chat", "replan")
