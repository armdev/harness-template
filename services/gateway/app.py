"""gateway: the public HTTP API. Holds no data; every call goes to an internal service, signed as `gateway`.

It is also where a person is recognised: a `Authorization: Bearer <token>` header is checked against the accounts
service's public key (common.identity), and the user then travels, signed, with every forwarded call. Without
AUTH_REQUIRED the API stays open and signing in only adds private conversations; with it, every /api call needs
a valid token (auth.py)."""
from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from datetime import date
from typing import Annotated, Literal
from uuid import UUID

import httpx
from cryptography.hazmat.primitives import serialization
from fastapi import Body, Depends, HTTPException, Path, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse

import auth
from common import identity
from common.relay import relay
from common.service_auth import SignedClient, keys_dir
from common.telemetry import create_app

log = logging.getLogger(__name__)
clients: dict[str, SignedClient] = {}
AUTH_REQUIRED = os.environ.get("AUTH_REQUIRED", "false").lower() == "true"
accounts_key: dict = {}


async def authenticate(request: Request) -> None:
    """Runs before every route: recognise the person (or refuse a bad token), and ask for a login where needed."""
    token = auth.bearer(request.headers.get("authorization"))
    user = None
    if token is not None:
        try:
            if "key" not in accounts_key:
                accounts_key["key"] = serialization.load_pem_public_key(
                    (keys_dir() / "public" / "accounts.pem").read_bytes())
            user = identity.read(accounts_key["key"], token)
        except (identity.TokenError, OSError, ValueError):
            raise HTTPException(status_code=401, detail="invalid or expired token; sign in again",
                                headers={"WWW-Authenticate": "Bearer"}) from None
    identity.current.set(user)
    if auth.needs_login(request.url.path, user is not None, AUTH_REQUIRED):
        raise HTTPException(status_code=401, detail="sign in first: POST /api/auth/login",
                            headers={"WWW-Authenticate": "Bearer"})


@asynccontextmanager
async def lifespan(_app):
    clients["content"] = SignedClient(os.environ["CONTENT_URL"])
    clients["search"] = SignedClient(os.environ["SEARCH_URL"])
    clients["notify"] = SignedClient(os.environ["NOTIFY_URL"])
    clients["graph"] = SignedClient(os.environ["GRAPH_URL"])
    clients["chat"] = SignedClient(os.environ["CHAT_URL"])
    clients["planner"] = SignedClient(os.environ["PLANNER_URL"])
    clients["agent"] = SignedClient(os.environ["AGENT_URL"])
    clients["accounts"] = SignedClient(os.environ["ACCOUNTS_URL"])
    yield
    for c in clients.values():
        c.close()
        await c.aclose()


app = create_app("gateway", lifespan=lifespan, dependencies=[Depends(authenticate)], description=(
    "Public API of air-harness. Every call is forwarded, signed as `gateway`, to the service that owns the data. "
    "The contract suite in `contract/` is the specification of this API."))

CHAT_EXAMPLE = {"messages": [{"role": "user", "content": "How do consumers avoid processing an event twice?"}]}
EMPLOYEE_EXAMPLE = {"handle": "anna.petrosyan", "name": "Anna Petrosyan", "role": "Backend engineer",
                    "team": "Payments", "capacity_hours": 6}
TASK_EXAMPLE = {"key": "PAY-101", "title": "Card authorisations time out at peak", "severity": "blocker",
                "status": "in_progress", "assignee": "anna.petrosyan", "estimate_hours": 6, "due": "2030-01-08",
                "depends_on": [], "description": "p99 of the authorisation call is above 2 s between 12:00 and 14:00."}
MEETING_EXAMPLE = {"id": "pay-standup-2030-01-07", "title": "Payments stand-up", "starts_at": "2030-01-07T09:30:00",
                   "ends_at": "2030-01-07T09:45:00", "organizer": "anna.petrosyan", "attendees": ["anna.petrosyan"]}
AI_EXAMPLE = {"instruction": "I am off on Friday; security findings first.", "days": 5}
HANDLE = r"^[A-Za-z0-9._-]{1,64}$"
KEY = r"^[A-Z][A-Z0-9]{1,9}-[0-9]{1,6}$"
Severity = Literal["blocker", "critical", "major", "minor", "trivial"]
POST_EXAMPLE = {"title": "Hello air-harness", "body": "My first post, searchable in a second.", "author": "me",
                "tags": ["intro"]}


