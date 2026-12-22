"""Contract sources are held one address at a time, and the parse cache is read under the name it is written.

Both halves of this come from the same failure. Optimism run ffb4801bd0f941f4 had finished collect, trace,
classify and rank at a peak RSS of 196.5 MB, then the source stage parsed all 40 addresses of the chain into
one dict of strings and the free tier's 512 MiB box was OOM-killed as the review began. The disk cache that
was meant to spare the network had never worked either: run() read `<address>_<chain>_<version>.json` and wrote
`<address>_<chain>.json`, so every run re-downloaded every address.
"""
import json
import os

from faultseeker.data_collection.contract_downloader import ContractDownloader, ContractInfoStore

CHAIN = "optimism"


def _address(n):
    return "0x" + f"{n:040x}"


def _seed_cache(cache_dir, address, payload, chain=CHAIN):
    os.makedirs(cache_dir, exist_ok=True)
    path = os.path.join(cache_dir, f"{address}_{chain}_{ContractDownloader.PARSE_VERSION}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f)
    return path


def _payload(n):
    return {"deposit": [{"path": f"./C{n}.sol", "start_line": 1, "end_line": 9, "content": f"function deposit{n}() {{}}"}]}


def test_the_parse_cache_is_written_under_the_name_run_reads(tmp_path, monkeypatch):
    """A cache written under another name is a cache that never hits: the second run must not touch the network."""
    address = _address(1)
    output_dir, cache_dir = str(tmp_path / "out"), str(tmp_path / "cache")
    downloaded = []

    def fake_get_source_code(chain, address_, output_dir_):
        downloaded.append(address_)
        os.makedirs(output_dir_, exist_ok=True)
        with open(os.path.join(output_dir_, "C1.sol"), "w", encoding="utf-8") as f:
            f.write("contract C1 { function deposit() public {} }\n")

    monkeypatch.setattr(ContractDownloader, "get_source_code", staticmethod(fake_get_source_code))
    monkeypatch.setattr(ContractDownloader, "parse_contract", staticmethod(lambda _dir: _payload(1)))

    first = ContractDownloader(CHAIN, [address], output_dir=output_dir, cache_dir=cache_dir).run()
    assert first[address] == _payload(1)
    assert downloaded == [address]
    assert os.path.exists(os.path.join(cache_dir, f"{address}_{CHAIN}_{ContractDownloader.PARSE_VERSION}.json"))

    def refuse(*_a, **_k):
        raise AssertionError("run() re-downloaded an address it had already parsed and cached")

    monkeypatch.setattr(ContractDownloader, "get_source_code", staticmethod(refuse))
    second = ContractDownloader(CHAIN, [address], output_dir=output_dir, cache_dir=cache_dir).run()
    assert second[address] == _payload(1)


def test_the_store_keeps_only_a_few_addresses_in_memory(tmp_path, monkeypatch):
    """The whole chain is not resident: an evicted address is read back from the cache, with the same answer."""
    cache_dir = str(tmp_path / "cache")
    addresses = [_address(n) for n in range(6)]
    for n, address in enumerate(addresses):
        _seed_cache(cache_dir, address, _payload(n))

    def refuse(*_a, **_k):
        raise AssertionError("a seeded address was downloaded instead of read from its cache")

    monkeypatch.setattr(ContractDownloader, "get_source_code", staticmethod(refuse))
    store = ContractInfoStore(CHAIN, addresses, keep=2, cache_dir=cache_dir)

    for n, address in enumerate(addresses):
        assert store[address] == _payload(n)
        assert len(store.loaded_addresses()) <= 2
    assert len(store.loaded_addresses()) <= 2

    # Everything is still reachable after eviction: the answer does not depend on what happens to be resident.
    assert store[addresses[0]] == _payload(0)
    assert len(store.loaded_addresses()) <= 2


def test_an_address_the_run_never_queued_is_not_looked_up(tmp_path, monkeypatch):
    """The old dict answered nothing for an address outside the list; the caller's own single lookup owns that case."""
    def refuse(*_a, **_k):
        raise AssertionError("the store looked up an address the run never queued")

    monkeypatch.setattr(ContractDownloader, "get_source_code", staticmethod(refuse))
    store = ContractInfoStore(CHAIN, [_address(1)], cache_dir=str(tmp_path / "cache"))
    assert store["0x" + "ff" * 20] == {}
    assert "0x" + "ff" * 20 not in store
    assert _address(1) in store


def test_an_address_without_source_is_not_looked_up_twice(tmp_path, monkeypatch):
    address = _address(2)
    attempts = []

    def nothing_found(chain, address_, output_dir_):
        attempts.append(address_)
        os.makedirs(output_dir_, exist_ok=True)

    monkeypatch.setattr(ContractDownloader, "get_source_code", staticmethod(nothing_found))
    monkeypatch.setattr(ContractDownloader, "parse_contract", staticmethod(lambda _dir: {}))
    store = ContractInfoStore(CHAIN, [address], cache_dir=str(tmp_path / "cache"))

    assert store[address] == {}
    assert store[address] == {}
    assert attempts == [address]


def test_the_analyzer_builds_the_store_instead_of_parsing_the_whole_chain():
    """The stage that OOM-killed the run no longer materialises every address before the review starts.

    Asserted on the analyzer's own wiring: the eager `ContractDownloader(chain, address_list).run()` is what held
    every address's parsed source at once, so its absence is the regression guard.
    """
    from faultseeker.function_analysis import function_analyzer

    source = open(function_analyzer.__file__, encoding="utf-8").read()
    assert "ContractInfoStore(self.analysis_result.chain, self.address_list" in source
    assert "ContractDownloader(self.analysis_result.chain, self.address_list).run()" not in source
