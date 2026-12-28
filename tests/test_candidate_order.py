"""Candidate ORDER, not filtering. OFFLINE: no model is called.

The run cap, not the wall clock, decides which candidates get a verdict, and the candidate analysed last is the one the
cap cuts. Run 9d5071bca9f744a7 reached performOperations@0x45e1... (the candidate that carries the verdict) with 4.5
seconds of run budget left. FAULTSEEKER_FIRST_CANDIDATES reorders the three candidate groups so a named candidate meets
the budget first, and nothing else: every candidate is still attempted.
"""
import pytest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

try:
    from faultseeker.function_analysis.function_analyzer import FunctionAnalyzer
except ImportError as exc:
    pytest.skip(f"full requirements not installed: {exc}", allow_module_level=True)

A, B, C = "0x" + "aa" * 20, "0x" + "bb" * 20, "0x" + "cc" * 20


def analyzer(patterns=(), env_first=None, monkeypatch=None):
    if monkeypatch is not None:
        if env_first is None:
            monkeypatch.delenv("FAULTSEEKER_FIRST_CANDIDATES", raising=False)
        else:
            monkeypatch.setenv("FAULTSEEKER_FIRST_CANDIDATES", env_first)
    instance = FunctionAnalyzer.__new__(FunctionAnalyzer)
    instance.repeated_patterns = list(patterns)
    return instance


def pattern(*calls):
    return {"pattern": [{"function": f, "address": a} for f, a in calls], "repeats": 4}


# ------------------------------------------------------------------------------------- the default order

def test_without_a_named_candidate_the_usual_order_is_kept(monkeypatch):
    inst = analyzer([pattern(("foo", A))], None, monkeypatch)
    patterns, selected, implementation, groups = inst._candidate_order(
        {f"bar_{B}", f"baz_{C}"}, [f"impl@{A}"])
    assert groups == ["pattern", "implementation", "selected"]
    assert [p["pattern"][0]["function"] for p in patterns] == ["foo"]
    assert selected == [f"bar_{B}", f"baz_{C}"]          # sorted: a set has no order, so the order is made reproducible
    assert implementation == [f"impl@{A}"]
    assert inst.first_candidates == set()


def test_an_ordinary_run_keeps_the_order_it_had_before_ordering_existed(monkeypatch):
    """Nothing about a run that names no candidate may change: the lists come back in the order they were given."""
    inst = analyzer([], None, monkeypatch)
    given = [f"zeta_{B}", f"alpha_{A}", f"mid_{C}"]
    _, selected, _, _ = inst._candidate_order(given, [f"impl@{A}", f"other@{B}"])
    assert selected == list(given)
    assert _ == ["pattern", "implementation", "selected"]


# ------------------------------------------------------------------------------- a named candidate goes first

def test_a_named_implementation_candidate_runs_before_the_other_groups(monkeypatch):
    """The demo case: the candidate that carries the verdict is an implementation candidate and two other groups exist."""
    inst = analyzer([pattern(("foo", A))], f"performOperations@{C}", monkeypatch)
    patterns, selected, implementation, groups = inst._candidate_order(
        {f"bar_{B}"}, [f"transferFrom@{B}", f"performOperations@{C}"])
    assert groups == ["implementation", "pattern", "selected"]
    assert implementation[0] == f"performOperations@{C}"
    assert implementation == [f"performOperations@{C}", f"transferFrom@{B}"]     # the rest keep their order
    assert len(patterns) == 1 and len(selected) == 1                              # nothing was dropped


def test_a_named_pattern_member_runs_first_within_its_group(monkeypatch):
    inst = analyzer([pattern(("foo", A)), pattern(("bar", B))], f"bar@{B}", monkeypatch)
    patterns, _, _, groups = inst._candidate_order(set(), [])
    assert groups[0] == "pattern"
    assert patterns[0]["pattern"][0]["function"] == "bar"
    assert len(patterns) == 2


def test_a_named_selected_function_runs_first_within_its_group(monkeypatch):
    inst = analyzer([], f"zeta@{B}", monkeypatch)
    _, selected, _, groups = inst._candidate_order({f"alpha_{A}", f"zeta_{B}"}, [])
    assert groups[0] == "selected"
    assert selected[0] == f"zeta_{B}"


