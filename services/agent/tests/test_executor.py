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