async def forward(service: str, method: str, path: str, **kw) -> Response:
    try:
        r = await run_in_threadpool(clients[service].request, method, path, **kw)
    except httpx.HTTPError as e:
        log.warning("upstream %s unavailable: %s", service, type(e).__name__)
        raise HTTPException(status_code=502, detail=f"{service} unavailable") from None
    return Response(content=r.content, status_code=r.status_code,
                    media_type=r.headers.get("content-type", "application/json"))


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse("/docs")


@app.post("/api/posts", status_code=201, summary="Create a post (validated and stored by content)")
async def create_post(post: dict = Body(examples=[POST_EXAMPLE])) -> Response:  # noqa: B008 — FastAPI idiom
    return await forward("content", "POST", "/posts", json=post)


@app.get("/api/posts", summary="List one author's posts, newest first")
async def list_posts(author: str = Query(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._-]+$"),
                     limit: int = Query(20, ge=1, le=50),
                     before: int | None = Query(None, ge=1, le=2**63 - 1,
                                                description="next page: the id of the last post seen")) -> Response:
    if before:
        return await forward("content", "GET", "/posts", params={"author": author, "limit": limit, "before": before})
    return await forward("content", "GET", "/posts", params={"author": author, "limit": limit})


@app.get("/api/posts/{post_id}", summary="Read a post")
async def get_post(post_id: int) -> Response:
    return await forward("content", "GET", f"/posts/{post_id}")


@app.get("/api/search", summary="Full-text search over posts (indexed asynchronously via Kafka)")
async def search(q: str = Query(min_length=1, max_length=200), author: str | None = None,
                 tag: str | None = Query(None, pattern=r"^[a-z0-9-]{1,32}$"),
                 limit: int = Query(10, ge=1, le=50)) -> Response:
    params = {"q": q, "limit": limit} | ({"author": author} if author else {}) | ({"tag": tag} if tag else {})
    return await forward("search", "GET", "/search", params=params)


@app.get("/api/notifications", summary="Notifications recorded for an author's posts, newest first")
async def notifications(author: str = Query(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._-]+$"),
                        limit: int = Query(20, ge=1, le=50)) -> Response:
    return await forward("notify", "GET", "/outbox", params={"author": author, "limit": limit})


@app.get("/api/posts/{post_id}/related",
         summary="Posts related through shared tags or the same author (knowledge graph)")
async def related_posts(post_id: int, limit: int = Query(10, ge=1, le=50)) -> Response:
    return await forward("graph", "GET", f"/related/{post_id}", params={"limit": limit})


@app.get("/api/tags/{tag}", summary="A tag in the knowledge graph: how many posts carry it, which tags appear with it")
async def tag_neighbourhood(tag: str = Path(pattern=r"^[a-z0-9-]{1,32}$"),
                            limit: int = Query(10, ge=1, le=50)) -> Response:
    return await forward("graph", "GET", f"/tags/{tag}", params={"limit": limit})


@app.get("/api/tags/{tag}/posts", summary="The newest posts carrying a tag (knowledge graph)")
async def tag_posts(tag: str = Path(pattern=r"^[a-z0-9-]{1,32}$"), limit: int = Query(20, ge=1, le=50)) -> Response:
    return await forward("graph", "GET", f"/tags/{tag}/posts", params={"limit": limit})


@app.get("/api/graph/overview",
         summary="The knowledge graph at a glance: sizes, biggest tags and authors, how the top tags co-occur")
async def graph_overview(limit: int = Query(10, ge=1, le=50)) -> Response:
    return await forward("graph", "GET", "/overview", params={"limit": limit})


@app.post("/api/chat", summary="Ask a question; the answer cites posts and streams as server-sent events",
          description="Fixed pipeline: search finds posts matching the question, the knowledge graph adds their "
                      "closest neighbours, a language model answers from them citing `[#id]`. Events: `sources` "
                      "(first), `token` (the answer, piece by piece), `done` (`citations`, `model`), `error`.")
