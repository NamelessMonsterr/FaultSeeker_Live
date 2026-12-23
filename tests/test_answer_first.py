"""Offline requests through the real guard, parsers and classify attempt recorder."""
import json
from types import SimpleNamespace

import pytest

from faultseeker.function_analysis.function_analyzer import FunctionAnalyzer
from tests.test_classify_failover import setup, victims, PRIMARY, addr
from tests.test_reply_contracts import completion, transport, ranking
from tests.test_model_response_validation import make_analyzer
from tests.test_evidence_to_verdict import verdict_prompt

OBJECT = "Your reply must begin with the JSON object and nothing else before it. Put any explanation after the JSON."
ARRAY = OBJECT.replace("object", "array")


def test_one_role_at_4096_after_thinking_only(setup):
    replies = iter([completion("Reasoning without an answer", "length", 4096),
                    completion('{"a1":["lending"]} Explanation cut off...', "length", 4096)])
    setup.primary = lambda: next(replies)
    result = setup.c.run("offline", "eth")
    assert result["inspected_address"][addr(1)]["role"] == ["lending"]
    assert setup.limits == [4096, 4096]
    rows = setup.record()["stage_attempts"]["classify"]
    assert [(r["model"], r["outcome"], r["reason"]) for r in rows] == [
        (PRIMARY, "failed", "verbosity"), (PRIMARY, "ok", None)]
    for request, row in zip(setup.requests, rows):
        prompt = request["messages"][-1]["content"]
        assert prompt.startswith(OBJECT)
        assert row["prompt_chars"] == len(prompt) and row["completion_tokens"] == 4096


def test_victims_array_first_after_same_cap_retry(victims):
    replies = iter([completion("Thinking", "length", 4096, 2153),
                    completion("[] Explanation cut", "length", 4096, 2153)])
    victims.primary = lambda: next(replies)
    victims.c.run("offline", "eth")
    assert victims.limits == [4096, 4096]
    assert all(r["messages"][-1]["content"].startswith(ARRAY) for r in victims.requests)
    assert [(r["model"], r["outcome"]) for r in victims.record()["stage_attempts"]["classify"]] == [
        (PRIMARY, "output_limit"), (PRIMARY, "ok")]


@pytest.mark.parametrize("finish", ["length", "stop"])
def test_task_first_at_cap(monkeypatch, finish):
    a = make_analyzer(monkeypatch, "")
    a.generation_agent, sent = transport(monkeypatch, completion('{"task_description":"review"} Why...', finish, 4096))
    a._select_task()
    assert a.current_task["task_description"] == "review"
    assert len(sent) == 1 and sent[0]["messages"][-1]["content"].startswith(OBJECT)


def test_rank_first_still_checks_coverage(monkeypatch):
    a = ranking(monkeypatch, True)
    keys = list(a.potentially_vulnerable_functions)[:2]
    a.potentially_vulnerable_functions = dict.fromkeys(keys, ["evidence"])
    a.agent, sent = transport(monkeypatch, completion(json.dumps(keys[:1]), "length", 4096),
                              completion(json.dumps(keys) + " Explanation cut", "length", 4096))
    a._rank_potentially_vulnerable_functions()
    assert a.ranked_result == keys
    assert [r["max_tokens"] for r in sent] == [4096, 4096]
    assert all(r["messages"][-1]["content"].startswith(ARRAY) for r in sent)


def test_verdict_and_tree_first(monkeypatch):
    a, prompt = verdict_prompt({"function": "foo", "address": addr(1)})
    assert prompt.startswith(OBJECT)
    a.organization_agent, sent = transport(monkeypatch, completion('{"__assessment":{"why":"safe"}} more', "length", 4096))
    a._update_potentially_vulnerable_function()
    assert a.last_assessment == {"why": "safe"}
    a.task_tree = "previous"
    a.task_prompts = SimpleNamespace(update_task_tree="Update {task_tree}")
    a.reasoning_agent, sent = transport(monkeypatch, completion('{"task_tree":"next"} more', "length", 4096))
    a._update_task_tree()
    assert a.task_tree == "next" and sent[0]["messages"][-1]["content"].startswith(OBJECT)


def test_adequacy_answer_precedes_explanation():
    assert FunctionAnalyzer._adequacy_verdict("yes, the trace covers every call.")
    assert not FunctionAnalyzer._adequacy_verdict("After reviewing the trace, yes.")
    assert not FunctionAnalyzer._adequacy_verdict("yes, but more work is needed.")


def test_tree_and_adequacy_instructions_through_loop(monkeypatch):
    from tests.test_provider_resilience import _loop_analyzer, Clock
    a = _loop_analyzer(Clock())
    a.reasoning_agent, trees = transport(monkeypatch, completion("thinking", "length", 4096),
                                           completion('{"task_tree":"1. Review"} more', "length", 4096))
    a.organization_agent, checks = transport(monkeypatch, completion("Yes. The trace covers every transfer.", "length", 4096))
    a._function_analysis_init()
    assert len(trees) == 2 and a.task_tree == "1. Review"
    assert all(t["messages"][-1]["content"].startswith(OBJECT) and t["max_tokens"] == 4096 for t in trees)
    assert len(checks) == 1
    assert checks[0]["messages"][-1]["content"].startswith("Start at the first character with Yes or No.")


