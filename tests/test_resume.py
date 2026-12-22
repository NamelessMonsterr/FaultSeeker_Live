"""A container restart costs one candidate, not the run: every finished candidate is written as it lands, and a later
run of the same transaction carries on from the first candidate with no record."""
import json

import faultseeker.function_analysis.function_analyzer as fa
from faultseeker.function_analysis.function_analyzer import FunctionAnalyzer, _CARRY_STATE_FIELDS


def _bare_analyzer(txn_hash="0x" + "ab" * 32, chain="eth", carry_out="", carry_in="", label=""):
    """An analyzer with no agents: the record helpers only read and write the fields this test sets."""
    a = object.__new__(FunctionAnalyzer)
    a.txn_hash, a.chain = txn_hash, chain
    a.carry_out, a.carry_in, a.carry_in_label = carry_out, carry_in, label
    a.resumed_from = None
    a.carried_identities = set()
    a.candidates_done = 0
    a.examined_function_memo = []
    a.failed_function_memo = {}
    a.unresolved_failures = {}
    for field in _CARRY_STATE_FIELDS:
        setattr(a, field, {})
    return a


def test_a_finished_candidate_is_written_the_moment_it_finishes(tmp_path):
    record = str(tmp_path / "candidates.jsonl")
    a = _bare_analyzer(carry_out=record)
    a.potentially_vulnerable_functions = {"mint_0xabc": [{"confidence": "high", "evidence": "reentrancy"}]}
    a.reduction_log = {"mint@0xabc": ["reduced to fit"]}
    a._carry_append(a._candidate_record(["mint@0xabc"], True, "", 1234))

    lines = [json.loads(l) for l in open(record).read().splitlines() if l.strip()]
    assert len(lines) == 1
    assert lines[0]["identities"] == ["mint@0xabc"] and lines[0]["ok"] is True and lines[0]["tokens"] == 1234
    assert lines[0]["findings"]["mint@0xabc"][0]["evidence"] == "reentrancy"


def test_the_next_run_carries_the_recorded_candidates_and_their_verdicts(tmp_path):
    record = str(tmp_path / "candidates.jsonl")
    first = _bare_analyzer(carry_out=record)
    first.potentially_vulnerable_functions = {"mint_0xabc": [{"confidence": "high", "evidence": "reentrancy"}]}
    first._carry_append(first._candidate_record(["mint@0xabc"], True, "", 900))
    first._carry_append(first._candidate_record(["swap@0xdef"], False, "ModelResponseError: unusable verdict key", 300))

    second = _bare_analyzer(carry_in=record, label="run-one")
    second._carry_load()

    assert second.resumed_from["run"] == "run-one" and second.resumed_from["candidates"] == 2
    assert "mint@0xabc" in second.examined_function_memo
    assert second.potentially_vulnerable_functions["mint_0xabc"][0]["evidence"] == "reentrancy"
    # A candidate that failed keeps its reason instead of being silently retried or silently dropped.
    assert second.unresolved_failures["swap@0xdef"] == "ModelResponseError: unusable verdict key"
    assert second.failed_function_memo["swap@0xdef"] == second.MAX_CANDIDATE_ATTEMPTS
    assert second.carried_identities == {"mint@0xabc", "swap@0xdef"}


def test_a_record_of_another_transaction_is_refused(tmp_path):
    record = str(tmp_path / "candidates.jsonl")
    first = _bare_analyzer(carry_out=record)
    first._carry_append(first._candidate_record(["mint@0xabc"], True, "", 10))

    other = _bare_analyzer(txn_hash="0x" + "cd" * 32, carry_in=record, label="run-one")
    other._carry_load()
    assert other.resumed_from is None and other.examined_function_memo == []


def test_a_damaged_line_does_not_lose_the_rest(tmp_path):
    record = str(tmp_path / "candidates.jsonl")
    first = _bare_analyzer(carry_out=record)
    first._carry_append(first._candidate_record(["mint@0xabc"], True, "", 10))
    with open(record, "a") as fh:
        fh.write("{not json\n")

    second = _bare_analyzer(carry_in=record, label="run-one")
    second._carry_load()
    assert second.resumed_from["candidates"] == 1 and second.resumed_from["skipped_lines"] == 1