async def chat(body: dict = Body(examples=[CHAT_EXAMPLE])) -> Response:  # noqa: B008 — FastAPI idiom
    return await relay(clients["chat"], "POST", "/chat", service="chat", json=body)


# ------------------------------------------------------------------ planner: employees, tasks, meetings, plans
def given(**params) -> dict:
    return {k: v for k, v in params.items() if v is not None}


@app.post("/api/planner/employees", summary="Add or update an employee (by handle)")
async def upsert_employee(body: Annotated[dict, Body(examples=[EMPLOYEE_EXAMPLE])]) -> Response:
    return await forward("planner", "POST", "/employees", json=body)


@app.get("/api/planner/employees", summary="Employees with their load: open work, overdue, urgent, meeting hours")
async def list_employees(team: str | None = Query(None, min_length=1, max_length=64),
                         start: date | None = None) -> Response:
    return await forward("planner", "GET", "/employees", params=given(team=team, start=start))


@app.post("/api/planner/tasks", summary="Add or update a Jira-style task (by key)")
async def upsert_task(body: Annotated[dict, Body(examples=[TASK_EXAMPLE])]) -> Response:
    return await forward("planner", "POST", "/tasks", json=body)


@app.get("/api/planner/tasks", summary="Tasks with their priority and its reasons, filtered and sorted")
async def list_tasks(assignee: str | None = Query(None, pattern=HANDLE),
                     severity: Annotated[list[Severity] | None, Query()] = None,
                     status: Literal["open", "todo", "in_progress", "review", "done"] | None = None,
                     project: str | None = Query(None, pattern=r"^[A-Z][A-Z0-9]{1,9}$"),
                     q: str | None = Query(None, min_length=1, max_length=100),
                     sort: Literal["priority", "due", "severity", "estimate", "key"] = "priority",
                     start: date | None = None, limit: int = Query(200, ge=1, le=500)) -> Response:
    return await forward("planner", "GET", "/tasks", params=given(
        assignee=assignee, severity=severity, status=status, project=project, q=q, sort=sort, start=start,
        limit=limit))


@app.get("/api/planner/tasks/{key}", summary="A task with its priority: score, bucket, reasons, what it blocks")
async def get_task(key: str = Path(pattern=KEY), start: date | None = None) -> Response:
    return await forward("planner", "GET", f"/tasks/{key}", params=given(start=start))


@app.post("/api/planner/tasks/{key}/status", summary="Move a task: todo, in_progress, review, done")
async def set_task_status(body: Annotated[dict, Body(examples=[{"status": "done"}])],
                          key: str = Path(pattern=KEY)) -> Response:
    return await forward("planner", "POST", f"/tasks/{key}/status", json=body)


@app.post("/api/planner/tasks/{key}/assignee", summary="Give a task to another employee (null = unassigned)")
async def set_task_assignee(body: Annotated[dict, Body(examples=[{"assignee": "anna.petrosyan"}])],
                            key: str = Path(pattern=KEY)) -> Response:
    return await forward("planner", "POST", f"/tasks/{key}/assignee", json=body)


@app.post("/api/planner/meetings", summary="Add or update a meeting (by id); times on the office wall clock")
async def upsert_meeting(body: Annotated[dict, Body(examples=[MEETING_EXAMPLE])]) -> Response:
    return await forward("planner", "POST", "/meetings", json=body)


@app.get("/api/planner/meetings", summary="Meetings on the days from `start`, one person's or everyone's")
async def list_meetings(attendee: str | None = Query(None, pattern=HANDLE), start: date | None = None,
                        days: int = Query(7, ge=1, le=31)) -> Response:
    return await forward("planner", "GET", "/meetings", params=given(attendee=attendee, start=start, days=days))


@app.get("/api/planner/plan/{handle}", summary="A person's plan by the rules: tasks in priority order, scheduled "
                                                "around meetings over the next working days")
async def get_plan(handle: str = Path(pattern=HANDLE), start: date | None = None,
                   days: int = Query(5, ge=1, le=10)) -> Response:
    return await forward("planner", "GET", f"/plan/{handle}", params=given(start=start, days=days))


@app.post("/api/planner/plan/{handle}/ai", summary="Re-plan a person's week with the language model",
          description="The model re-orders the open tasks following the instruction and may mark days off; the "
                      "rules check its answer and schedule it (dependencies, meetings, capacity). `source` says "
                      "whether the plan is the model's or, when no usable model answered, the rules' (`fallback`).")
