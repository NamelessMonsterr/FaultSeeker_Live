"""A refused lookup must not be frozen into 'no source'.

Two ways one refusal used to become permanent for an address:

* an empty parse written to the versioned cache was read back by every later run without asking either service again;
* a Sourcify or Etherscan rate limit raised straight out of the lookup, so a single 429 during a burst left that
  contract with no source for the rest of the run (and, through the cache, possibly for longer).

Pinned here so a transient refusal is retried, and so an empty cached parse is looked up again.
"""
import io
import json
import os
import urllib.error

import pytest

from faultseeker.data_collection import explorer_fetcher, source_fetcher
from faultseeker.data_collection.contract_downloader import ContractDownloader

ADDRESS = "0x6b175474e89094c44da98b954eedeac495271d0f"
SOLIDITY = """// SPDX-License-Identifier: MIT
pragma solidity ^0.8.0;
contract A {
    function transfer(address dst, uint wad) external returns (bool) {
        return true;
    }
}
"""


class _Resp:
    def __init__(self, payload):
        self._payload = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _http_error(code):
    return urllib.error.HTTPError("https://example.invalid", code, "refused", {}, io.BytesIO(b""))


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(source_fetcher.time, "sleep", lambda _s: None)
    monkeypatch.setattr(explorer_fetcher.time, "sleep", lambda _s: None)


def test_an_empty_cached_parse_is_looked_up_again(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / f"{ADDRESS}_eth_{ContractDownloader.PARSE_VERSION}.json").write_text("{}", encoding="utf-8")
    calls = []

    def fake_get_source_code(chain, address, output_dir):
        calls.append(address)
        os.makedirs(output_dir, exist_ok=True)
        with open(f"{output_dir}/A.sol", "w", encoding="utf-8") as fh:
            fh.write(SOLIDITY)

    monkeypatch.setattr(ContractDownloader, "get_source_code", staticmethod(fake_get_source_code))
    out = ContractDownloader("eth", [ADDRESS], output_dir=str(tmp_path / "out"), cache_dir=str(cache)).run()

    assert calls == [ADDRESS], "an empty cached parse must not suppress the lookup"
    assert out[ADDRESS.lower()], "the re-fetched source should be parsed into functions"


def test_a_populated_cached_parse_is_used_without_a_lookup(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    cache.mkdir()
    cached = {"transfer": [{"path": "./A.sol", "start_line": 4, "end_line": 6, "content": "function transfer() {}"}]}
    (cache / f"{ADDRESS}_eth_{ContractDownloader.PARSE_VERSION}.json").write_text(json.dumps(cached), encoding="utf-8")
    calls = []
    monkeypatch.setattr(ContractDownloader, "get_source_code",
                        staticmethod(lambda *a: calls.append(a)))
    out = ContractDownloader("eth", [ADDRESS], output_dir=str(tmp_path / "out"), cache_dir=str(cache)).run()

    assert calls == [], "a good cache entry must not cost a network lookup"
    assert out[ADDRESS.lower()] == cached


def test_sourcify_retries_a_rate_limit_then_succeeds(monkeypatch):
    seen = []

    def fake_urlopen(req, timeout=None):
        seen.append(1)
        if len(seen) == 1:
            raise _http_error(429)
        return _Resp({"sources": {"A.sol": {"content": SOLIDITY}}})

    monkeypatch.setattr(source_fetcher.urllib.request, "urlopen", fake_urlopen)
    data = source_fetcher._get("https://sourcify.invalid/v2/contract/1/" + ADDRESS)

    assert len(seen) == 2, "a 429 must be retried once, not raised on the first refusal"
    assert data["sources"], "the retry's answer is the one returned"


def test_sourcify_gives_up_after_the_retry_budget(monkeypatch):
    seen = []

    def fake_urlopen(req, timeout=None):
        seen.append(1)
        raise _http_error(503)

    monkeypatch.setattr(source_fetcher.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(source_fetcher.SourceUnavailable):
        source_fetcher._get("https://sourcify.invalid/v2/contract/1/" + ADDRESS)
    assert len(seen) == source_fetcher.ATTEMPTS


def test_a_404_is_still_an_answer_not_a_retry(monkeypatch):
    seen = []

    def fake_urlopen(req, timeout=None):
        seen.append(1)
        raise _http_error(404)

    monkeypatch.setattr(source_fetcher.urllib.request, "urlopen", fake_urlopen)
    assert source_fetcher._get("https://sourcify.invalid/v2/contract/1/" + ADDRESS) is None
    assert len(seen) == 1, "no verified match is a definitive answer and must not be retried"


def test_etherscan_retries_a_server_error_then_succeeds(monkeypatch):
    seen = []

    def fake_urlopen(req, timeout=None):
        seen.append(1)
        if len(seen) == 1:
            raise _http_error(502)
        return _Resp({"status": "1", "result": [{"SourceCode": "contract A {}", "ContractName": "A"}]})

    monkeypatch.setattr(explorer_fetcher.urllib.request, "urlopen", fake_urlopen)
    payload = explorer_fetcher._get({"module": "contract", "action": "getsourcecode"})

    assert len(seen) == 2
    assert payload["result"][0]["ContractName"] == "A"


def test_the_store_refetches_when_its_cache_holds_an_empty_parse(tmp_path, monkeypatch):
    """The store's own cache read is the layer that actually starved the run.

    ContractInfoStore._load returned a cached {} without ever calling the downloader, so a contract whose first
    lookup failed stayed source-less for the life of the container: no download, no lookup recorded, no log line.
    """
    from faultseeker.data_collection.contract_downloader import ContractInfoStore

    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / f"{ADDRESS}_eth_{ContractDownloader.PARSE_VERSION}.json").write_text("{}", encoding="utf-8")
    calls = []

    class FakeDownloader:
        PARSE_VERSION = ContractDownloader.PARSE_VERSION

        def __init__(self, chain, addresses, output_dir=None, cache_dir=None):
            self.chain, self.addresses, self.cache_dir = chain, addresses, cache_dir

        def run(self):
            calls.append(self.addresses[0])
            data = {"transfer": [{"path": "./A.sol", "start_line": 1, "end_line": 2, "content": "function transfer() {}"}]}
            with open(os.path.join(self.cache_dir, f"{self.addresses[0]}_{self.chain}_{self.PARSE_VERSION}.json"),
                      "w", encoding="utf-8") as fh:
                json.dump(data, fh)
            return {self.addresses[0]: data}

    store = ContractInfoStore("eth", [ADDRESS], cache_dir=str(cache), downloader=FakeDownloader)
    assert store[ADDRESS], "an empty cached parse must not answer for the contract"
    assert calls == [ADDRESS], "the downloader has to run when the cache is empty"


def test_the_store_still_uses_a_populated_cache(tmp_path):
    from faultseeker.data_collection.contract_downloader import ContractInfoStore

    cache = tmp_path / "cache"
    cache.mkdir()
    cached = {"transfer": [{"path": "./A.sol", "start_line": 1, "end_line": 2, "content": "function transfer() {}"}]}
    (cache / f"{ADDRESS}_eth_{ContractDownloader.PARSE_VERSION}.json").write_text(json.dumps(cached), encoding="utf-8")
    calls = []

    class FakeDownloader:
        PARSE_VERSION = ContractDownloader.PARSE_VERSION

        def __init__(self, *a, **k):
            pass

        def run(self):
            calls.append(1)
            return {}

    store = ContractInfoStore("eth", [ADDRESS], cache_dir=str(cache), downloader=FakeDownloader)
    assert store[ADDRESS] == cached
    assert calls == [], "a populated cache must not cost a download"