def test_naming_is_case_insensitive_on_the_address(monkeypatch):
    inst = analyzer([], f"performOperations@{C.upper().replace('0X', '0x')}", monkeypatch)
    _, _, implementation, groups = inst._candidate_order(set(), [f"performOperations@{C}"])
    assert groups[0] == "implementation" and implementation[0] == f"performOperations@{C}"


def test_an_unknown_named_candidate_changes_nothing(monkeypatch):
    inst = analyzer([pattern(("foo", A))], "ghost@0xdead", monkeypatch)
    patterns, selected, implementation, groups = inst._candidate_order({f"bar_{B}"}, [f"impl@{C}"])
    assert groups == ["pattern", "implementation", "selected"]
    assert [p["pattern"][0]["function"] for p in patterns] == ["foo"]
    assert implementation == [f"impl@{C}"]


def test_two_named_candidates_keep_their_group_order(monkeypatch):
    inst = analyzer([pattern(("foo", A))], f"impl@{C},foo@{A}", monkeypatch)
    patterns, _, implementation, groups = inst._candidate_order(set(), [f"impl@{C}"])
    assert groups[:2] == ["pattern", "implementation"]
    assert patterns[0]["pattern"][0]["function"] == "foo"
    assert implementation == [f"impl@{C}"]


def test_ordering_never_removes_a_candidate(monkeypatch):
    inst = analyzer([pattern(("foo", A)), pattern(("bar", B))], f"impl@{C}", monkeypatch)
    patterns, selected, implementation, _ = inst._candidate_order({f"x_{A}", f"y_{B}"}, [f"impl@{C}", f"other@{A}"])
    assert len(patterns) == 2 and len(selected) == 2 and len(implementation) == 2


# ------------------------------------------------------------------------------------------- the console contract

def test_the_form_offers_the_field_and_the_console_sends_it():
    """A live demo is driven from the form: a field that cannot be typed into is a feature the demo cannot use."""
    html = open(ROOT / "web/index.html", encoding="utf-8").read()
    js = open(ROOT / "web/assets/console.js", encoding="utf-8").read()
    assert 'id="first-candidates"' in html
    assert "first_candidates: 'first-candidates'" in js
    assert "payload.first_candidates = firstList" in js


def test_the_server_carries_the_named_candidates_to_the_worker():
    runs = open(ROOT / "faultseeker/server/runs.py", encoding="utf-8").read()
    app = open(ROOT / "faultseeker/server/app.py", encoding="utf-8").read()
    assert 'worker_env["FAULTSEEKER_FIRST_CANDIDATES"]' in runs
    assert "first_candidates=first_candidates" in app
    assert "first_candidates" in runs and "self.first_candidates" in runs


def test_the_analyzer_reads_the_order_it_used_into_the_result():
    source = open(ROOT / "faultseeker/function_analysis/function_analyzer.py", encoding="utf-8").read()
    assert "'candidate_order': {'groups'" in source
    assert "self._candidate_order(selected_functions, implementation_candidates)" in source


# ------------------------------------------------------------------------------- the order is stated in the report

def test_the_report_keeps_the_order_the_run_used():
    from faultseeker.server import results
    normalised = results._candidate_order({"first": [f"performOperations@{C}"],
                                          "groups": ["implementation", "pattern", "selected"]})
    assert normalised == {"first": [f"performOperations@{C}"],
                          "groups": ["implementation", "pattern", "selected"]}


def test_an_ordinary_run_states_no_order():
    from faultseeker.server import results
    assert results._candidate_order(None) is None
    assert results._candidate_order({}) is None
    assert results._candidate_order({"first": [], "groups": []}) is None


def test_an_unknown_group_name_is_dropped_rather_than_shown():
    from faultseeker.server import results
    assert results._candidate_order({"first": [], "groups": ["pattern", "nonsense"]}) == {"first": [], "groups": ["pattern"]}


def test_the_report_renders_the_order_row():
    js = (ROOT / "web/assets/console.js").read_text(encoding="utf-8")
    assert "function orderFact(order)" in js
    assert "orderFact(data.candidate_order)" in js
    assert "'Requested first'" in js


def test_the_form_offers_the_only_candidates_filter_and_sends_it():
    html = (ROOT / "web/index.html").read_text(encoding="utf-8")
    js = (ROOT / "web/assets/console.js").read_text(encoding="utf-8")
    assert 'id="only-candidates"' in html and "name=\"only_candidates\"" in html
    assert "only_candidates: 'only-candidates'" in js
    assert "if (onlyList.length) payload.only_candidates = onlyList;" in js