async def ai_plan(body: Annotated[dict, Body(examples=[AI_EXAMPLE])],
                  handle: str = Path(pattern=HANDLE)) -> Response:
    return await relay(clients["planner"], "POST", f"/plan/{handle}/ai", service="planner", json=body)


@app.post("/api/planner/plan/{handle}/ai/jobs", status_code=202,
          summary="Queue a re-plan with the language model; poll the returned job",
          description="Returns at once with a job (`id`, `status`: queued, running, done or failed; `position` while "
                      "queued; `poll`: where to ask). For a model on a CPU, where an answer can take minutes. An "
                      "identical request still waiting or running is the same job; an answer the model already gave "
                      "for the same data comes back as a job that is already done.")
async def ai_plan_job(body: Annotated[dict, Body(examples=[AI_EXAMPLE])],
                      handle: str = Path(pattern=HANDLE)) -> Response:
    return await forward("planner", "POST", f"/plan/{handle}/ai/jobs", json=body)


@app.get("/api/planner/jobs/{job_id}", summary="A re-plan job: its status and, when done, the plan (`result`)")
async def planner_job(job_id: str = Path(pattern=r"^[0-9a-f]{32}$")) -> Response:
    return await forward("planner", "GET", f"/jobs/{job_id}")


@app.get("/api/planner/status", summary="The planner's model (configured, reachable, thinking) and its queue")
async def planner_status() -> Response:
    return await forward("planner", "GET", "/status")


@app.post("/api/planner/import", summary="Bulk import employees, tasks and meetings in one transaction",
          description="All or nothing; each item is upserted as by the single endpoints. Up to 1000 employees, "
                      "5000 tasks and 5000 meetings per call.")
async def planner_import(body: Annotated[dict, Body(examples=[{"employees": [EMPLOYEE_EXAMPLE],
                                                               "tasks": [TASK_EXAMPLE],
                                                               "meetings": [MEETING_EXAMPLE]}])]) -> Response:
    return await relay(clients["planner"], "POST", "/import", service="planner", json=body)   # no 5 s limit


@app.get("/api/planner/graph", summary="Who works on what and what waits for what: employees, tasks, "
                                        "dependencies, shared meetings")
async def planner_graph(handle: str | None = Query(None, pattern=HANDLE),
                        team: str | None = Query(None, min_length=1, max_length=64), start: date | None = None,
                        limit: int = Query(80, ge=1, le=300)) -> Response:
    return await forward("planner", "GET", "/graph", params=given(handle=handle, team=team, start=start, limit=limit))


# ------------------------------------------------------------------ agents: roles that work with tools
@app.get("/api/agents", summary="The agent roles: what each is for, its tools and example requests",
         description="Roles are files (`agents/roles/*.yaml`): add a file and the role is listed here. A file that "
                     "cannot be used is reported under `problems`.")
async def list_agents() -> Response:
    return await forward("agent", "GET", "/roles")


@app.get("/api/agents/tools", summary="The tools agents may use, with the JSON schema of their arguments")
async def list_agent_tools() -> Response:
    return await forward("agent", "GET", "/tools")


@app.post("/api/agents/{role}/run", summary="Ask a role; it works in steps with its tools and answers",
          description="Streams server-sent events: `step` (a model call starts), `tool` (the tool it chose and the "
                      "arguments), `result` (what the tool returned), `answer`, `done` (`steps`, `tools`, `source`: "
                      "`model`, or `tools` when no model answered and the role's fixed tool calls were listed "
                      "instead). With `\"stream\": false` the same run comes back as one JSON object. Every run is "
                      "stored; `done` carries its `run_id` and `conversation_id`. Send `conversation_id` to continue "
                      "a conversation: the role then sees its last turns. A role may propose a change to data "
                      "(`approval` event, `pending` in `done`); nothing changes until the run is approved.")
async def run_agent(body: Annotated[dict, Body(examples=[{"input": "Who is overloaded this week?"}])],
                    role: str = Path(pattern=r"^[a-z][a-z0-9-]{1,40}$")) -> Response:
    return await relay(clients["agent"], "POST", f"/roles/{role}/run", service="agent", json=body)


