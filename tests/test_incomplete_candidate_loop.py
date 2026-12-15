"""Partial progress is not completion (fail-closed, loop level).

A candidate's task loop may only mark the candidate examined when it ended with an explicit completion signal (the
adequacy check). Iteration exhaustion, or termination by an exception, stays incomplete even after earlier steps
succeeded or a finding was recorded. Incomplete candidates use the normal failure machinery (max 2 total attempts per candidate, redacted bounded detail, per-attempt mutable state rollback, cleared by a completed retry, Stage 2 raises
FunctionAnalysisIncomplete). Findings and other mutable state produced by a failed attempt must not leak into later
candidates or the final analyzer state.
OFFLINE: the model provider and Stage 1 are fakes (tests/pipeline_fakes.py); everything else is production code.
"""


import os

import pytest

try:
    from faultseeker.core.config import FaultSeekerConfig
    from faultseeker.core.pipeline import FaultSeekerPipeline
    from tests import pipeline_fakes as fakes
except ImportError as exc:
    pytest.skip(f"full requirements not installed: {exc}", allow_module_level=True)

from tests.conftest import USER_KEY, start_run, wait_final

HASH = "0x" + "c1c1" + "0" * 60
ID_FOO = f"foo@{fakes.A}"
ID_BAR = f"bar@{fakes.B}"


def pipeline(tmp_path, monkeypatch, scenario):
    state = fakes.install(scenario, monkeypatch.setattr)
    monkeypatch.setenv("OPENAI_API_KEY", USER_KEY)
    return FaultSeekerPipeline(FaultSeekerConfig(cache_dir=str(tmp_path / "cache"))), state


def analyze(p):
    return p.analyze_transaction(txn_hash=HASH, chain="bsc")


def assert_no_secrets(text):
    for secret in fakes.DECOYS + [USER_KEY]:
        assert secret not in text, f"secret decoy leaked: {secret[:12]}..."


# --------------------------------------------------------------------------- A: iteration cap after one good step

def test_A_iteration_cap_after_one_successful_step_is_incomplete(tmp_path, monkeypatch):
    p, state = pipeline(tmp_path, monkeypatch, "capped")
    with pytest.raises(RuntimeError) as err:
        analyze(p)
    message = str(err.value)
    assert "Stage 2 (Function Analysis) incomplete" in message and ID_FOO in message
    assert "iteration limit" in message
    assert_no_secrets(message)
    assert state.proc_failed >= 30, "reproduction check: the provider really failed ~30 times after the one good step"
    a = p.function_analyzer
    assert a.examined_function_memo == [], "iteration exhaustion must not mark the candidate examined"
    assert list(a.unresolved_failures) == [ID_FOO]
    assert state.attempts["foo"] == 2, "bounded: the pattern pass and one retry, never a third attempt"


# --------------------------------------------------------------------------- B: a finding, then the next step raises

def test_B_exception_after_a_recorded_finding_is_incomplete(tmp_path, monkeypatch):
    # The "finding" fixture records a finding during step 1, then raises ProviderDown
    # during the next step. The failed candidate attempt must roll that finding back.
    p, state = pipeline(tmp_path, monkeypatch, "finding")
    with pytest.raises(RuntimeError) as err:
        analyze(p)

    message = str(err.value)
    assert "Stage 2 (Function Analysis) incomplete" in message and ID_FOO in message
    assert "stopped by an error" in message
    assert_no_secrets(message)

    a = p.function_analyzer
    assert a.potentially_vulnerable_functions == {}, (
        "the finding recorded during the failed attempt must be rolled back"
    )
    assert a.examined_function_memo == []
    assert list(a.unresolved_failures) == [ID_FOO]
    assert state.attempts["foo"] == 1
    assert state.proc_failed == 1, "ProviderDown is terminal; the candidate must not be retried"


# --------------------------------------------------------------------------- retry / mixed / legitimate outcomes

def test_a_completed_retry_clears_the_unresolved_failure(tmp_path, monkeypatch):
    p, state = pipeline(tmp_path, monkeypatch, "cappedretry")
    result = analyze(p)                                         # first attempt hit the cap; the retry completed
    assert result["transaction_hash"] == HASH
    a = p.function_analyzer
    assert state.attempts["foo"] == 2
    assert a.unresolved_failures == {}, "no stale failure after a completed retry"
    assert a.failed_function_memo == {ID_FOO: 1} and ID_FOO in a.examined_function_memo


def test_mixed_complete_and_incomplete_candidates_finish_naming_only_the_incomplete_one(tmp_path, monkeypatch):
    """One candidate completed and one could not be analyzed: the run finishes, and the incomplete one is named with its
    reason in the coverage the report shows. The complete one is never named as a gap."""
    p, state = pipeline(tmp_path, monkeypatch, "mixedcap")
    result = analyze(p)
    a = p.function_analyzer
    assert ID_FOO in a.examined_function_memo and ID_BAR not in a.examined_function_memo
    assert list(a.named_gaps) == [ID_BAR]
    coverage = result["coverage"]
    assert coverage["limited"] is True and coverage["failed"] == [ID_BAR]
    rows = {r["function"] + "@" + r["address"]: r for r in result["function_results"]}
    assert rows[ID_BAR.replace("@", "@")]["execution"] == "failed"
    assert rows[ID_BAR]["failure"] or rows[ID_BAR]["reason"]


