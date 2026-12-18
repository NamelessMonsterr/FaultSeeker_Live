"""Proxy calls are named and judged against the implementation they forward to.

Euler's 0xe025e3ca is a Proxy whose fallback re-sends every call to `creator` through dispatch() (0xe9c4a3ac).
The trace therefore records donateToReserves(uint256,uint256) as "36f022aa" against the proxy, whose own ABI has no
functions, so that candidate was analysed with no code for the function it was asked about.
"""
import pytest

from faultseeker.data_collection import signature_lookup
from faultseeker.data_collection.trace_parser import TraceParser

PROXY = "0xe025e3ca2be02316033184551d4d3aa22024d9dc"
ETOKEN = "0xbb0d4bb654a21054af95456a3b29c63e8d1f4c0a"
DISPATCH = "e9c4a3ac"

TRACE = f"""  [100] {PROXY}::36f022aa(0x0, 5)
  └─ [90] {ETOKEN}::{DISPATCH}(0x36f022aa, 0x0, 5)
"""


def test_a_proxy_call_is_named_from_the_implementation_it_dispatches_to(monkeypatch):
    def name_for_selector(chain_id, address, selector):
        if address.lower() == ETOKEN.lower() and selector == "36f022aa":
            return "donateToReserves"
        return None
    monkeypatch.setattr(signature_lookup, "name_for_selector", name_for_selector)

    parser = TraceParser(chain_id=1)
    root = parser.parse(TRACE)
    names = []

    def walk(node):
        if getattr(node, "type", "") == "call":
            names.append((node.address.lower(), node.function))
        for child in getattr(node, "children", []) or []:
            walk(child)
    walk(root)
    assert (PROXY, "donateToReserves") in names, "the proxy's call takes the implementation's name"


def test_without_a_dispatch_edge_nothing_is_invented(monkeypatch):
    monkeypatch.setattr(signature_lookup, "name_for_selector", lambda chain_id, address, selector: None)
    parser = TraceParser(chain_id=1)
    root = parser.parse(f"  [100] {PROXY}::36f022aa(0x0, 5)\n")
    assert root.function == "36f022aa"
