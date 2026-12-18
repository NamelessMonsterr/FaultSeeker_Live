"""Every function the transaction calls, named by its own contract's ABI, is a candidate in its own right.

The Euler chain dropped the EToken: the model itself named 36f022aa_0xbb0d4bb6 in a verdict and the analysis rejected it
as "not a candidate of this analysis", because selection had kept only the proxy copy. The code that runs must be a
candidate at the address that runs it.
"""
import pytest

from faultseeker.data_collection import signature_lookup
from faultseeker.function_analysis.function_analyzer import FunctionAnalyzer

PROXY = "0xe025e3ca2be02316033184551d4d3aa22024d9dc"
ETOKEN = "0xbb0d4bb654a21054af95456a3b29c63e8d1f4c0a"


def _analyzer(edges, calls, names):
    a = object.__new__(FunctionAnalyzer)
    a.proxy_implementations = edges
    a.txn_seq = {"address_calls": calls}
    a.analysis_result = type("R", (), {"chain": "eth"})()
    return a


@pytest.fixture(autouse=True)
def _abi(monkeypatch):
    table = {ETOKEN: {"36f022aa": "donateToReserves"}}
    monkeypatch.setattr(signature_lookup, "name_for_selector",
                        lambda chain_id, address, selector: (table.get(str(address).lower()) or {}).get(selector))


def test_a_called_contract_is_a_candidate_at_its_own_address():
    a = _analyzer({}, {ETOKEN: ["36f022aa"]}, None)
    assert a._implementation_candidates() == [f"donateToReserves@{ETOKEN}"]


def test_a_proxy_selector_is_named_through_the_implementation_it_dispatches_to():
    a = _analyzer({PROXY: ETOKEN}, {PROXY: ["36f022aa"]}, None)
    assert a._implementation_candidates() == [f"donateToReserves@{PROXY}"]


def test_an_unnamable_selector_does_not_become_a_candidate():
    a = _analyzer({}, {PROXY: ["deadbeef"]}, None)
    assert a._implementation_candidates() == []


def test_an_identity_the_selection_already_covers_is_not_duplicated():
    a = _analyzer({}, {ETOKEN: ["donateToReserves"]}, None)
    assert a._implementation_candidates() == [f"donateToReserves@{ETOKEN}"]
    assert a._implementation_candidates(exclude={f"donateToReserves@{ETOKEN}"}) == []


def test_a_named_trace_call_survives_selection_dropping_it():
    """The EToken was called, named from its own ABI, and still never analysed because selection kept the proxy copy."""
    a = _analyzer({}, {ETOKEN: ["deposit", "donateToReserves", "withdraw"]}, None)
    got = a._implementation_candidates(exclude={f"deposit@{ETOKEN}"})
    assert got == [f"donateToReserves@{ETOKEN}", f"withdraw@{ETOKEN}"]


def test_the_candidate_list_print_does_not_use_a_ranker_only_helper():
    """The list is printed from the analyzer, which has no _call_identity: that helper lives on the ranker.

    It crashed a live run with AttributeError before the first candidate started. The identity is built inline now, so
    this pins that the analyzer's source contains no such call.
    """
    import inspect
    from faultseeker.function_analysis import function_analyzer as mod
    src = inspect.getsource(mod)
    assert "self._call_identity(" not in src
    assert "candidates to be analyzed (named, by address):" in src


def test_the_chain_id_falls_back_to_the_trace(monkeypatch):
    """A candidate list is built before the analysis result is populated: the ABI lookup must still know the chain.

    Without the fallback _chain_id() returned None, selectors_at skipped both the explorer and Sourcify, and every name
    came back empty - the list printed an empty trace_functions_kept_whole and the EToken was missing again.
    """
    a = object.__new__(FunctionAnalyzer)
    a.txn_seq = {"chain": "eth"}
    a.analysis_result = type("R", (), {"chain": ""})()
    assert a._chain_id() == 1


def test_the_analysis_result_chain_still_wins(monkeypatch):
    a = object.__new__(FunctionAnalyzer)
    a.txn_seq = {"chain": "eth"}
    a.analysis_result = type("R", (), {"chain": "bsc"})()
    assert a._chain_id() == 56


def test_the_kept_whole_pass_builds_the_same_summary_shape():
    """A summary with 'function' but no 'calls' made _retrieve_children_calls raise KeyError('calls') on every kept-whole
    candidate: balanceOf, approve and flashLoan all died after 0 completed steps in run b516845557fe44be."""
    import inspect
    from faultseeker.function_analysis import function_analyzer as mod
    src = inspect.getsource(mod)
    assert "'appreance_count': len((self.tx_analysis or {}).get('function_call_loc_memo', {}).get(key) or [])" in src
    assert "'calls': list((self.tx_analysis or {}).get('function_call_loc_memo', {}).get(key) or [])" in src