@app.get("/api/agents/conversations", summary="Recent conversations with agents, newest first")
async def list_agent_conversations(role: str | None = Query(None, pattern=r"^[a-z][a-z0-9-]{1,40}$"),
                                   scheduled: bool | None = Query(None, description="only (or never) those a "
                                                                                    "schedule started"),
                                   limit: int = Query(20, ge=1, le=100)) -> Response:
    return await forward("agent", "GET", "/conversations", params=given(role=role, scheduled=scheduled,
                                                                       limit=limit))


@app.get("/api/agents/conversations/{conversation_id}", summary="A conversation with its runs, oldest first")
async def get_agent_conversation(conversation_id: UUID) -> Response:
    return await forward("agent", "GET", f"/conversations/{conversation_id}")


@app.post("/api/agents/runs/{run_id}/decision", summary="Approve or reject the change a run proposed",
          description="`{\"approve\": true}` makes the proposed call once and returns its result; `false` drops it. "
                      "A run is decided once: a second decision answers 409.")
async def decide_agent_run(body: Annotated[dict, Body(examples=[{"approve": True}])], run_id: UUID) -> Response:
    return await forward("agent", "POST", f"/runs/{run_id}/decision", json=body, timeout=30)


@app.post("/api/agents/run", summary="Ask without choosing a role: the router picks one",
          description="Like `POST /api/agents/{role}/run`, with one more event first: `route` (`role`, and `by`: "
                      "`conversation` when the request continues one, `keywords` when a role's `route` words match "
                      "most, `model` when the model chose, `default` otherwise).")
async def run_routed_agent(body: Annotated[dict, Body(examples=[{"input": "Who is overloaded?"}])]) -> Response:
    return await relay(clients["agent"], "POST", "/run", service="agent", json=body)


@app.get("/api/agents/schedules", summary="Scheduled agents: what runs when, the last run and the next")
async def list_agent_schedules() -> Response:
    return await forward("agent", "GET", "/schedules")


@app.post("/api/agents/schedules/{name}/run", summary="Run a scheduled agent now",
          description="Runs it whether or not it is due or enabled, and answers when it is finished with the run "
                      "(`answer`, `steps`, `run_id`, `conversation_id`, `status`). A scheduled run is read-only.")
async def run_agent_schedule(name: str = Path(pattern=r"^[a-z][a-z0-9-]{1,40}$")) -> Response:
    return await relay(clients["agent"], "POST", f"/schedules/{name}/run", service="agent")


# ------------------------------------------------------------------ accounts: signing in
@app.post("/api/auth/login", summary="Sign in: user name and password for a token",
          description="Send the token as `Authorization: Bearer <token>`. It is valid for a few hours and cannot "
                      "be revoked earlier. 401 for a wrong name or password; 429 after repeated failures.")
async def login(body: Annotated[dict, Body(examples=[{"username": "admin", "password": "admin-dev"}])]) -> Response:
    return await forward("accounts", "POST", "/login", json=body)


@app.get("/api/auth/me", summary="Who am I, and does this API require signing in?")
async def whoami() -> dict:
    user = identity.current.get()
    return {"user": {"name": user.name, "role": user.role} if user else None, "auth_required": AUTH_REQUIRED}


@app.post("/api/auth/password", summary="Change my password")
async def change_password(body: Annotated[dict, Body(examples=[{"current": "...", "new": "..."}])]) -> Response:
    return await forward("accounts", "POST", "/password", json=body)


@app.get("/api/users", summary="The users (administrators only)")
async def list_users() -> Response:
    return await forward("accounts", "GET", "/users")


@app.post("/api/users", status_code=201, summary="Add a user (administrators only)")
async def create_user(body: Annotated[dict, Body(examples=[{"name": "anna", "password": "a long password",
                                                            "role": "member"}])]) -> Response:
    return await forward("accounts", "POST", "/users", json=body)


@app.get("/api/agents/model", summary="The language model behind chat, the planner and the agents",
         description="`name`, `configured`, `reachable`, `think` (reasoning on or off) and `waiting`: generations "
                     "waiting for or using the model. One service talks to the model, so they run one at a time.")
async def agent_model() -> Response:
    return await forward("agent", "GET", "/model/status")