def test_a_missing_record_is_a_cold_run_not_an_error(tmp_path):
    a = _bare_analyzer(carry_in=str(tmp_path / "nope.jsonl"), label="run-one")
    a._carry_load()
    assert a.resumed_from is None


def test_a_wall_clock_stop_is_retried_once_with_a_raised_budget_then_frozen(tmp_path):
    """A candidate its own budget cut short was not judged, so it gets one attempt at double the budget.

    Run 6b1b4b3aafbc4797 lost computeLiquidity@0x3297c8db that way. If it stops on budget again at the raised setting it
    is frozen as a named gap, so a candidate that can never finish cannot loop across runs.
    """
    record = str(tmp_path / "candidates.jsonl")
    first = _bare_analyzer(carry_out=record)
    first._carry_append(first._candidate_record(["mint@0xabc"], False,
                                                "CandidateIncomplete: stopped because the candidate's wall-clock budget ended", 10))
    first._budget_raised_attempt = True
    first._carry_append(first._candidate_record(["burn@0x123"], False,
                                                "CandidateIncomplete: stopped because the candidate's wall-clock budget ended", 10))

    second = _bare_analyzer(carry_in=record, label="run-one")
    second._carry_load()

    assert second._candidate_pending("mint@0xabc") is True
    assert "mint@0xabc" in second.deferred_budget_retry          # retried once, at the end of the run, with a raised budget
    assert second._candidate_pending("burn@0x123") is False      # already had the raised budget: frozen as a named gap
    assert second.unresolved_failures["burn@0x123"].startswith("CandidateIncomplete:")


def test_the_raised_budget_is_double_the_default_and_capped(monkeypatch):
    a = _bare_analyzer()
    monkeypatch.setenv("FAULTSEEKER_CANDIDATE_SECONDS", "900")
    assert a._candidate_budget_seconds() == 900
    assert a._candidate_budget_seconds(budget_raised=True) == 1800
    monkeypatch.setenv("FAULTSEEKER_CANDIDATE_SECONDS", "7000")
    assert a._candidate_budget_seconds(budget_raised=True) == 7200          # capped, never unbounded


def test_a_candidate_the_provider_killed_stays_pending_instead_of_becoming_a_permanent_gap(tmp_path):
    """Run 3e37e2babde844f3 lost 39 candidates to the provider answering "DEGRADED function cannot be invoked".

    Carrying those as named gaps would have made a provider outage permanent: no later run would ever analyse them.
    """
    record = str(tmp_path / "candidates.jsonl")
    first = _bare_analyzer(carry_out=record)
    first._carry_append(first._candidate_record(["mint@0xabc"], False,
                                                "ProviderFailure: the provider call failed (BadRequestError HTTP 400)", 0))
    first._carry_append(first._candidate_record(["swap@0xdef"], False,
                                                "CandidateIncomplete: stopped by a provider failure without an adequacy confirmation", 0))
    first._carry_append(first._candidate_record(["burn@0x123"], False, "ModelResponseError: unusable verdict key", 10))

    second = _bare_analyzer(carry_in=record, label="run-one")
    second._carry_load()

    assert second._candidate_pending("mint@0xabc") is True and second._candidate_pending("swap@0xdef") is True
    assert second.unresolved_failures["mint@0xabc"].startswith("ProviderFailure:")
    # A failure that was the analysis concluding is still a gap, not a retry.
    assert second._candidate_pending("burn@0x123") is False
    assert "burn@0x123" in second.carried_identities and "mint@0xabc" not in second.carried_identities


def test_a_failed_candidate_keeps_the_rejections_that_explain_it(tmp_path):
    """When the verdict named a function the parser could not use, the key it used is the only evidence of why.

    Filtering rejections by candidate identity dropped exactly that case: the record showed an empty rejection map for
    a candidate that failed on an unusable verdict key.
    """
    record = str(tmp_path / "candidates.jsonl")
    a = _bare_analyzer(carry_out=record)
    a.verdict_rejections = {"someModelSpelling(0xdead)": "not a <function>_<address> key"}
    a._carry_append(a._candidate_record(["mint@0xabc"], False, "ModelResponseError: unusable verdict key", 10))
    line = json.loads(open(record).read().splitlines()[0])
    assert line["ok"] is False
    assert line["verdict_rejections"] == {"someModelSpelling(0xdead)": "not a <function>_<address> key"}


