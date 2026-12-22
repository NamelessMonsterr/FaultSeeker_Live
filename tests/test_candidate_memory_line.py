"""Every candidate leaves its memory in the run record, not only each stage.

Two runs on the 512 MiB free tier were OOM-killed, and the record carried a number only at stage boundaries: after
ranking 186.5 MB, then nothing until Render's oomKilled event four hours later. This line is what makes the growth
between those two points visible while the process is still alive, and it uses the [memory] shape the server already
parses so it lands in the record.
"""
from faultseeker.function_analysis.function_analyzer import FunctionAnalyzer
from faultseeker.server import progress


class _Store:
    def __init__(self, held):
        self._held = held

    def loaded_addresses(self):
        return list(range(self._held))


def _analyzer(held=4):
    a = object.__new__(FunctionAnalyzer)          # no agents, no network: only the accounting is under test
    a.contract_info = _Store(held)
    a._candidate_total = 361
    a._candidate_index = 0
    return a


def test_the_line_matches_the_shape_the_server_parses(capsys):
    a = _analyzer()
    a._memory_line("before (repeated pattern)")
    out = capsys.readouterr().out.strip()
    match = progress.MEMORY_LINE.match(out.strip())
    assert match, out
    assert match.group(1).strip() == "before (repeated pattern) candidate 0 of 361"
    assert float(match.group(2)) >= 0
    assert "sources held 4" in out and "now" in out


def test_the_wrapper_brackets_the_work_and_counts_candidates(capsys):
    a = _analyzer()
    seen = []

    def impl(identities, label, budget_raised=False):
        seen.append((list(identities), label, budget_raised))
        return "result"

    a._run_candidate_impl = impl
    assert a._run_candidate(["a@0x1"], "repeated pattern") == "result"
    assert seen == [(["a@0x1"], "repeated pattern", False)]
    assert a._candidate_index == 1
    lines = [l for l in capsys.readouterr().out.splitlines() if l.strip()]
    assert "before" in lines[0] and "candidate 1 of 361" in lines[0]
    assert "after" in lines[-1] and "candidate 1 of 361" in lines[-1]


def test_the_work_still_runs_when_it_fails(capsys):
    a = _analyzer()

    def impl(*_a, **_k):
        raise RuntimeError("candidate blew up")

    a._run_candidate_impl = impl
    try:
        a._run_candidate(["a@0x1"], "repeated pattern")
    except RuntimeError:
        pass
    out = capsys.readouterr().out
    assert "after (repeated pattern) candidate 1 of 361" in out, "the closing line survives a failing candidate"


def test_a_plain_dict_contract_info_does_not_break_the_line(capsys):
    a = _analyzer()
    a.contract_info = {"0x1": {"f": []}}
    a._memory_line("before (x)")
    out = capsys.readouterr().out
    assert progress.MEMORY_LINE.match(out.strip())
    assert "sources held" not in out
