"""Accounts: signing in, and what it protects.

The API is open by default (AUTH_REQUIRED=false): everything works without signing in, as the other contract
tests show. A signed-in person's agent conversations are private: only they and administrators can read them,
continue them or decide the changes they propose. A token that is sent but not valid is always refused.
"""
import os
import uuid

import pytest

ADMIN = {"username": os.environ.get("ADMIN_USER", "admin"), "password": os.environ.get("ADMIN_PASSWORD", "admin-dev")}


def login(api, username, password):
    r = api.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return {"authorization": f"Bearer {r.json()['token']}"}


@pytest.fixture(scope="module")
def admin(api):
    return login(api, **ADMIN)


@pytest.fixture()
def member(api, admin):
    """A fresh member: (name, headers, password)."""
    name, password = "u" + uuid.uuid4().hex[:10], "pw-" + uuid.uuid4().hex
    r = api.post("/api/users", json={"name": name, "password": password}, headers=admin)
    assert r.status_code == 201, r.text
    assert r.json()["name"] == name and r.json()["role"] == "member" and "password" not in r.text
    return name, login(api, name, password), password


def run(api, headers, role="researcher", text="anything", **extra):
    r = api.post(f"/api/agents/{role}/run", json={"input": text, "stream": False, **extra}, headers=headers,
                 timeout=300)
    assert r.status_code == 200, r.text
    return r.json()


def test_login_gives_a_token_and_me_says_who_i_am(api, admin):
    r = api.post("/api/auth/login", json=ADMIN)
    body = r.json()
    assert set(body) == {"token", "expires_at", "user"} and body["user"] == {"name": ADMIN["username"], "role": "admin"}
    me = api.get("/api/auth/me", headers=admin).json()
    assert me["user"] == {"name": ADMIN["username"], "role": "admin"} and me["auth_required"] is False
    assert api.get("/api/auth/me").json() == {"user": None, "auth_required": False}


def test_wrong_credentials_and_bad_tokens_are_refused(api, member):
    name, headers, _password = member
    assert api.post("/api/auth/login", json={"username": name, "password": "not-the-password"}).status_code == 401
    r = api.post("/api/auth/login", json={"username": "nobody-" + uuid.uuid4().hex[:6], "password": "whatever-pw"})
    assert r.status_code == 401 and r.json()["detail"] == "wrong user name or password"   # the same for both
    assert api.post("/api/auth/login", json={"username": name}).status_code == 422
    token = headers["authorization"]
    for bad in ("Bearer x.y", "Bearer " + token[7:-3] + "AAA", "Bearer", "Basic abc"):
        assert api.get("/api/auth/me", headers={"authorization": bad}).status_code == 401, bad
        assert api.get("/api/posts/1", headers={"authorization": bad}).status_code == 401, bad   # never ignored


def test_repeated_wrong_passwords_lock_the_account(api, member):
    name, _headers, password = member
    for _ in range(5):
        assert api.post("/api/auth/login", json={"username": name, "password": "wrong-password"}).status_code == 401
    locked = api.post("/api/auth/login", json={"username": name, "password": password})
    assert locked.status_code == 429 and "try again" in locked.json()["detail"]      # even the right password
    ghost = "ghost-" + uuid.uuid4().hex[:8]                                           # a name nobody has
    codes = [api.post("/api/auth/login", json={"username": ghost, "password": "wrong-password"}).status_code
             for _ in range(6)]
    assert codes == [401] * 5 + [429]                 # throttled exactly like a real one: no telling who exists


def test_a_client_cannot_name_itself_a_user_with_headers(api):
    forged = {"X-User": ADMIN["username"], "X-User-Role": "admin"}
    assert api.get("/api/users", headers=forged).status_code == 401
    assert api.get("/api/auth/me", headers=forged).json()["user"] is None


def test_only_admins_manage_users(api, admin, member):
    name, headers, _password = member
    new = {"name": "u" + uuid.uuid4().hex[:10], "password": "a-long-password"}
    assert api.post("/api/users", json=new).status_code == 401                       # not signed in
    assert api.post("/api/users", json=new, headers=headers).status_code == 403      # a member
    assert api.get("/api/users", headers=headers).status_code == 403
    assert api.get("/api/users").status_code == 401
    listed = api.get("/api/users", headers=admin)
    assert listed.status_code == 200 and name in {u["name"] for u in listed.json()["users"]}
    assert all(set(u) == {"name", "role", "created_at"} for u in listed.json()["users"])
    assert api.post("/api/users", json={"name": name, "password": "a-long-password"}, headers=admin).status_code == 409
    for bad in ({"name": "Has Space", "password": "a-long-password"}, {"name": "ok-name", "password": "short"},
                {"name": "ok-name", "password": "a-long-password", "role": "root"}):
        assert api.post("/api/users", json=bad, headers=admin).status_code == 422


