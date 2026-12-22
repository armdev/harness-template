"""Role files: the shipped ones are valid and use only catalogue tools; a broken file is a problem, not a crash."""
from pathlib import Path

import yaml

import roles

AGENTS = Path(__file__).resolve().parents[3] / "agents"

GOOD = """
name: helper
title: Helper
description: Helps.
prompt: You help.
tools: [search_posts]
"""


def test_shipped_roles_are_valid_and_use_only_catalogue_tools():
    found, problems = roles.load(AGENTS / "roles")
    assert problems == [] and {"researcher", "team-lead", "standup", "incident-commander", "task-desk"} <= set(found)
    tools = yaml.safe_load((AGENTS / "tools.yaml").read_text())["tools"]
    catalogue, writing = {t["name"] for t in tools}, {t["name"] for t in tools if t.get("writes")}
    assert writing == {"set_task_status", "reassign_task"}
    assert not found["researcher"].allow_writes and found["task-desk"].allow_writes
    pipelines = {n for n, r in found.items() if r.kind == "pipeline"}
    assert pipelines == {"chat", "replan"} and all(found[n].prompt and not found[n].tools for n in pipelines)
    for role in (r for r in found.values() if r.kind == "agent"):
        assert roles.missing_tools(role, catalogue) == [], role.name
        assert roles.unallowed_writes(role, writing) == [], f"{role.name}: uses a writing tool without allow_writes"
        assert role.examples and role.without_model, f"{role.name}: needs examples and a without_model plan"


def test_a_role_is_one_file_and_defaults_apply(tmp_path):
    (tmp_path / "helper.yaml").write_text(GOOD)
    found, problems = roles.load(tmp_path)
    role = found["helper"]
    assert problems == [] and role.max_steps == 4 and role.tools == ("search_posts",)
    assert role.card() == {"name": "helper", "title": "Helper", "description": "Helps.", "tools": ["search_posts"],
                           "max_steps": 4, "examples": [], "allow_writes": False, "route": []}
    assert roles.unallowed_writes(role, {"search_posts"}) == ["search_posts"]


def test_a_pipeline_role_is_a_prompt_only(tmp_path):
    (tmp_path / "summary.yaml").write_text("name: summary\nkind: pipeline\ntitle: S\ndescription: d\nprompt: Sum up.\n")
    (tmp_path / "bad.yaml").write_text("name: bad\nkind: pipeline\ntitle: S\ndescription: d\nprompt: p\ntools: [x]\n")
    (tmp_path / "odd.yaml").write_text("name: odd\nkind: robot\ntitle: S\ndescription: d\nprompt: p\ntools: [x]\n")
    found, problems = roles.load(tmp_path)
    assert list(found) == ["summary"] and found["summary"].kind == "pipeline" and found["summary"].tools == ()
    assert "bad.yaml: a pipeline role is a prompt only; remove tools" in problems
    assert any("odd.yaml: kind is one of" in p for p in problems)


def test_broken_files_are_reported_and_the_rest_still_load(tmp_path):
    (tmp_path / "helper.yaml").write_text(GOOD)
    (tmp_path / "other.yaml").write_text(GOOD)                                   # name does not match the file
    (tmp_path / "typo.yaml").write_text(GOOD.replace("helper", "typo") + "max_step: 3\n")
    (tmp_path / "greedy.yaml").write_text(GOOD.replace("helper", "greedy") + "max_steps: 50\n")
    (tmp_path / "notools.yaml").write_text(GOOD.replace("helper", "notools").replace("[search_posts]", "[]"))
    (tmp_path / "plan.yaml").write_text(GOOD.replace("helper", "plan") + "without_model: [{tool: get_post}]\n")
    (tmp_path / "broken.yaml").write_text("name: [")
    found, problems = roles.load(tmp_path)
    assert list(found) == ["helper"]
    text = "\n".join(problems)
    for expected in ("other.yaml: name must", "typo.yaml: unknown field(s) max_step", "greedy.yaml: max_steps",
                     "notools.yaml: tools must", "plan.yaml: without_model", "broken.yaml:"):
        assert expected in text
