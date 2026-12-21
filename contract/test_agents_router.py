"""The router picks the role for a request, and schedules run roles in the background.

Holds with or without a reachable model: the router decides by keywords first, and a run without a model answers
with the role's tool results.
"""
import json
import uuid


def events(r) -> list[tuple[str, dict]]:
    out = []
    for block in r.text.strip().split("\n\n"):
        fields = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line and not line.startswith(":"))
        if "event" in fields:
            out.append((fields["event"], json.loads(fields["data"])))
    return out


def routed(api, text, **extra):
    r = api.post("/api/agents/run", json={"input": text, "stream": False, **extra}, timeout=300)
    assert r.status_code == 200, r.text
    return r.json()


def test_keywords_pick_the_role_and_the_stream_says_so_first(api):
    r = api.post("/api/agents/run", json={"input": "Who is overloaded this week?"}, timeout=300)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    ev = events(r)
    assert ev[0] == ("route", {"role": "team-lead", "by": "keywords", "keywords": ["overloaded"]})
    assert ev[-1][0] == "done" and ev[-1][1]["role"] == "team-lead"
    assert [e for e, _ in ev].count("route") == 1


def test_each_shipped_role_is_reachable_by_its_keywords(api):
    cards = {r["name"]: r for r in api.get("/api/agents").json()["roles"]}
    assert all(isinstance(c["route"], list) for c in cards.values())
    for text, role in (("Stand-up for nobody.special", "standup"), ("What are today's incidents?",
                                                                    "incident-commander"),
                       ("Explain the difference between debit and credit cards", "researcher")):
        body = routed(api, text)
        assert body["role"] == role and body["route"]["by"] == "keywords", text
        assert set(body["route"]["keywords"]) <= set(cards[role]["route"])


def test_without_matching_keywords_a_known_role_still_answers(api):
    body = routed(api, "zzqx " + uuid.uuid4().hex[:8])
    names = {r["name"] for r in api.get("/api/agents").json()["roles"]}
    assert body["role"] in names and body["route"]["by"] in ("model", "default") and body["answer"]


def test_a_continued_conversation_keeps_its_role(api):
    first = routed(api, "Who is overloaded this week?")
    again = routed(api, "Please explain the difference", conversation_id=first["conversation_id"])
    assert again["role"] == "team-lead" and again["route"] == {"role": "team-lead", "by": "conversation"}
    assert again["conversation_id"] == first["conversation_id"]
    conv = api.get(f"/api/agents/conversations/{first['conversation_id']}").json()
    assert conv["origin"] == "router" and len(conv["runs"]) == 2
    assert api.post("/api/agents/run", json={"input": "x", "conversation_id": str(uuid.uuid4())}).status_code == 404
    assert api.post("/api/agents/run", json={"input": ""}).status_code == 422


def test_schedules_are_listed_with_their_state(api):
    r = api.get("/api/agents/schedules")
    assert r.status_code == 200
    body = r.json()
    assert body["problems"] == [] and isinstance(body["running"], bool)
    by = {s["name"]: s for s in body["schedules"]}
    assert {"morning-overload", "incident-watch"} <= set(by)
    morning = by["morning-overload"]
    assert set(morning) >= {"name", "role", "input", "when", "enabled", "role_exists", "last_run_at", "last_status",
                            "last_conversation_id", "next_run_at"}
    assert morning["role"] == "team-lead" and morning["when"] == "daily at 08:30 UTC, Monday to Friday"
    assert morning["enabled"] is True and morning["role_exists"] is True
    assert by["incident-watch"]["enabled"] is False and by["incident-watch"]["next_run_at"] is None


def test_running_a_schedule_stores_a_read_only_conversation(api):
    r = api.post("/api/agents/schedules/morning-overload/run", timeout=300)
    assert r.status_code == 200, r.text
    run = r.json()
    assert run["schedule"] == "morning-overload" and run["role"] == "team-lead" and run["status"] == "done"
    assert run["answer"] and "pending" not in run                     # nobody is there to approve: no proposals
    conv = api.get(f"/api/agents/conversations/{run['conversation_id']}").json()
    assert conv["origin"] == "schedule:morning-overload" and conv["runs"][0]["id"] == run["run_id"]
    assert conv["runs"][0]["status"] == "done"
    state = {s["name"]: s for s in api.get("/api/agents/schedules").json()["schedules"]}["morning-overload"]
    assert state["last_status"] == "done" and state["last_conversation_id"] == run["conversation_id"]
    assert state["last_run_at"]
    scheduled = api.get("/api/agents/conversations", params={"scheduled": True, "limit": 100}).json()["conversations"]
    others = api.get("/api/agents/conversations", params={"scheduled": False, "limit": 100}).json()["conversations"]
    assert run["conversation_id"] in {c["id"] for c in scheduled}
    assert all(c["origin"].startswith("schedule:") for c in scheduled)
    assert run["conversation_id"] not in {c["id"] for c in others}
    assert api.post("/api/agents/schedules/no-such-schedule/run").status_code == 404
    assert api.post("/api/agents/schedules/Bad_Name/run").status_code == 422