def test_explicit_completion_with_zero_findings_succeeds(tmp_path, monkeypatch):
    """guard: an analysis that the adequacy check completed, with nothing found, is a valid result"""
    p, state = pipeline(tmp_path, monkeypatch, "ok")
    result = analyze(p)
    a = p.function_analyzer
    assert result["potentially_vulnerable_functions"] == {} and a.unresolved_failures == {}
    assert sorted(a.examined_function_memo) == sorted([ID_FOO, ID_BAR])
    assert state.proc_failed == 0


def test_zero_eligible_candidates_still_succeeds(tmp_path, monkeypatch):
    """guard"""
    p, state = pipeline(tmp_path, monkeypatch, "zero")
    assert analyze(p)["transaction_hash"] == HASH and state.analyzed == []


# --------------------------------------------------------------------------- real worker / API / run files

def run_scenario(make_client, scenario):
    c = make_client(FAULTSEEKER_WORKER_MODULE="tests.pipeline_fake_worker")
    run_id = start_run(c, txn_hash="0x" + fakes.HASH_PREFIX[scenario] + "0" * 60)
    return c, run_id, wait_final(c, run_id, 90)["run"]


def everything_the_run_exposed(c, run_id):
    from faultseeker.server import settings
    texts = [c.get(f"/api/runs/{run_id}").text, c.get("/api/runs").text, c.get(f"/api/runs/{run_id}/result").text]
    for path in (settings.RUNS_DIR / run_id).rglob("*"):
        if path.is_file():
            texts.append(path.read_text(errors="replace"))
    return "\n".join(texts)


@pytest.mark.parametrize("scenario,reason", [("capped", "iteration limit"), ("finding", "stopped by an error")])
def test_api_mid_candidate_outage_ends_failed_and_result_is_rejected(make_client, scenario, reason):
    c, run_id, run = run_scenario(make_client, scenario)
    assert run["state"] == "failed", run
    err = run["error"]
    assert err["code"] == "analysis_incomplete" and ID_FOO in err["message"] and reason in err["message"]
    assert "provider key, quota and availability" in err["hint"]
    assert c.get(f"/api/runs/{run_id}/result").status_code in (404, 409), "no completed result for a failed run"
    from faultseeker.server import settings
    assert not (settings.RUNS_DIR / run_id / "result.json").exists()
    assert_no_secrets(everything_the_run_exposed(c, run_id))


def test_api_completed_retry_after_an_incomplete_attempt_completes(make_client):
    c, run_id, run = run_scenario(make_client, "cappedretry")
    assert run["state"] == "completed", run
    assert c.get(f"/api/runs/{run_id}/result").status_code == 200
    assert_no_secrets(everything_the_run_exposed(c, run_id))


def test_api_explicit_completion_with_no_findings_completes(make_client):
    c, run_id, run = run_scenario(make_client, "ok")
    assert run["state"] == "completed", run
    assert c.get(f"/api/runs/{run_id}/result").status_code == 200


# --------------------------------------------------------------- retry budget and provider outages

def _bare_analyzer():
    from faultseeker.function_analysis.function_analyzer import FunctionAnalyzer
    a = object.__new__(FunctionAnalyzer)
    a.attempted_function_memo, a.examined_function_memo = [], []
    a.failed_function_memo, a.unresolved_failures = {}, {}
    a.task_tree, a.function_call_info_summary, a.current_task = {}, {}, {}
    a.processing_result, a.understanding_result = {}, ""
    a.potentially_vulnerable_functions, a.children_call_memo_single, a.children_call_memo = {}, {}, {}
    a.repeated_patterns, a.verdict_rejections, a.reduction_log = [], {}, {}
    a._record_evidence_gaps = lambda: None
    return a


def test_a_candidate_stopped_by_a_provider_failure_is_not_retried(monkeypatch):
    """A provider outage is global: retrying a whole candidate into the same outage burns its budget and can cascade across
    the run, so it stops the candidate once and the report names it. Pinned here because run 2f381a8c89254ae7 lost two
    candidates to a null content and the temptation was to spend the second attempt."""
    from faultseeker.function_analysis.function_analyzer import CandidateIncomplete
    calls = []

    def init():
        calls.append(1)
        raise CandidateIncomplete("stopped by a provider failure without an adequacy confirmation after 2 completed step(s); "
                                  "last error ProviderFailure: the provider returned null content")

    a = _bare_analyzer()
    monkeypatch.setattr(a, "_function_analysis_init", init)
    detail = a._run_candidate(["foo@0x" + "1" * 40], "foo")
    assert len(calls) == 1
    assert "ProviderFailure" in detail
    assert a._provider_caused(detail)


def test_a_retryable_incomplete_uses_both_attempts(monkeypatch):
    from faultseeker.function_analysis.function_analyzer import CandidateIncomplete
    calls = []

    def init():
        calls.append(1)
        raise CandidateIncomplete("the verdict could not be read", retryable=True)

    a = _bare_analyzer()
    monkeypatch.setattr(a, "_function_analysis_init", init)
    monkeypatch.setattr("time.sleep", lambda _s: None)
    a._run_candidate(["foo@0x" + "1" * 40], "foo")
    assert len(calls) == 2
