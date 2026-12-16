"""Resuming a chain across runs: the candidates an earlier run finished are carried into the next one, and only then."""
import os

from faultseeker.function_analysis.function_analyzer import FunctionAnalyzer, CARRY_VERSION, _CARRY_STATE_FIELDS


def _bare_analyzer(txn_hash="0x" + "ab" * 32, chain="ethereum", carry_out="", carry_in="", label=""):
    """An analyzer with no agents: the carry helpers only read and write the fields this test sets."""
    a = object.__new__(FunctionAnalyzer)
    a.txn_hash, a.chain = txn_hash, chain
    a.carry_out, a.carry_in, a.carry_in_label = carry_out, carry_in, label
    a.resumed_from = None
    a.carried_identities = set()
    a.examined_function_memo = []
    for field in _CARRY_STATE_FIELDS:
        setattr(a, field, {})
    return a


def test_a_finished_candidate_is_carried_into_the_next_run(tmp_path):
    carry = str(tmp_path / "carry.pkl")
    first = _bare_analyzer(carry_out=carry)
    first.potentially_vulnerable_functions = {"mint@0xabc": [{"confidence": "high", "evidence": "reentrancy"}]}
    first.reduction_log = {"mint@0xabc": ["reduced to fit"]}
    first.examined_function_memo = ["mint@0xabc", "swap@0xdef"]
    first._carry_save()

    second = _bare_analyzer(carry_in=carry, label="run-one")
    second._carry_load()

    assert second.resumed_from["run"] == "run-one" and second.resumed_from["candidates"] == 2
    assert second.examined_function_memo == ["mint@0xabc", "swap@0xdef"]
    assert second.potentially_vulnerable_functions["mint@0xabc"][0]["evidence"] == "reentrancy"
    assert second.carried_identities == {"mint@0xabc", "swap@0xdef"}


def test_a_carry_for_another_transaction_is_refused(tmp_path):
    carry = str(tmp_path / "carry.pkl")
    first = _bare_analyzer(carry_out=carry)
    first.examined_function_memo = ["mint@0xabc"]
    first._carry_save()

    other = _bare_analyzer(txn_hash="0x" + "cd" * 32, carry_in=carry, label="run-one")
    other._carry_load()
    assert other.resumed_from is None and other.examined_function_memo == []


def test_a_carry_from_another_version_is_refused(tmp_path):
    import pickle
    carry = str(tmp_path / "carry.pkl")
    with open(carry, "wb") as fh:
        pickle.dump({"version": CARRY_VERSION + 1, "txn_hash": "0x" + "ab" * 32, "chain": "ethereum",
                     "examined": ["mint@0xabc"], "state": {}}, fh)
    a = _bare_analyzer(carry_in=carry, label="run-one")
    a._carry_load()
    assert a.resumed_from is None and a.examined_function_memo == []


def test_a_missing_carry_file_is_a_cold_run_not_an_error(tmp_path):
    a = _bare_analyzer(carry_in=str(tmp_path / "nope.pkl"), label="run-one")
    a._carry_load()
    assert a.resumed_from is None
