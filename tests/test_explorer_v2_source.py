"""Contract source that the explorer and Sourcify actually hold is written to disk, and a selector-named key is understood (OFFLINE)."""
import json

import pytest

try:
    from faultseeker.data_collection import explorer_fetcher, source_fetcher
    from faultseeker.function_analysis.function_analyzer import FunctionAnalyzer
    from faultseeker.utils.solidity_selectors import selector_of
except ImportError as exc:
    pytest.skip(f"full requirements not installed: {exc}", allow_module_level=True)

ADDR = "0x" + "ab" * 20
IMPL = "0x" + "cd" * 20


def test_sourcify_sources_are_written_even_when_the_match_field_is_absent(tmp_path, monkeypatch):
    """Sourcify v2 answers a perfect match with sources and no `match` key; the files are the evidence."""
    monkeypatch.setattr(source_fetcher, "_get", lambda url: {
        "chainId": "1", "address": ADDR,
        "sources": {"contracts/Token.sol": {"content": "contract T { function foo() public {} }"}},
    })
    assert source_fetcher.fetch(1, ADDR, str(tmp_path)) == 1
    assert (tmp_path / "contracts" / "Token.sol").read_text().startswith("contract T")


def test_a_reply_without_sources_is_still_no_match(tmp_path, monkeypatch):
    monkeypatch.setattr(source_fetcher, "_etherscan_sources", lambda chain, address: (None, None))
    monkeypatch.setattr(source_fetcher, "_get", lambda url: {"match": None, "chainId": "1", "address": ADDR})
    assert source_fetcher.fetch(1, ADDR, str(tmp_path)) == 0


def _v2_reply(source_code, name="Token", proxy="0", implementation=""):
    return {"status": "1", "message": "OK", "result": [{
        "SourceCode": source_code, "ContractName": name, "Proxy": proxy, "Implementation": implementation,
    }]}


def test_v2_writes_standard_json_sources(tmp_path, monkeypatch):
    standard = "{{" + json.dumps({"language": "Solidity", "sources": {
        "contracts/A.sol": {"content": "contract A { function f() public {} }"},
        "../../evil.sol": {"content": "x"},
    }}) + "}}"
    monkeypatch.setattr(explorer_fetcher, "_get", lambda params: _v2_reply(standard))
    assert explorer_fetcher.fetch(1, ADDR, str(tmp_path), "KEY") == 1
    assert (tmp_path / "contracts" / "A.sol").exists()
    assert not (tmp_path.parent / "evil.sol").exists(), "path traversal is refused"


def test_v2_follows_a_proxy_to_its_implementation(tmp_path, monkeypatch):
    def reply(params):
        if params["address"].lower() == IMPL:
            return _v2_reply("contract I { function bar() public {} }", "Impl")
        return _v2_reply("contract P { function baz() public {} }", "Proxy", proxy="1", implementation=IMPL)
    monkeypatch.setattr(explorer_fetcher, "_get", reply)
    assert explorer_fetcher.fetch(1, ADDR, str(tmp_path), "KEY") == 2
    assert (tmp_path / "Proxy.sol").exists()
    assert (tmp_path / "Implementation" / IMPL / "Impl.sol").exists()


def test_v2_reports_the_explorers_own_error(tmp_path, monkeypatch):
    monkeypatch.setattr(explorer_fetcher, "_get", lambda params: {
        "status": "0", "message": "NOTOK", "result": "Max rate limit reached"})
    with pytest.raises(explorer_fetcher.ExplorerError, match="rate limit"):
        explorer_fetcher.fetch(1, ADDR, str(tmp_path), "KEY")


def _analyzer_with_source(name, source):
    analyzer = object.__new__(FunctionAnalyzer)
    analyzer.contract_info = {ADDR.lower(): {name: [{"path": "A.sol", "start_line": 1, "end_line": 1, "content": source}]}}
    return analyzer


def test_a_selector_keyed_verdict_resolves_to_the_named_candidate():
    """The model keys by selector_address while the candidate is name_address: the source proves the selector, so it resolves."""
    source = "function transfer(address to, uint256 amount) public returns (bool)"
    analyzer = _analyzer_with_source("transfer", source)
    selector = selector_of("transfer(address,uint256)")
    identifiers = [f"transfer_{ADDR}"]
    assert analyzer._selector_alias(f"{selector}_{ADDR}", identifiers) == f"transfer_{ADDR}"


def test_a_selector_key_is_not_guessed_when_the_source_does_not_prove_it():
    analyzer = _analyzer_with_source("transfer", "function transfer(address to) public")
    identifiers = [f"transfer_{ADDR}"]
    assert analyzer._selector_alias(f"0xdeadbeef_{ADDR}", identifiers) is None


def test_a_reply_wrapped_in_an_object_is_unwrapped_not_fatal():
    """Stage 1 address role classification returned {"roles": [...]} and the run died; one wrapper is understood."""
    from faultseeker.forensics import contracts

    class Agent:
        def __init__(self, reply):
            self.reply = reply

        def query_json(self, prompt, expect=(dict, list)):
            return self.reply

    assert contracts.ask_list(Agent({"roles": ["victim", "attacker"]}), "p", "op") == ["victim", "attacker"]
    assert contracts.ask_list(Agent(["victim"]), "p", "op") == ["victim"]
    with pytest.raises(contracts.ForensicsModelError):
        contracts.ask_list(Agent({"a": 1, "b": 2}), "p", "op")


def test_a_bare_receive_rank_names_the_brace_decorated_function():
    """Celo run 21d3716a67e247c9: the model ranked `receive` while the analyzed identity is `receive{value: ...}@0x…`."""
    from faultseeker.server import results
    key = f"receive{{value: 8126912722279805125286141}}_{'0x' + 'd7' * 20}"
    findings = {key: ["evidence"]}
    by_name = {results._split_key(key)[0]: [key]}
    assert results._match_ranked("receive", findings, by_name) == (key, "")


def test_every_candidate_is_accounted_for_individually():
    """He does not accept "coverage limited": the counts must add up and each omitted candidate carries its own reason."""
    from faultseeker.server import results
    raw = {
        "coverage": {"status": "limited", "candidates": 3, "selected": 1, "analyzed": 1, "omitted": ["b@0x2", "c@0x3"],
                     "failed": ["c@0x3"], "selection_rejected": 0, "selection_replies_ignored": 0},
        "function_results": [
            {"identity": "a@0x1", "function": "a", "address": "0x1", "execution": "completed", "evidence": "complete"},
            {"identity": "b@0x2", "function": "b", "address": "0x2", "execution": "omitted", "evidence": "not_analyzed",
             "reason": "narrowing round 1: the model did not name it among the functions most likely to be vulnerable"},
            {"identity": "c@0x3", "function": "c", "address": "0x3", "execution": "failed", "evidence": "not_analyzed",
             "failure": "ProviderFailure: the provider returned null content"},
        ],
    }
    out = results.normalize(raw)
    acc = out["candidate_accounting"]
    assert acc["candidates"] == 3 and acc["analyzed"] == 1 and acc["omitted"] == 1 and acc["failed"] == 1
    assert len(acc["items"]) == 3
    assert all(item["reason"] for item in acc["items"])
    assert any("narrowing round 1" in item["reason"] for item in acc["items"])