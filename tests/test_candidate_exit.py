"""Offline candidate exits. The Euler fixture uses the supplied entry 9 excerpt only."""
import json

import pytest

from faultseeker.server.results import normalize
from tests.test_analysis_failover import review, entry, A, B, PRIMARY

ADDRESS = "0xbb0d4bb654a21054af95456a3b29c63e8d1f4c0a"
KEY = "donateToReserves_" + ADDRESS
IDENTITY = "donateToReserves@" + ADDRESS
QUOTE = ("assetStorage.reserveBalance = assetCache.reserveBalance = "
         "encodeSmallAmount(assetCache.reserveBalance + amount);")
EXCERPT = ("Function source shows " + QUOTE + " where assetCache.reserveBalance is uint96 ... "
           "and amount can be up to MAX_SANE_AMOUNT (2^112-1 per encodeAmount) ... "
           "Sum can exceed 2^96-1 by factor of 65536x, causing revert ... "
           "Reserve saturation permanently blocks all future donations.")


def prepare(review, key, evidence, answer="no", *, source=None):
    a = review.a
    del a._function_analysis_init  # exercise the real loop, verdict parser and checkpoint
    a.functions_to_be_inspected = {key: entry()}
    a.tx_analysis = {"function_call_loc_memo": {}}
    a.cheatsheet = []
    a._select_task = lambda: setattr(a, "current_task", {"task_description": "review"})
    a._update_current_understanding = lambda **kw: None
    a._update_task_tree = lambda: None
    a._perform_task = lambda: None
    if source:
        name, address, code = source
        a.generation_agent.query_json = lambda *args, **kwargs: {
            "source_code": [{"function": name, "address": address}]}
        a._retrieve_source_code = lambda *_: [{"path": "Example.sol", "source_code": code}]
        a._perform_task = lambda: a._retrieve_additional_info("fetch source")
    verdict = {key: {"evidence": evidence, "confidence_score": 0.9},
               "__assessment": {"caller_could_break_it": "yes"}} if evidence else {}
    review.transports[PRIMARY].script = ["tree", json.dumps(verdict), "{}", "{}", answer]
    return a


@pytest.mark.parametrize("answer", ["no", "unanswerable", '{"adequate":false}'])
def test_accepted_finding_survives_inadequacy_without_source(review, answer):
    a = prepare(review, f"foo_{A}", "trace evidence", answer)
    a._review_function_calls()
    row, = review.rows()
    assert row["ok"] and not row["reason"]
    assert row["findings"][f"foo@{A}"]["confidence_score"] == [0.9]
    gaps = row["evidence_gaps"][f"foo@{A}"]
    assert "no function source code" in gaps and "adequacy not confirmed" in gaps
    assert a.coverage_report()["analyzed"] == 1
    assert a.function_results()[0]["execution"] == "completed"


def test_prior_finding_does_not_complete_next_sourceless_candidate(review):
    a = prepare(review, f"foo_{A}", "trace evidence")
    a.functions_to_be_inspected[f"bar_{B}"] = entry()
    review.transports[PRIMARY].script.extend(["tree", "{}", "{}", "{}", "no"])
    a._review_function_calls()
    first, second = review.rows()
    assert not second["ok"] and "source_unavailable" in second["reason"]
    assert not second["findings"] and first["ok"]


def test_retrieval_overrides_snapshot(review):
    a = prepare(review, f"foo_{A}", None, "yes", source=("foo", A, "function foo() {}"))
    a._review_function_calls()
    row, = review.rows()
    assert row["ok"] and not row["evidence_gaps"]
    assert a.coverage_report()["source_missing_count"] == 0


def test_euler_entry_9_excerpt_reaches_report(review):
    a = prepare(review, KEY, EXCERPT, source=("encodeAmount", ADDRESS, "function encodeAmount() {}"))
    review.transports[PRIMARY].script.append(json.dumps([KEY]))
    a._review_function_calls()
    row, = review.rows()
    assert row["ok"] and row["findings"][IDENTITY]["confidence_score"] == [0.9]
    assert row["evidence_gaps"][IDENTITY] == ["adequacy not confirmed"]
    assert a.coverage_report()["source_missing_count"] == 0
    assert a.coverage_report()["evidence_limited"]
    a._process_potentially_vulnerable_functions()
    a._rank_potentially_vulnerable_functions()
    report = normalize({"ranked_suspicious_functions": a.ranked_result,
                        "potentially_vulnerable_functions": a.potentially_vulnerable_functions,
                        "function_results": a.function_results(), "evidence_gaps": a.evidence_gaps})
    finding, = report["ranking"]
    assert (finding["function"], finding["address"], finding["confidence_score"]) == (
        "donateToReserves", ADDRESS, 0.9)
    assert finding["evidence"] == [EXCERPT]
    assert not any("No source code" in warning for warning in report["warnings"])
    assert any("adequacy" in warning.lower() for warning in report["warnings"])


@pytest.mark.parametrize("helper,address,body", [
    ("other", A, "function other() {}"),
    ("helper", B, "function helper() {}"),
    ("helper", A, "  "),
])
def test_unrelated_or_empty_source_does_not_erase_gap(review, helper, address, body):
    a = prepare(review, f"foo_{A}", "trace mentions helper()", "yes", source=(helper, address, body))
    a._review_function_calls()
    row, = review.rows()
    assert row["ok"] and row["evidence_gaps"][f"foo@{A}"] == ["no function source code"]