def test_changing_my_password(api, member):
    name, headers, old = member
    new = "new-" + uuid.uuid4().hex
    assert api.post("/api/auth/password", json={"current": "wrong-current", "new": new},
                    headers=headers).status_code == 401
    assert api.post("/api/auth/password", json={"current": old, "new": new}).status_code == 401   # not signed in
    assert api.post("/api/auth/password", json={"current": old, "new": "short"}, headers=headers).status_code == 422
    assert api.post("/api/auth/password", json={"current": old, "new": new}, headers=headers).status_code == 200
    assert api.post("/api/auth/login", json={"username": name, "password": old}).status_code == 401
    assert api.post("/api/auth/login", json={"username": name, "password": new}).status_code == 200


def test_a_signed_in_persons_conversation_is_private(api, admin, member):
    name, mine, _password = member
    body = run(api, mine)
    cid = body["conversation_id"]
    conv = api.get(f"/api/agents/conversations/{cid}", headers=mine)
    assert conv.status_code == 200 and conv.json()["owner"] == name
    assert api.get(f"/api/agents/conversations/{cid}").status_code == 404            # not signed in
    listed = api.get("/api/agents/conversations", params={"limit": 100}).json()["conversations"]
    assert cid not in {c["id"] for c in listed}
    mine_listed = api.get("/api/agents/conversations", params={"limit": 100}, headers=mine).json()["conversations"]
    assert cid in {c["id"] for c in mine_listed}
    assert api.get(f"/api/agents/conversations/{cid}", headers=admin).status_code == 200   # an administrator may
    r = api.post("/api/agents/researcher/run", json={"input": "more", "conversation_id": cid})
    assert r.status_code == 404                                                       # nor continue it
    assert run(api, mine, text="more", conversation_id=cid)["conversation_id"] == cid


def test_another_member_cannot_read_or_decide(api, admin, member):
    _name, mine, _password = member
    second = "u" + uuid.uuid4().hex[:10]
    r = api.post("/api/users", json={"name": second, "password": "second-password"}, headers=admin)
    assert r.status_code == 201
    theirs = login(api, second, "second-password")
    tag = uuid.uuid4().hex[:8]
    handle, key = f"acc-{tag}", f"C{tag.upper()[:6]}-1"
    assert api.post("/api/planner/employees", json={"handle": handle, "name": "Acc", "role": "Engineer",
                                                    "team": f"acc-{tag}"}).status_code == 200
    assert api.post("/api/planner/tasks", json={"key": key, "title": "T", "severity": "minor", "assignee": handle,
                                                "estimate_hours": 1}).status_code == 200
    body = run(api, mine, role="task-desk", text=f"Close {key}")
    assert api.get(f"/api/agents/conversations/{body['conversation_id']}", headers=theirs).status_code == 404
    if body["source"] == "tools":
        assert body.get("pending")
    if body.get("pending") != {"tool": "set_task_status", "arguments": {"key": key, "status": "done"}}:
        pytest.skip("the model did not propose exactly this change; nothing to decide")
    decision = f"/api/agents/runs/{body['run_id']}/decision"
    assert api.post(decision, json={"approve": True}, headers=theirs).status_code == 404   # someone else
    assert api.post(decision, json={"approve": True}).status_code == 404                   # not signed in
    assert api.get(f"/api/planner/tasks/{key}").json()["status"] == "todo"
    assert api.post(decision, json={"approve": True}, headers=mine).status_code == 200     # the owner
    assert api.get(f"/api/planner/tasks/{key}").json()["status"] == "done"


def test_without_signing_in_conversations_stay_open(api, member):
    _name, mine, _password = member
    body = run(api, {})
    conv = api.get(f"/api/agents/conversations/{body['conversation_id']}")
    assert conv.status_code == 200 and conv.json()["owner"] is None
    assert api.get(f"/api/agents/conversations/{body['conversation_id']}", headers=mine).status_code == 200
