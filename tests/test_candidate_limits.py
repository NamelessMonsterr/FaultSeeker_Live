import json
from types import SimpleNamespace

import pytest

from faultseeker.function_analysis.function_analyzer import CandidateIncomplete
from faultseeker.utils import agent
from tests.test_analysis_failover import review, report, A, B, entry
from tests.test_provider_resilience import Clock, _loop_analyzer


def charge(n):
    agent._report_usage(SimpleNamespace(usage=SimpleNamespace(total_tokens=n)))


@pytest.mark.parametrize("resource", ["tokens", "seconds"])
def test_candidate_limit_rolls_back_and_continues(review, monkeypatch, capsys, resource):
    monkeypatch.setenv("FAULTSEEKER_CANDIDATE_TOKENS", "100")
    monkeypatch.setenv("FAULTSEEKER_CANDIDATE_SECONDS", "30")

    def attempt():
        if review.a.function_call_info_summary["function"] == "foo":
            review.a.potentially_vulnerable_functions["discard"] = {}
            if resource == "seconds":
                review.clock.now += 31
            else:
                charge(100)
        else:
            charge(3)

    review.a._function_analysis_init = attempt
    result = report(review, capsys)
    first, second = review.run.candidates
    assert not first["ok"] and second["ok"]
    assert first["token_limit"] == 100 and first["wall_limit_seconds"] == 30
    assert ("candidate_token_budget" if resource == "tokens" else "candidate_time_budget") in first["reason"]
    assert not review.a.potentially_vulnerable_functions
    assert result["coverage"]["analyzed"] == 1


def test_reserve_prevents_over_budget_request(review, monkeypatch, capsys):
    monkeypatch.setenv("FAULTSEEKER_CANDIDATE_TOKENS", "100")
    report(review, capsys)
    assert all(not t.calls for t in review.transports.values())
    assert all("candidate_token_budget" in r["reason"] for r in review.rows())


def test_run_token_budget_keeps_prior_work(review, monkeypatch, capsys):
    monkeypatch.setenv("FAULTSEEKER_RUN_TOKENS", "100")
    review.a.functions_to_be_inspected[f"baz_{B}"] = entry()
    review.a._function_analysis_init = lambda: charge(50)
    result = report(review, capsys)
    assert review.a.examined_function_memo == [f"foo@{A}"]
    assert review.run.summary["stop_reason"] == "run_token_budget"
    assert result["coverage"]["remaining_candidates"] == 1
    assert review.run.summary["resume_at"] == f"bar@{B}"
    assert len(review.rows()) == 2


def test_132_candidates_have_separate_limits(review, monkeypatch, capsys):
    monkeypatch.setenv("FAULTSEEKER_ANALYZE_ALL", "1")
    monkeypatch.setenv("FAULTSEEKER_CANDIDATE_TOKENS", "100")
    review.a.functions_to_be_inspected = {f"f{i}_{A}": entry() for i in range(132)}
    review.a._function_analysis_init = lambda: charge(100 if review.a.function_call_info_summary["function"] == "f0" else 25)
    result = report(review, capsys)
    assert result["coverage"]["analyzed"] == 131
    assert sum(r["tokens"] for r in review.rows()) == 3375


@pytest.mark.parametrize("source,answer,reason", [(False, "no", "source_unavailable"),
                                                   (True, "unanswerable", "adequacy_unanswerable"),
                                                   (True, '{"adequate":false,"unanswerable":true}', "adequacy_unanswerable")])
def test_terminal_adequacy(source, answer, reason):
    clock = Clock()
    a = _loop_analyzer(clock)
    a.function_call_info_summary = dict(function="foo", address=A, function_source_code=source)
    a.organization_agent.query_text = lambda _: answer
    with pytest.raises(CandidateIncomplete, match=reason) as err:
        a._function_analysis_init()
    assert not err.value.retryable and clock.now == 1300


def test_empty_verdict_records_assessment():
    from tests.test_evidence_to_verdict import verdict
    assessment = {"why": "read only", "caller_could_break_it": "no"}
    a = verdict(json.dumps({"__assessment": assessment}), {"function": "foo", "address": A})
    row = a._candidate_record([f"foo@{A}"], True, "", 0)
    assert row["empty_verdict"] == {"reason": "empty_verdict", "assessment": assessment}
    assert not row["findings"]


