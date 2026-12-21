"""The step loop: tool calls, answers, the role's limits, and what happens without a model."""
import json

import executor
from common.llm import ModelUnavailable
from roles import Role

SCHEMAS = [
    {"name": "search_posts", "description": "Search.", "inputSchema": {
        "type": "object", "required": ["q"],
        "properties": {"q": {"type": "string"}, "limit": {"type": "integer"}}}},
    {"name": "list_tasks", "description": "Tasks.", "inputSchema": {
        "type": "object", "required": [],
        "properties": {"severity": {"type": "array", "items": {"type": "string", "enum": ["blocker", "minor"]}},
                       "status": {"type": "string", "enum": ["open", "done"]}}}},
]
ROLE = Role("researcher", "Researcher", "d", "You research.", ("search_posts",), max_steps=3,
            without_model=({"tool": "search_posts", "arguments": {"q": "{input}", "limit": 5}},))


def scripted(*replies):
    """A model that gives the replies in turn; records the messages it saw."""
    seen, left = [], list(replies)

    def ask(messages):
        seen.append([dict(m) for m in messages])
        reply = left.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply if isinstance(reply, str) else json.dumps(reply)
    return ask, seen


def tools(calls):
    def call(name, args):
        calls.append((name, args))
        return True, json.dumps({"hits": [{"id": 7, "title": "About kafka"}]})
    return call


def run(ask, calls, role=ROLE, text="what about kafka?"):
    events = list(executor.run(role, SCHEMAS, text, ask, tools(calls)))
    return [e["event"] for e in events], {e["event"]: e["data"] for e in events}, events


def test_tool_then_answer():
    ask, seen = scripted({"tool": "search_posts", "arguments": {"q": "kafka"}}, {"answer": "See [#7]."})
    calls = []
    names, last, _ = run(ask, calls)
    assert names == ["step", "tool", "result", "step", "answer", "done"]
    assert calls == [("search_posts", {"q": "kafka"})]
    assert last["answer"]["text"] == "See [#7]." and last["done"] == {"steps": 2, "tools": ["search_posts"],
                                                                      "source": "model"}
    assert "About kafka" in seen[1][-1]["content"] and seen[1][-2]["role"] == "assistant"


def test_the_system_prompt_lists_only_the_roles_tools():
    prompt = executor.system_prompt(ROLE, SCHEMAS)
    assert prompt.startswith("You research.") and "- search_posts(q: string, limit?: integer) - Search." in prompt
    assert "list_tasks" not in prompt and "at most 3 steps" in prompt
    assert "severity?: list of blocker|minor, status?: open|done" in executor.describe(SCHEMAS[1])


def test_a_tool_outside_the_role_and_a_repeated_call_are_not_made():
    ask, seen = scripted({"tool": "list_tasks", "arguments": {}}, {"tool": "search_posts", "arguments": {"q": "k"}},
                         {"tool": "search_posts", "arguments": {"q": "k"}}, {"answer": "done"})
    calls = []
    names, last, events = run(ask, calls)
    assert calls == [("search_posts", {"q": "k"})]
    results = [e["data"] for e in events if e["event"] == "result"]
    assert [r["ok"] for r in results] == [False, True, False]
    assert "not one of your tools" in results[0]["text"] and "already made this call" in results[2]["text"]
    assert last["answer"]["text"] == "done" and last["done"]["note"] == "step limit reached"
    assert "no steps left" in seen[3][-1]["content"]


def test_running_out_of_steps_without_an_answer_lists_the_results():
    ask, _ = scripted(*[{"tool": "search_posts", "arguments": {"q": f"k{i}"}} for i in range(4)])
    names, last, _ = run(ask, [])
    assert names.count("step") == 3 and "could not finish within 3 steps" in last["answer"]["text"]
    assert "About kafka" in last["answer"]["text"]


def test_without_a_model_the_roles_fixed_calls_answer():
    ask, _ = scripted(ModelUnavailable("down"))
    calls = []
    names, last, _ = run(ask, calls)
    assert names == ["step", "tool", "result", "answer", "done"]
    assert calls == [("search_posts", {"q": "what about kafka?", "limit": 5})]
    assert last["done"]["source"] == "tools" and "About kafka" in last["answer"]["text"]


def test_a_model_that_fails_midway_still_answers_with_what_it_has():
    ask, _ = scripted({"tool": "search_posts", "arguments": {"q": "k"}}, ModelUnavailable("down"))
    names, last, _ = run(ask, [])
    assert last["done"]["source"] == "tools" and "About kafka" in last["answer"]["text"]


