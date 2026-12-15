"""The children-call memo is built without copying the trace, and says how far it has got.

The old build deep-copied the whole trace once per call occurrence. On a large transaction that
is quadratic in trace size: run 326e9f9ba82c4350 sat in it for over two hours with 288 candidates
and printed nothing, so a working build and a hung one looked the same. These tests pin the two
things that changed: the memo is identical to what the copying version produced, and the build
prints progress. OFFLINE: no model, no RPC.
"""
from copy import deepcopy
from types import SimpleNamespace

import pytest

try:
    from faultseeker.function_analysis import function_analyzer as fa
    from faultseeker.function_analysis.function_analyzer import FunctionAnalyzer
except ImportError as exc:
    pytest.skip(f"full requirements not installed: {exc}", allow_module_level=True)

A, B = "0x" + "aa" * 20, "0x" + "bb" * 20


def node(function, address, children=None, call_type="call", type_="call", params=""):
    return {"function": function, "address": address, "call_type": call_type, "type": type_,
            "params": params, "children": children or []}


def analyzer(trace, inspected):
    a = object.__new__(FunctionAnalyzer)
    a.trace = trace
    a.functions_to_be_inspected = inspected
    a.children_call_memo, a.children_call_memo_single = {}, {}
    return a


def entry(*depths):
    return {"count": len(depths), "calls": [{"gas": 1, "params": "", "depth": list(d)} for d in depths]}


# ---- the version this replaced, kept here as the reference the new build must match -------------

def old_prepare(a, function_calls):
    for function in function_calls:
        if function not in a.functions_to_be_inspected:
            by_canonical = {a._canonical_key(k): k for k in a.functions_to_be_inspected}
            if a._canonical_key(function) not in by_canonical:
                continue
            function = by_canonical[a._canonical_key(function)]
        a.children_call_memo_single = {}
        for function_call in a.functions_to_be_inspected[function]['calls']:
            current_output = deepcopy(a.trace)
            for d in function_call['depth']:
                current_output = current_output[d]['children']
                a._update_children_call_memo(current_output, a._split_function_key(function)[0])
        a.children_call_memo[a._canonical_key(function)] = a.children_call_memo_single
        a.children_call_memo_single = {}
    return a.children_call_memo


def busy_trace():
    """Nested calls, a delegatecall, a return node and a repeated call, under three top-level calls."""
    inner = node("inner", A, [node("leaf", B), node("skipped", B, type_="return")])
    delegate = node("outer", A, [node("behind_delegate", B)], call_type="delegatecall")
    first = {"children": [
        node("outer", A, [inner, node("twin", B, params="x")], params="x"),
        node("outer", A, [node("twin", B, params="y")], params="y"),
        delegate,
    ]}
    second = {"children": [node("other", B, [node("other_child", A)])]}
    third = {"children": []}
    return [first, second, third]


def busy_inspected():
    return {
        f"outer_{A}": entry((0, 0), (0, 1), (0, 2), (1, 0)),        # several occurrences, multi-step paths
        f"other_{B}": entry((1, 0)),
        f"nothing_{B}": entry(),                                    # present, no calls at all
    }


def test_new_memo_matches_the_copying_version_on_a_busy_trace():
    old = old_prepare(analyzer(busy_trace(), busy_inspected()), [f"outer_{A}", f"other_{B}", f"nothing_{B}"])
    new = analyzer(busy_trace(), busy_inspected())
    new._prepare_children_call_memo([f"outer_{A}", f"other_{B}", f"nothing_{B}"])
    assert new.children_call_memo == old
    assert new.children_call_memo[f"outer_{A}"], "the fixture must actually produce children, or this proves nothing"


def test_new_memo_matches_the_copying_version_for_a_key_that_needs_canonicalising():
    stored = f"Foo_{A}"
    looked_up = f"Foo_{A.upper().replace('0X', '0x')}"
    old = old_prepare(analyzer(busy_trace(), {stored: entry((0, 0))}), [looked_up])
    new = analyzer(busy_trace(), {stored: entry((0, 0))})
    new._prepare_children_call_memo([looked_up])
    assert new.children_call_memo == old and new.children_call_memo