@pytest.mark.parametrize("retrieved", [True, False])
def test_retrieved_source_is_scoped_to_the_candidate(review, retrieved):
    a = review.a
    a.function_call_info_summary = {"pattern": [{"address": addr, "function": "foo"} for addr in (A, B)]}
    a.generation_agent.query_json = lambda *args, **kw: {"source_code": [{"address": A, "function": "foo"}]}
    a._retrieve_source_code = lambda *_: [{"source_code": "function foo() {}"}] if retrieved else []
    a._retrieve_additional_info("source")
    a._record_evidence_gaps()
    assert ("no function source code" in a.evidence_gaps.get(f"foo@{A}", [])) == (not retrieved)
    assert a.evidence_gaps[f"foo@{B}"] == ["no function source code"]


def test_run_limit_includes_prior_stage_and_stops_before_transport(monkeypatch):
    from tests.test_reply_contracts import transport, completion
    client, sent = transport(monkeypatch, completion("[]"))
    monkeypatch.setenv("FAULTSEEKER_RUN_TOKENS", "100000")
    with agent.token_budget():
        with agent.provider_stage("classify"):
            charge(99999)
        with agent.provider_stage("analyze"), agent.token_budget("candidate"):
            with pytest.raises(agent.ProviderFailure, match="run_token_budget"):
                client.query_json("next")
    assert not sent
    with agent.token_budget():
        assert client.query_json("next") == []


def test_stage_two_structured_call_reasks_at_same_cap(monkeypatch):
    from tests.test_reply_contracts import transport, completion
    client, sent = transport(monkeypatch, completion('{"cut":', "length", 4096),
                             completion('Result {"ok":1}'))
    with agent.provider_stage("analyze"):
        assert client.query_json("question", expect=dict) == {"ok": 1}
    assert [r["max_tokens"] for r in sent] == [4096, 4096]
    assert "only" in sent[1]["messages"][-1]["content"].lower()


@pytest.mark.parametrize("lanes", [1, 2, 5])
@pytest.mark.parametrize("override,ceiling", [(None, 600), ("750", 750), ("1200", 1200)])
def test_attempt_covers_full_request(review, monkeypatch, capsys, lanes, override, ceiling):
    monkeypatch.delenv("FAULTSEEKER_ANALYSIS_SLOW_SECONDS", raising=False)
    monkeypatch.delenv("FAULTSEEKER_ANALYZE_TIMEOUT_SECONDS", raising=False)
    monkeypatch.delenv("FAULTSEEKER_CANDIDATE_SECONDS", raising=False)
    if override:
        monkeypatch.setenv("FAULTSEEKER_ANALYSIS_SLOW_SECONDS", override)
    primary = review.a._lanes[0]
    review.a._configured_lanes = [primary] + [f"reserve{i}" for i in range(lanes - 1)]
    transport = review.transports[primary]
    transport.script = ["ok"]
    with agent.provider_stage("analyze"):
        report(review, capsys)
    rows = review.run.stage_attempts["analyze"]
    assert len(rows) == len(transport.kwargs) == 2
    for row, sent in zip(rows, transport.kwargs):
        assert row["timeout_seconds"] >= ceiling
        assert row["request_timeout_seconds"] == sent["timeout"] == ceiling


@pytest.mark.parametrize("override", [None, "750", "1200"])
def test_candidate_covers_two_full_requests(review, monkeypatch, override):
    monkeypatch.delenv("FAULTSEEKER_CANDIDATE_SECONDS", raising=False)
    monkeypatch.delenv("FAULTSEEKER_ANALYSIS_SLOW_SECONDS", raising=False)
    if override:
        monkeypatch.setenv("FAULTSEEKER_ANALYSIS_SLOW_SECONDS", override)
    assert review.a._candidate_seconds() >= 2 * int(override or 600)
    if not override:
        assert review.a._candidate_seconds() == 1800


def test_measured_gateway_waits_fit_request_and_candidate(review, capsys):
    from tests.test_analysis_failover import PRIMARY
    waits = iter([451.1, 518.6])

    def answer(**kwargs):
        elapsed = next(waits)
        assert elapsed < kwargs["timeout"]
        review.clock.now += elapsed
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))],
                               usage=SimpleNamespace(prompt_tokens=27689, completion_tokens=15136))

    review.transports[PRIMARY].chat.completions.create = answer
    report(review, capsys)
    rows = review.run.stage_attempts["analyze"]
    assert [(r["model"], r["outcome"], r["latency_ms"]) for r in rows] == [
        (PRIMARY, "ok", 451100), (PRIMARY, "ok", 518600)]
    assert all(row["token_limit"] == 400000 and row["wall_limit_seconds"] == 1800
               for row in review.run.candidates)
