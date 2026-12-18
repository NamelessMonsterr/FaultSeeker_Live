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