def test_memo_is_a_copy_of_the_trace_and_not_a_window_into_it():
    trace = busy_trace()
    before = deepcopy(trace)
    a = analyzer(trace, {f"outer_{A}": entry((0, 0))})
    a._prepare_children_call_memo([f"outer_{A}"])
    twin = a.children_call_memo[f"outer_{A}"]["twin::" + B]
    twin["call_details"]["params"] = "edited"
    twin["params"].append("edited")
    assert trace == before, "the memo must not alias the trace"


def test_prepare_reports_every_function_with_elapsed_seconds(capsys):
    """Every function, not every twenty-fifth: a silent phase cannot be told apart from a stuck one."""
    inspected = {f"fn{i}_{A}": entry((0, 0)) for i in range(6)}
    a = analyzer([{"children": [node("child", B)]}], inspected)
    a._prepare_children_call_memo(list(inspected))
    out = capsys.readouterr().out
    for i in range(1, 7):
        assert f"building children-call memo: {i}/6 functions" in out
    assert out.count("s)") >= 6, "each line carries the elapsed seconds"


def test_prepare_prints_a_line_even_for_one_function(capsys):
    a = analyzer([{"children": [node("child", B)]}], {f"fn_{A}": entry((0, 0))})
    a._prepare_children_call_memo([f"fn_{A}"])
    assert "building children-call memo: 1/1 functions" in capsys.readouterr().out


def test_prepare_does_not_copy_the_whole_trace(monkeypatch):
    """The regression this guards: one deepcopy of the trace per call occurrence."""
    seen = []
    real = fa.deepcopy

    def counting(value, *args, **kwargs):
        seen.append(id(value))
        return real(value, *args, **kwargs)

    monkeypatch.setattr(fa, "deepcopy", counting)
    trace = busy_trace()
    a = analyzer(trace, busy_inspected())
    a._prepare_children_call_memo([f"outer_{A}", f"other_{B}"])
    assert id(trace) not in seen, "the trace itself must never be copied to build the memo"
    assert a.children_call_memo[f"outer_{A}"], "the build still has to do its work"


def test_a_shared_subtree_is_walked_once_not_once_per_occurrence(monkeypatch):
    """The regression this guards: cost per call occurrence instead of per node."""
    calls = []
    real = FunctionAnalyzer._record_child

    def counting(self, summary, node):
        calls.append(node['function'])
        return real(self, summary, node)

    monkeypatch.setattr(FunctionAnalyzer, "_record_child", counting)
    a = analyzer(busy_trace(), {f"outer_{A}": entry((0, 0), (0, 1), (0, 2), (1, 0))})
    a._prepare_children_call_memo([f"outer_{A}"])
    nodes_in_trace = 12          # busy_trace has twelve call nodes in total
    assert len(calls) <= nodes_in_trace, f"recorded {len(calls)} nodes for {nodes_in_trace} in the trace"


def test_a_delegatecall_to_the_candidate_itself_is_not_recorded_but_its_children_are():
    """The one place the function name matters: it changes what is skipped, so the pass is per name."""
    inner = node("leaf", B)
    delegate = node("outer", A, [inner], call_type="delegatecall")
    a = analyzer([{"children": [delegate]}], {f"outer_{A}": entry((0, 0))})
    a._prepare_children_call_memo([f"outer_{A}"])
    memo = a.children_call_memo[f"outer_{A}"]
    assert "outer::" + A not in memo, "the delegatecall to the candidate is skipped"
    assert "leaf::" + B in memo, "its children are still recorded"


def test_a_path_that_does_not_exist_is_not_swallowed():
    """An out-of-range depth is a malformed call record; it must fail loudly, not be skipped."""
    a = analyzer([{"children": []}], {f"outer_{A}": entry((0, 7))})
    with pytest.raises(IndexError):
        a._prepare_children_call_memo([f"outer_{A}"])