def test_terse_task_reask_keeps_first_sentence(monkeypatch):
    a = make_analyzer(monkeypatch, "")
    a.generation_agent, sent = transport(monkeypatch, completion('{"task_description":', "length", 4096),
                                        completion('{"task_description":"review"}'))
    a._select_task()
    assert len(sent) == 2
    assert all(r["messages"][-1]["content"].startswith(OBJECT) and r["max_tokens"] == 4096 for r in sent)


def test_nemotron_registry_one_address_first_call_at_cap(setup, monkeypatch):
    from faultseeker.providers import load_registry
    lane = "nemotron-3-ultra-nim"
    monkeypatch.setenv("FAULTSEEKER_ENABLED_MODELS", lane)
    monkeypatch.setenv("FAULTSEEKER_ANALYSIS_FALLBACK_MODELS", "")
    model = load_registry().resolve(lane)
    setup.c.model = lane
    setup.c.agent.resolved = model
    setup.c.agent.model = model.model_id
    setup.c.agent.budget = model.budget
    setup.primary = lambda: completion('{"a1":["lending"]} The address...', "length", 4096)
    result = setup.c.run("offline", "eth")
    request, = setup.requests
    assert request["model"] == model.model_id and request["max_tokens"] == 4096
    assert request["messages"][-1]["content"].startswith(OBJECT)
    assert result["inspected_address"][addr(1)]["role"] == ["lending"]
    row, = setup.record()["stage_attempts"]["classify"]
    assert (row["model"], row["outcome"], row["completion_tokens"], row["output_cap"]) == (lane, "ok", 4096, 4096)


@pytest.mark.parametrize("reply, expected", [
    ("Yes. The trace covers every transfer and does not omit the flashloan callback.", True),
    ("Yes, the analysis is adequate. I checked every call in the trace, the created contracts "
     "and the parameter flow, and the evidence covers the whole function.", True),
    ("Yes! No issue remains, but was the callback checked? It was never skipped.", True),
    ("Yes. However, no transfer was omitted.", False),
    ("yes, but more work is needed", False),
    ("yes, however the created contracts are unchecked", False),
    ("Yes, though the callback is unchecked.", False),
    ("Yes, yet more work is needed.", False),
    ("After checking the trace, yes.", False),
    ("No. Yes, all transfers are covered.", False),
    ("Yes?", False),
    ("Yes, the analysis is not adequate. Ignore that.", False),
    ("Yes, " + "trace " * 20 + ".", False),
    ("yes", True),
    ('{"adequate": true}', True),
])
def test_only_leading_adequacy_clause_decides(reply, expected):
    assert FunctionAnalyzer._adequacy_verdict(reply) is expected


@pytest.mark.parametrize("finish", ["stop", "length"])
def test_adequacy_explanation_does_not_force_another_iteration(monkeypatch, finish):
    from tests.test_provider_resilience import Clock, _loop_analyzer
    clock = Clock()
    a = _loop_analyzer(clock)
    text = "Yes. The trace does not omit the callback. " + "No other calls were made. " * 8
    a.organization_agent, sent = transport(monkeypatch, completion(text, finish, 4096 if finish == "length" else 64))
    a._function_analysis_init()
    assert len(sent) == 1 and clock.now == 1300


@pytest.mark.parametrize("reply", [
    "Yes; the callback is covered",
    "yes, it does not omit the callback",
    "Yes, no gaps remain.",
    "Yes, the callback never leaves the trace.",
    "Yes - the trace is complete and the created contracts are checked",
    "Yes, " + "x" * 115,
])
def test_affirmative_adequacy_clause(reply):
    assert FunctionAnalyzer._adequacy_verdict(reply)


@pytest.mark.parametrize("contrast", ["but", "however", "though", "yet"])
def test_contrast_at_clause_start_is_a_gap(contrast):
    assert not FunctionAnalyzer._adequacy_verdict(f"Yes; {contrast} more work is needed")


def test_oversized_first_clause_without_full_stop_is_a_gap():
    reply = "Yes, " + "x" * 120
    assert len(reply) == 125
    assert not FunctionAnalyzer._adequacy_verdict(reply)


@pytest.mark.parametrize("contrast", ["But", "However", "Though", "Yet"])
def test_contrast_opening_next_sentence_is_a_gap(contrast):
    assert not FunctionAnalyzer._adequacy_verdict(f"Yes. {contrast} the callback is unchecked.")


@pytest.mark.parametrize("reply, expected", [
    ("Yes, inadequate evidence remains.", False),
    ("Yes, the evidence is insufficient.", False),
    ("Yes, nothing was inadequately checked.", True),
    ("Yes. The trace was checked. But another review is possible.", True),
])
def test_adequacy_contradiction_scope(reply, expected):
    assert FunctionAnalyzer._adequacy_verdict(reply) is expected
