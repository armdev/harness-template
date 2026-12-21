"""The tool catalogue: the shipped file loads, arguments are checked strictly, results are cut down."""
from pathlib import Path

import pytest

import registry

SERVICES = {"search", "content", "graph", "planner"}
SHIPPED = Path(__file__).resolve().parents[3] / "agents" / "tools.yaml"


@pytest.fixture(scope="module")
def tools():
    return registry.load(SHIPPED, SERVICES)


def write(tmp_path, text):
    p = tmp_path / "tools.yaml"
    p.write_text(text)
    return p


def test_the_shipped_catalogue_loads_and_lists_as_mcp_tools(tools):
    assert {"search_posts", "get_post", "list_tasks", "get_plan"} <= set(tools)
    schema = tools["list_tasks"].schema()
    assert schema["inputSchema"]["additionalProperties"] is False
    assert schema["inputSchema"]["properties"]["severity"]["items"]["enum"][0] == "blocker"
    assert tools["get_post"].schema()["inputSchema"]["required"] == ["id"]


@pytest.mark.parametrize("text,why", [
    ("tools: 3", "list"),
    ("tools: [{name: Bad-Name, description: d, service: search, path: /x}]", "name"),
    ("tools: [{name: ok_tool, service: search, path: /x}]", "description"),
    ("tools: [{name: ok_tool, description: d, service: billing, path: /x}]", "service"),
    ("tools: [{name: ok_tool, description: d, service: search, path: '/x/{id}'}]", "placeholder"),
    ("tools: [{name: ok_tool, description: d, service: search, path: '/x/{id}', "
     "arguments: {id: {type: string, required: true}}}]", "pattern"),
    ("tools: [{name: ok_tool, description: d, service: search, path: /x, arguments: {a: {type: float}}}]", "type"),
    ("tools: [{name: ok_tool, description: d, service: search, path: /x, method: POST}]", "writes"),
    ("tools: [{name: ok_tool, description: d, service: search, path: /x, writes: true}]", "writes"),
    ("tools: [{name: ok_tool, description: d, service: search, path: /x, method: DELETE, writes: true}]", "writes"),
    ("tools: [{name: ok_tool, description: d, service: search, path: /x, body: [a], "
     "arguments: {a: {type: string}}}]", "body"),
])
def test_a_broken_catalogue_is_refused_with_the_reason(tmp_path, text, why):
    with pytest.raises(registry.CatalogueError, match=why):
        registry.load(write(tmp_path, text), SERVICES)


def test_arguments_get_defaults_and_lenient_numbers(tools):
    assert registry.check(tools["search_posts"], {"q": "kafka", "limit": "3"}) == {"q": "kafka", "limit": 3}
    assert registry.check(tools["search_posts"], {"q": "kafka"})["limit"] == 5
    assert registry.check(tools["list_tasks"], {"severity": "blocker"})["severity"] == ["blocker"]
    assert registry.check(tools["list_employees"], None) == {}


@pytest.mark.parametrize("tool,args,why", [
    ("search_posts", {}, "required"),
    ("search_posts", {"q": "x", "page": 2}, "unknown argument"),
    ("search_posts", {"q": "x", "limit": 99}, "between"),
    ("search_posts", {"q": "x" * 201}, "too long"),
    ("search_posts", {"q": 5}, "type string"),
    ("get_post", {"id": True}, "type integer"),
    ("get_post", {"id": "1/../../employees"}, "type integer"),
    ("get_plan", {"handle": "../tasks"}, "must match"),
    ("get_plan", {"handle": "ann\n"}, "must match"),
    ("list_tasks", {"status": "gone"}, "one of"),
    ("list_tasks", {"severity": ["urgent"]}, "list of"),
    ("list_tasks", "not an object", "object"),
])
def test_bad_arguments_are_refused(tools, tool, args, why):
    with pytest.raises(registry.ToolError, match=why):
        registry.check(tools[tool], args)


def test_request_puts_path_arguments_in_the_path_and_the_rest_in_the_query(tools):
    args = registry.check(tools["get_plan"], {"handle": "anna.petrosyan", "days": 3})
    assert registry.request(tools["get_plan"], args) == ("/plan/anna.petrosyan", {"days": 3}, None)
    assert registry.request(tools["get_post"], {"id": 7}) == ("/posts/7", {}, None)


def test_a_writing_tool_is_a_post_with_a_body_and_says_so(tools):
    tool = tools["set_task_status"]
    assert tool.writes and tool.method == "POST" and tool.schema()["writes"] is True
    assert tools["search_posts"].schema()["writes"] is False
    args = registry.check(tool, {"key": "PAY-101", "status": "done"})
    assert registry.request(tool, args) == ("/tasks/PAY-101/status", {}, {"status": "done"})
    with pytest.raises(registry.ToolError, match="must match"):
        registry.check(tool, {"key": "PAY-101/../../employees", "status": "done"})
    with pytest.raises(registry.ToolError, match="one of"):
        registry.check(tools["set_task_status"], {"key": "PAY-101", "status": "deleted"})


def test_shape_keeps_only_the_listed_fields_rows_and_text(tools):
    data = {"query": "q", "hits": [{"id": i, "title": f"t{i}", "author": "a", "tags": [], "score": 0.5}
                                   for i in range(12)]}
    out = registry.shape(tools["search_posts"], data)
    assert len(out["hits"]) == 10 and out["more"] == 2 and set(out["hits"][0]) == {"id", "title", "author", "tags"}
    post = registry.shape(tools["get_post"], {"id": 1, "title": "t", "author": "a", "tags": [], "body": "x" * 5000,
                                              "created_at": "now"})
    assert len(post["body"]) == 2501 and "created_at" not in post
