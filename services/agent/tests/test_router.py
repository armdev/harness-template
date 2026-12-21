"""The router: keywords decide when they can, the model's reply is read strictly."""
from pathlib import Path

import roles
import router

FOUND, _ = roles.load(Path(__file__).resolve().parents[3] / "agents" / "roles")


def pick(text):
    role, words = router.by_keywords(FOUND, text)
    return (role.name if role else None), words


def test_keywords_send_typical_requests_to_the_shipped_roles():
    assert pick("Who is overloaded this week?") == ("team-lead", ["overloaded"])
    assert pick("Stand-up for anna.petrosyan")[0] == "standup"
    assert pick("Please close PAY-105")[0] == "task-desk"
    assert pick("What are today's incidents?")[0] == "incident-commander"
    assert pick("Explain the difference between APR and the interest rate")[0] == "researcher"


def test_no_match_or_a_tie_is_left_to_the_next_stage():
    assert pick("hello there") == (None, [])
    assert pick("close the incident") == (None, [])                 # one hit each for two roles
    assert pick("closed") == (None, [])                             # whole words only


def test_more_hits_win():
    assert pick("urgent: team workload and one incident")[0] == "team-lead"


def test_the_models_reply_is_read_strictly():
    assert router.read('{"role": "standup"}', FOUND).name == "standup"
    assert router.read('Sure: {"role": "team-lead"} ok', FOUND).name == "team-lead"
    assert router.read("researcher", FOUND).name == "researcher"
    assert router.read('{"role": "admin"}', FOUND) is None and router.read("no idea", FOUND) is None
    prompt = router.prompt(FOUND, "x" * 2000)
    assert "- task-desk: " in prompt[0]["content"] and len(prompt[1]["content"]) == 600