def test_parse_reply_is_lenient():
    assert executor.parse_reply('Sure! {"tool": "search_posts", "arguments": {"q": "x"}} ok') == (
        "tool", "search_posts", {"q": "x"})
    assert executor.parse_reply('{"name": "get_post", "parameters": {"id": 3}}') == ("tool", "get_post", {"id": 3})
    assert executor.parse_reply('{"answer": " hi "}') == ("answer", "hi", {})
    assert executor.parse_reply("plain text") == ("answer", "plain text", {})
    assert executor.parse_reply("{broken") == ("answer", "{broken", {})
    assert executor.parse_reply("")[1] == "(the model gave no answer)"


def test_fill_placeholders():
    assert executor.fill("{input}", "a b") == "a b" and executor.fill("{last_word}", "for anna.p") == "anna.p"
    assert executor.fill(5, "x") == 5 and executor.fill("{last_word}", "") == ""


WRITE = {"name": "set_task_status", "description": "Change status.", "writes": True, "inputSchema": {
    "type": "object", "required": ["key", "status"],
    "properties": {"key": {"type": "string"}, "status": {"type": "string", "enum": ["todo", "done"]}}}}
DESK = Role("task-desk", "Task desk", "d", "You change tasks.", ("search_posts", "set_task_status"), max_steps=3,
            allow_writes=True, without_model=({"tool": "set_task_status",
                                              "arguments": {"key": "{last_word}", "status": "done"}},))


def checker(ok=True):
    def check(name, args):
        return (True, json.dumps({"arguments": args | {"checked": True}, "writes": True})) if ok else (
            False, "argument key must match ^[A-Z]")
    return check


def test_a_writing_tool_is_proposed_never_called():
    ask, _ = scripted({"tool": "set_task_status", "arguments": {"key": "PAY-1", "status": "done"}})
    calls = []
    events = list(executor.run(DESK, SCHEMAS + [WRITE], "close PAY-1", ask, tools(calls), None, checker()))
    names, last = [e["event"] for e in events], {e["event"]: e["data"] for e in events}
    assert names == ["step", "tool", "approval", "answer", "done"] and calls == []
    pending = {"tool": "set_task_status", "arguments": {"key": "PAY-1", "status": "done", "checked": True}}
    assert last["done"]["pending"] == pending and last["approval"]["arguments"] == pending["arguments"]
    assert "Nothing has been changed yet" in last["answer"]["text"]


def test_a_proposal_with_bad_arguments_goes_back_to_the_model():
    ask, seen = scripted({"tool": "set_task_status", "arguments": {"key": "x", "status": "done"}}, {"answer": "Which?"})
    events = list(executor.run(DESK, SCHEMAS + [WRITE], "close it", ask, tools([]), None, checker(ok=False)))
    assert [e["event"] for e in events] == ["step", "tool", "result", "step", "answer", "done"]
    assert "pending" not in events[-1]["data"] and "must match" in seen[1][-1]["content"]


def test_without_check_write_a_writing_tool_is_refused():
    ask, _ = scripted({"tool": "set_task_status", "arguments": {"key": "PAY-1", "status": "done"}}, {"answer": "no"})
    calls = []
    events = list(executor.run(DESK, SCHEMAS + [WRITE], "close PAY-1", ask, tools(calls)))
    assert calls == [] and "pending" not in events[-1]["data"]


def test_without_a_model_a_fixed_write_is_still_only_proposed():
    ask, _ = scripted(ModelUnavailable("down"))
    calls = []
    events = list(executor.run(DESK, SCHEMAS + [WRITE], "Close PAY-105", ask, tools(calls), None, checker()))
    assert [e["event"] for e in events] == ["step", "tool", "approval", "answer", "done"] and calls == []
    assert events[-1]["data"]["pending"]["arguments"]["key"] == "PAY-105" and events[-1]["data"]["source"] == "tools"


def test_the_prompt_marks_writing_tools_only_for_roles_that_have_them():
    assert "set_task_status(key: string, status: todo|done) [changes data]" in executor.system_prompt(
        DESK, SCHEMAS + [WRITE])
    assert "proposes the change" in executor.system_prompt(DESK, SCHEMAS + [WRITE])
    assert "changes data" not in executor.system_prompt(ROLE, SCHEMAS + [WRITE])


def test_history_is_placed_before_the_request_and_notes_decisions():
    rows = [{"input": f"q{i}", "answer": "a" * 2000, "status": "done"} for i in range(5)]
    rows.append({"input": "close PAY-1", "answer": "Proposed change", "status": "approved"})
    history = executor.history(rows)
    assert len(history) == 2 * executor.HISTORY_TURNS and history[0]["content"] == "q2"
    assert len(history[1]["content"]) == executor.ANSWER_CHARS and "approved this change" in history[-1]["content"]
    ask, seen = scripted({"answer": "ok"})
    list(executor.run(ROLE, SCHEMAS, "and now?", ask, tools([]), history))
    assert [m["role"] for m in seen[0]][:3] == ["system", "user", "assistant"] and seen[0][-1]["content"] == "and now?"