def test_a_finished_candidate_still_only_keeps_its_own_rejections(tmp_path):
    record = str(tmp_path / "candidates.jsonl")
    a = _bare_analyzer(carry_out=record)
    a.verdict_rejections = {"mint@0xabc": "empty evidence", "burn@0xdef": "empty evidence"}
    a._carry_append(a._candidate_record(["mint@0xabc"], True, "", 10))
    line = json.loads(open(record).read().splitlines()[0])
    assert list(line["verdict_rejections"]) == ["mint@0xabc"]


def test_the_deferred_retry_runs_at_the_end_and_only_for_pending_candidates(tmp_path, monkeypatch):
    """The raised-budget retry happens after the normal loop, so a slow candidate cannot eat the run."""
    record = str(tmp_path / "candidates.jsonl")
    first = _bare_analyzer(carry_out=record)
    first._carry_append(first._candidate_record(["mint@0xabc"], False,
                                                "CandidateIncomplete: stopped because the candidate's wall-clock budget ended", 10))
    second = _bare_analyzer(carry_in=record, label="run-one")
    second._carry_load()

    ran = []
    second._retrieve_related_info = lambda address, function: {}
    second.tx_analysis = {}
    second._run_candidate = lambda identities, label, budget_raised=False: ran.append((identities, label, budget_raised))
    second._run_deferred_budget_retries()
    assert ran == [(["mint@0xabc"], "mint (raised budget)", True)]

    # A candidate that finished elsewhere is not retried again.
    second.examined_function_memo.append("mint@0xabc")
    ran.clear()
    second._run_deferred_budget_retries()
    assert ran == []


def test_a_second_resume_keeps_what_the_first_one_carried(tmp_path):
    """Run 868334228aba47e9 resumed from 6b1b4b3aafbc4797 and saw only its own 5 lines.

    glm's 14 analysed candidates, carried into 6b1b4b3aafbc4797 from 3e37e2babde844f3, were back on the work list and
    would have been judged again by a different model. A resume passes on what it carries.
    """
    first = str(tmp_path / "first.jsonl")
    a = _bare_analyzer(carry_out=first)
    a.potentially_vulnerable_functions = {"mint_0xabc": [{"confidence": "high", "evidence": "reentrancy"}]}
    a._carry_append(a._candidate_record(["mint@0xabc"], True, "", 10))
    a._carry_append(a._candidate_record(["swap@0xdef"], False, "ProviderFailure: timeout", 5))

    second = str(tmp_path / "second.jsonl")
    b = _bare_analyzer(carry_out=second, carry_in=first, label="run-one")
    b._carry_load()
    # The provider-killed candidate is retried here, so it gets a fresh line; the analysed one is passed on.
    b._carry_append(b._candidate_record(["swap@0xdef"], True, "", 7))

    third = _bare_analyzer(carry_in=second, label="run-two")
    third._carry_load()
    assert "mint@0xabc" in third.examined_function_memo
    assert third.potentially_vulnerable_functions["mint_0xabc"][0]["evidence"] == "reentrancy"
    assert "swap@0xdef" in third.examined_function_memo
    assert third.resumed_from["candidates"] == 2


def test_a_deferred_candidate_is_not_taken_by_the_normal_loop_first(tmp_path):
    """Run bbceb2d7fdd54624 hit this: the inline loop retried computeLiquidity at the default budget, spent it again,
    marked the candidate failed, and the deferred pass then found it no longer pending - so the raised-budget retry the
    rule promises would never have happened."""
    record = str(tmp_path / "candidates.jsonl")
    first = _bare_analyzer(carry_out=record)
    first._carry_append(first._candidate_record(["mint@0xabc"], False,
                                                "CandidateIncomplete: stopped because the candidate's wall-clock budget ended", 10))
    second = _bare_analyzer(carry_in=record, label="run-one")
    second._carry_load()
    assert second._candidate_pending("mint@0xabc") is True            # still owed an analysis
    assert second._candidate_inline_pending("mint@0xabc") is False    # but only at the end, at the raised budget
