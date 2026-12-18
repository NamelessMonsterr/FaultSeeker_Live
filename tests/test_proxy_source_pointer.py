"""A candidate recorded against a proxy reads the implementation's source, so the model sees the code that runs.

Euler's donateToReserves(uint256,uint256) is called through 0xe025e3ca, a Proxy whose own source has no functions.
Naming it was not enough: the analysis looked up source by the candidate's own address and found nothing, which is
why candidate 12 of the Euler chain concluded nothing.
"""
import pytest

from faultseeker.function_analysis.function_analyzer import FunctionAnalyzer

PROXY = "0xe025e3ca2be02316033184551d4d3aa22024d9dc"
ETOKEN = "0xbb0d4bb654a21054af95456a3b29c63e8d1f4c0a"


def _analyzer(monkeypatch):
    a = object.__new__(FunctionAnalyzer)
    entry = {"path": "./EToken.sol", "start_line": 10, "end_line": 40,
             "content": "function donateToReserves(uint256 a, uint256 b) external { ... }"}
    a.contract_info = {PROXY: {"fallback": [{"path": "./Proxy.sol", "start_line": 1, "end_line": 1,
                                             "content": "fallback() external {}"}]},
                       ETOKEN: {"donateToReserves": [entry]}}
    a.proxy_implementations = {PROXY: ETOKEN}
    a.analysis_result = type("R", (), {"chain": "eth"})()
    return a


def test_a_proxy_candidate_reads_the_implementation_source(monkeypatch):
    a = _analyzer(monkeypatch)
    out = a._retrieve_source_code(PROXY, "donateToReserves")
    assert [o["path"] for o in out] == ["./EToken.sol"]
    assert "donateToReserves" in out[0]["source_code"]


def test_a_candidate_with_its_own_source_is_unaffected(monkeypatch):
    a = _analyzer(monkeypatch)
    out = a._retrieve_source_code(ETOKEN, "donateToReserves")
    assert [o["path"] for o in out] == ["./EToken.sol"]


def test_a_proxy_without_a_known_implementation_returns_nothing_rather_than_guessing(monkeypatch):
    a = _analyzer(monkeypatch)
    a.proxy_implementations = {}
    assert a._retrieve_source_code(PROXY, "donateToReserves") == []
