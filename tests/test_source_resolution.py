from types import SimpleNamespace

import pytest

from faultseeker.function_analysis.function_analyzer import FunctionAnalyzer, ContractDownloader
from faultseeker.utils.solidity_selectors import selector_of

A, B = "0x" + "a" * 40, "0x" + "b" * 40
BODY = 'function f() public { if (ok) { emit Log("} //"); } }'
SELECTOR = selector_of("f()")


def entry(text, end=1):
    return dict(path="C.sol", start_line=1, end_line=end, content=text)


@pytest.fixture
def analyzer():
    a = object.__new__(FunctionAnalyzer)
    a.contract_info = {A: {}, B: {}}
    a.analysis_result = SimpleNamespace(chain="eth")
    a.proxy_implementations = {A: B, B: A}
    return a


@pytest.mark.parametrize("name", ["f", SELECTOR, "0x" + SELECTOR])
def test_one_line_proxy_implementation(analyzer, name):
    analyzer.contract_info[A]["f"] = [entry("function f() external; // { fake(); }")]
    analyzer.contract_info[B]["f"] = [entry(BODY), entry(BODY)]
    assert analyzer._retrieve_source_code(A, name) == [
        {"path": "C.sol", "source_code": BODY}
    ]


def test_cycle_ends_without_source(analyzer):
    assert analyzer._retrieve_source_code(A, "f") == []


@pytest.mark.parametrize("text", [
    "function f() external; /* { fake(); } */",
    "function f() external { /* stub */ }",
    "function f() external; function g() public { x(); }",
    'string constant note = "function f() { x(); }";',
    "function f() public { if (ok) { x(); }",
])
def test_direct_download_rejects_false_bodies(analyzer, monkeypatch, text):
    monkeypatch.setattr(
        ContractDownloader,
        "run",
        lambda self: {A: {"f": [entry(text)]}}
    )
    assert analyzer._source_from_downloader(A, "f") == []


def test_downloader_selector(analyzer, monkeypatch):
    monkeypatch.setattr(
        ContractDownloader,
        "run",
        lambda self: {A: {"f": [entry(BODY)]}}
    )
    assert analyzer._source_from_downloader(A, SELECTOR) == [
        {"path": "C.sol", "source_code": BODY}
    ]


def test_prefixed_alias(analyzer):
    analyzer.contract_info[A]["f"] = [entry(BODY)]
    assert analyzer._selector_alias(
        f"0x{SELECTOR}_{A}", [f"f_{A}"]
    ) == f"f_{A}"


def test_multiline_result_unchanged(analyzer):
    text = "function f() external\n    returns (uint);"
    analyzer.contract_info[A]["f"] = [entry(text, 2)]
    assert analyzer._retrieve_source_code(A, "f") == [
        {"path": "C.sol", "source_code": text}
    ]


def test_minified_overloads_from_parser(tmp_path, analyzer):
    first = 'function f(uint256 x) public { emit Log(x); }'
    second = 'function f(address y) public { emit Other(y); }'
    (tmp_path / "C.sol").write_text(
        "contract C { " + first + " " + second + " }"
    )
    analyzer.contract_info[A] = ContractDownloader.parse_contract(str(tmp_path))
    assert [
        e['content'] for e in analyzer.contract_info[A]['f']
    ] == [first, second]
    assert [
        e['source_code']
        for e in analyzer._retrieve_source_code(A, selector_of('f(uint256)'))
    ] == [first]
    assert analyzer._selector_of_name('f', A) is None


def test_alias_collision_is_not_resolved_by_iteration_order(analyzer):
    identifiers = [f"{SELECTOR}_{A}", f"0x{SELECTOR}_{A}"]
    assert analyzer._selector_aliases(identifiers) == {}