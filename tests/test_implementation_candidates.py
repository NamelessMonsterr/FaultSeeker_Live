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


def test_a_named_call_is_not_duplicated():
    a = _analyzer({}, {ETOKEN: ["donateToReserves"]}, None)
    assert a._implementation_candidates() == []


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
