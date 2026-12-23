"""Offline role-contract regressions. No saved Euler prompts or replies are used."""
import json
from types import SimpleNamespace

import pytest

from faultseeker.forensics import address_classifier, orchestrator
from tests.test_classify_failover import (PRIMARY, BACKUP, addr, four_roles,
                                         role_reply, setup, status_error)


def run_stage(setup, monkeypatch):
    stage = object.__new__(orchestrator.ForensicsOrchestrator)
    stage._preflight = lambda *_: True
    stage.model, stage.cache_dir = PRIMARY, None
    stage.address_classifier = setup.c
    stage.txn_sequencer = setup.c.txn_sequencer
    stage.txn_info_collector = setup.c.txn_info_collector
    trace = dict(trace={}, repeated_patterns={}, function_calls_to_expand_loc=dict(
        flashloan_callback=[], name_in_hash=[]), address_calls_with_created_contract_in_params=[])
    for module in (orchestrator, address_classifier):
        monkeypatch.setattr(module, "TraceAnalyzer", lambda *_: SimpleNamespace(run=lambda: trace))
    return stage.run("offline", "eth")[0]


@pytest.mark.parametrize("bad", [
    '{"a1":["stablecoin"]}',
    '{"a1":["lending"],"a2":["lending"],"a3":["lending"],"a4":["lending"],"a5":["lending"]}',
    '{"a1":[],"a2":["lending"],"a3":["lending"],"a4":["lending"]}',
    '{"a1":[" "],"a2":["lending"],"a3":["lending"],"a4":["lending"]}',
    '{"a1":["lending",1],"a2":["lending"],"a3":["lending"],"a4":["lending"]}',
    '{"a1":"x","a2":["lending"],"a3":["lending"],"a4":["lending"]}',
    '{"a1":["lending"],"a1":["flashloan"],"a2":["lending"],"a3":["lending"],"a4":["lending"]}',
])
def test_short_invalid_reply_never_scores_ok(setup, monkeypatch, bad):
    four_roles(setup)
    partial = role_reply(58)
    partial.choices[0].message.content = bad
    setup.primary = lambda: partial if len(setup.calls) == 1 else role_reply(58)
    setup.backup = lambda: role_reply(58)
    result = run_stage(setup, monkeypatch)
    rows = setup.record()["stage_attempts"]["classify"]
    assert [(r["outcome"], r["completion_tokens"]) for r in rows] == [("failed", 58), ("ok", 58)]
    assert rows[0]["reason"] == "invalid_response"
    assert all(result.inspected_address[addr(i)]["role"] == ["lending"] for i in range(1, 5))


def verbose(tokens=4096, prompt=494, *, complete=False):
    result = role_reply(tokens, prompt=prompt)
    choice = result.choices[0]
    body = choice.message.content if complete else '{"a1":["lending"],"a2":['
    choice.message.content = '  Reasoning {not JSON}\n```json\n' + body + '\n```\nOther words.'
    if tokens == 4096:
        choice.finish_reason = "length"
    return result


@pytest.mark.parametrize("tokens", [58, 4096])
def test_extract_complete_object_before_rejecting_cap(setup, monkeypatch, tokens):
    four_roles(setup)
    setup.primary = lambda: verbose(tokens, complete=True)
    result = run_stage(setup, monkeypatch)
    assert len(result.inspected_address) == 4
    row, = setup.record()["stage_attempts"]["classify"]
    assert (row["model"], row["outcome"], row["completion_tokens"]) == (PRIMARY, "ok", tokens)
    assert setup.limits == [4096]
    assert setup.requests[0]["response_format"] == {"type": "json_object"}


def test_truncated_reasks_same_ids_same_cap_with_strict_instruction(setup, monkeypatch):
    four_roles(setup)
    setup.primary = lambda: verbose() if len(setup.calls) == 1 else role_reply(58, prompt=475)
    result = run_stage(setup, monkeypatch)
    assert len(result.inspected_address) == 4
    rows = setup.record()["stage_attempts"]["classify"]
    assert [(r["model"], r["reason"]) for r in rows] == [(PRIMARY, "verbosity"), (PRIMARY, None)]
    assert setup.limits == [4096, 4096]
    first, retry = [req["messages"][-1]["content"] for req in setup.requests]
    assert len(retry) < len(first)
    assert "only the JSON object, no other words" in retry
    assert json.loads(first[first.index('[{"'):]) == json.loads(retry[retry.index('[{"'):])


def test_503_after_verbose_batch_can_still_use_responsive_primary(setup, monkeypatch):
    for i in range(2, 9):
        setup.c.address_to_be_inspected[addr(i)] = {"function_calls": {f"f{i}()": 1}, "label": ""}

    def primary():
        return verbose() if len(setup.calls) <= 2 else role_reply(60, prompt=475)

    def backup():
        if len(setup.calls) == 3:
            return role_reply(58, prompt=475)
        raise status_error(503)

    setup.primary, setup.backup = primary, backup
    result = run_stage(setup, monkeypatch)
    assert len(result.inspected_address) == 8
    rows = setup.record()["stage_attempts"]["classify"]
    assert [(r["model"], r["reason"]) for r in rows] == [
        (PRIMARY, "verbosity"), (PRIMARY, "verbosity"), (BACKUP, None),
        (BACKUP, "http_503"), (PRIMARY, None)]
    assert setup.limits == [4096] * 5
    assert all(req["response_format"] == {"type": "json_object"} for req in setup.requests)


def test_503_immediately_moves_whole_batch_to_backup(setup, monkeypatch):
    four_roles(setup)

    def unavailable():
        raise status_error(503)

    setup.primary = unavailable
    setup.backup = lambda: role_reply(58, prompt=475)
    result = run_stage(setup, monkeypatch)
    assert len(result.inspected_address) == 4
    rows = setup.record()["stage_attempts"]["classify"]
    assert [(r["model"], r["reason"]) for r in rows] == [(PRIMARY, "http_503"), (BACKUP, None)]
    assert setup.limits == [4096, 4096]
    assert setup.requests[0]["messages"] == setup.requests[1]["messages"]


def test_explicit_format_rejection_retries_as_text_once(setup, monkeypatch):
    four_roles(setup)

    def provider():
        if "response_format" in setup.requests[-1]:
            raise status_error(400, "response_format json_object is not supported")
        return verbose(58, complete=True)

    setup.primary = provider
    result = run_stage(setup, monkeypatch)
    assert len(result.inspected_address) == 4
    rows = setup.record()["stage_attempts"]["classify"]
    assert [(r["model"], r["reason"]) for r in rows] == [(PRIMARY, "http_400"), (PRIMARY, None)]
    assert setup.limits == [4096, 4096]
    assert setup.requests[0]["messages"] == setup.requests[1]["messages"]


def test_first_complete_object_controls_shape_even_at_cap(setup, monkeypatch):
    four_roles(setup)
    partial = role_reply(4096)
    partial.choices[0].message.content = 'Prose {"a1":["lending"]} then ' + partial.choices[0].message.content
    setup.primary = lambda: partial
    setup.backup = lambda: role_reply(58)
    result = run_stage(setup, monkeypatch)
    assert len(result.inspected_address) == 4
    rows = setup.record()["stage_attempts"]["classify"]
    assert [(r["model"], r["reason"]) for r in rows] == [(PRIMARY, "invalid_response"), (BACKUP, None)]
    assert setup.limits == [4096, 4096]
