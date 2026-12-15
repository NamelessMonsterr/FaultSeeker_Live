"""Selector to name and name to selector, proven from public sources (OFFLINE; the HTTP client is a fake).

The point of this module is that a name is only ever matched to a selector when a source proves it. These tests pin the
two sources, the failure path (no proof, never a match) and the caching.
"""
import io
import json

import pytest

try:
    from faultseeker.data_collection import signature_lookup
except ImportError as exc:
    pytest.skip(f"full requirements not installed: {exc}", allow_module_level=True)


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def fake_urlopen(payload, seen=None):
    def _open(request, timeout=None):
        if seen is not None:
            seen.append(request.full_url if hasattr(request, "full_url") else str(request))
        return FakeResponse(json.dumps(payload).encode())
    return _open


@pytest.fixture(autouse=True)
def clear_caches():
    signature_lookup._by_selector.clear()
    signature_lookup._abi_by_address.clear()
    yield
    signature_lookup._by_selector.clear()
    signature_lookup._abi_by_address.clear()


def test_the_signature_database_gives_the_names_registered_for_a_selector(monkeypatch):
    seen = []
    payload = {"results": [{"text_signature": "swap(uint256,uint256)"}, {"text_signature": "swap()"}]}
    monkeypatch.setattr(signature_lookup.urllib.request, "urlopen", fake_urlopen(payload, seen))
    assert signature_lookup.names_for_selector("0x0dfe1681") == {"swap"}
    assert "hex_signature=0x0dfe1681" in seen[0]


def test_an_unreachable_database_proves_nothing_and_is_not_cached(monkeypatch):
    calls = []

    def boom(request, timeout=None):
        calls.append(1)
        raise OSError("network down")

    monkeypatch.setattr(signature_lookup.urllib.request, "urlopen", boom)
    assert signature_lookup.names_for_selector("0x0dfe1681") == set()
    assert signature_lookup.names_for_selector("0x0dfe1681") == set()
    assert len(calls) == 2, "a failed lookup must not be cached as if it had answered"


def test_the_contract_abi_proves_name_to_selector(monkeypatch):
    abi = [{"type": "function", "name": "swap", "inputs": [{"type": "uint256"}, {"type": "uint256"}]},
           {"type": "event", "name": "Swap", "inputs": []}]
    monkeypatch.delenv("ETHERSCAN_API_KEY", raising=False)
    monkeypatch.setattr(signature_lookup.urllib.request, "urlopen",
                        fake_urlopen({"output": {"abi": abi}}))
    selectors = signature_lookup.selectors_at(1, "0x" + "ab" * 20)
    assert selectors == {"swap": "0xd96073cf"}
    assert signature_lookup.selector_for_name(1, "0x" + "ab" * 20, "swap") == "0xd96073cf"
    assert signature_lookup.selector_for_name(1, "0x" + "ab" * 20, "notThere") is None


def test_no_source_at_all_means_no_proof(monkeypatch):
    def not_found(request, timeout=None):
        raise OSError("404")

    monkeypatch.delenv("ETHERSCAN_API_KEY", raising=False)
    monkeypatch.setattr(signature_lookup.urllib.request, "urlopen", not_found)
    assert signature_lookup.selectors_at(56, "0x" + "cd" * 20) == {}
    assert signature_lookup.selector_for_name(56, "0x" + "cd" * 20, "swap") is None
