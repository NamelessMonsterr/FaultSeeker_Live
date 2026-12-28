"""Source that Sourcify does not carry comes from the explorer, so functions are named rather than left as selectors.

Euler's EToken (0xbb0d4bb6...) is verified on Etherscan with donateToReserves(uint256,uint256) in its ABI and has no
Sourcify match. Without this fallback every function in that transaction came out as a bare selector - the exploit's
own function was analysed as "36f022aa" - and a named verdict could never be produced.
"""
import io
import json

import pytest

from faultseeker.data_collection import source_fetcher


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def fake_urlopen(payload):
    def _open(request, timeout=0):
        return FakeResponse(json.dumps(payload).encode())
    return _open


def test_a_single_solidity_blob_is_written_under_the_contract_name(tmp_path, monkeypatch):
    payload = {"status": "1", "result": [{"ContractName": "EToken", "SourceCode": "contract EToken {}",
                                          "Implementation": ""}]}
    monkeypatch.setattr(source_fetcher.urllib.request, "urlopen", fake_urlopen(payload))
    sources, implementation = source_fetcher._etherscan_sources(1, "0xbb0d4bb6")
    assert implementation is None
    assert list(sources) == ["EToken.sol"] and sources["EToken.sol"]["content"] == "contract EToken {}"


def test_a_standard_json_reply_is_unwrapped_into_its_file_map(monkeypatch):
    standard = {"sources": {"contracts/EToken.sol": {"content": "contract EToken {}"},
                            "contracts/BaseLogic.sol": {"content": "contract BaseLogic {}"}}}
    payload = {"status": "1", "result": [{"ContractName": "EToken",
                                          "SourceCode": "{{" + json.dumps(standard)[1:-1] + "}}",
                                          "Implementation": ""}]}
    monkeypatch.setattr(source_fetcher.urllib.request, "urlopen", fake_urlopen(payload))
    sources, _ = source_fetcher._etherscan_sources(1, "0xbb0d4bb6")
    assert set(sources) == {"contracts/EToken.sol", "contracts/BaseLogic.sol"}


def test_an_explorer_error_is_not_reported_as_no_verified_match(monkeypatch):
    payload = {"status": "0", "message": "NOTOK", "result": "Missing/Invalid API Key"}
    monkeypatch.setattr(source_fetcher.urllib.request, "urlopen", fake_urlopen(payload))
    with pytest.raises(source_fetcher.SourceUnavailable) as caught:
        source_fetcher._etherscan_sources(1, "0xbb0d4bb6")
    assert "Missing/Invalid API Key" in str(caught.value)


def test_the_proxy_implementation_is_reported(monkeypatch):
    payload = {"status": "1", "result": [{"ContractName": "Proxy", "SourceCode": "contract Proxy {}",
                                          "Implementation": "0xbb0d4bb654a21054af95456a3b29c63e8d1f4c0a"}]}
    monkeypatch.setattr(source_fetcher.urllib.request, "urlopen", fake_urlopen(payload))
    _, implementation = source_fetcher._etherscan_sources(1, "0xe025e3ca")
    assert implementation == "0xbb0d4bb654a21054af95456a3b29c63e8d1f4c0a"


def test_sourcify_miss_falls_back_to_the_explorer(tmp_path, monkeypatch):
    monkeypatch.setattr(source_fetcher, "_get", lambda url: None)          # Sourcify has no match
    monkeypatch.setattr(source_fetcher, "_etherscan_sources",
                        lambda chain_id, address: ({"EToken.sol": {"content": "contract EToken {}"}}, None))
    written = source_fetcher.fetch(1, "0xbb0d4bb6", str(tmp_path))
    assert written == 1
    assert (tmp_path / "EToken.sol").read_text() == "contract EToken {}"


def test_sourcify_match_is_still_used_first(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(source_fetcher, "_get", lambda url: {"sources": {"A.sol": {"content": "contract A {}"}}})
    monkeypatch.setattr(source_fetcher, "_etherscan_sources",
                        lambda chain_id, address: calls.append(address) or (None, None))
    written = source_fetcher.fetch(1, "0xabc", str(tmp_path))
    assert written == 1 and calls == [], "the explorer is only asked when Sourcify has nothing"


def test_an_unreachable_explorer_is_not_a_silent_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(source_fetcher, "_get", lambda url: None)
    monkeypatch.setattr(source_fetcher.urllib.request, "urlopen",
                        lambda request, timeout=0: (_ for _ in ()).throw(OSError("no route")))
    with pytest.raises(source_fetcher.SourceUnavailable):
        source_fetcher.fetch(1, "0xabc", str(tmp_path))
