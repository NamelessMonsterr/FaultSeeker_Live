"""A bare selector is named from the contract's own ABI, so the analysis sees donateToReserves and not "36f022aa".

The trace prints a raw selector when Foundry cannot name it, and canonicalize() only resolves the bundled table.
Euler's EToken is verified with donateToReserves(uint256,uint256) in its ABI, so the exploit's own function reached
the analysis as a hash and no named verdict could be produced.
"""
import pytest

from faultseeker.data_collection import signature_lookup
from faultseeker.data_collection.trace_parser import TraceParser

ETOKEN = "0xbb0d4bb654a21054af95456a3b29c63e8d1f4c0a"


def test_a_selector_is_named_from_the_contract_abi(monkeypatch):
    monkeypatch.setattr(signature_lookup, "selectors_at",
                        lambda chain_id, address: {"donateToReserves": "0x36f022aa", "mint": "0x1b2ef1ca"})
    assert signature_lookup.name_for_selector(1, ETOKEN, "0x36f022aa") == "donateToReserves"
    assert signature_lookup.name_for_selector(1, ETOKEN, "36f022aa") == "donateToReserves"


def test_an_unknown_selector_stays_a_selector(monkeypatch):
    monkeypatch.setattr(signature_lookup, "selectors_at", lambda chain_id, address: {})
    assert signature_lookup.name_for_selector(1, ETOKEN, "0xdeadbeef") is None


def test_an_ambiguous_selector_is_not_guessed(monkeypatch):
    monkeypatch.setattr(signature_lookup, "selectors_at",
                        lambda chain_id, address: {"a": "0x36f022aa", "b": "0x36f022aa"})
    assert signature_lookup.name_for_selector(1, ETOKEN, "0x36f022aa") is None


def test_the_trace_parser_names_the_euler_selector(monkeypatch):
    monkeypatch.setattr(signature_lookup, "name_for_selector",
                        lambda chain_id, address, selector: "donateToReserves" if selector == "36f022aa" else None)
    parser = TraceParser(chain_id=1)
    node = parser._parse_node(f"[123] {ETOKEN}::36f022aa(0x0, 5)")
    assert node.function == "donateToReserves"
    assert node.selector == "36f022aa", "the selector is kept alongside the name"


def test_without_a_chain_id_the_bundled_table_is_all_there_is(monkeypatch):
    calls = []
    monkeypatch.setattr(signature_lookup, "name_for_selector",
                        lambda chain_id, address, selector: calls.append(chain_id) or "donateToReserves")
    parser = TraceParser()                      # no chain id: nothing to ask the ABI with
    node = parser._parse_node(f"[123] {ETOKEN}::36f022aa(0x0, 5)")
    assert node.function == "36f022aa"
    assert calls == []
