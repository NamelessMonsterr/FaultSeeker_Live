"""The provider reports token usage on every response; the run log must carry it.

Without this line a finished run cannot answer "how many tokens did that cost", which is
the number that decides whether a free tier can carry the next chain.
"""
import io
from contextlib import redirect_stdout
from types import SimpleNamespace

from faultseeker.utils.agent import _report_usage


def _completion(prompt=None, completion=None, total=None):
    usage = SimpleNamespace(prompt_tokens=prompt, completion_tokens=completion, total_tokens=total)
    return SimpleNamespace(usage=usage)


def test_usage_line_reports_both_counts():
    out = io.StringIO()
    with redirect_stdout(out):
        _report_usage(_completion(41229, 32, 41261))
    line = out.getvalue().strip()
    assert line == "[tokens] prompt 41229, completion 32, total 41261", line


def test_usage_line_survives_a_partial_report():
    out = io.StringIO()
    with redirect_stdout(out):
        _report_usage(_completion(1000, None, None))
    assert "[tokens] prompt 1000, completion 0, total 1000" in out.getvalue()


def test_no_usage_means_no_line():
    out = io.StringIO()
    with redirect_stdout(out):
        _report_usage(SimpleNamespace(usage=None))
    assert out.getvalue() == ""


def test_usage_line_carries_the_step_label():
    out = io.StringIO()
    with redirect_stdout(out):
        _report_usage(_completion(500, 25, 525), "ranking(high)")
    assert out.getvalue().strip() == "[tokens] ranking(high) prompt 500, completion 25, total 525"


def test_the_label_is_scoped_to_the_block():
    from types import SimpleNamespace
    from faultseeker.utils.agent import GPTAgent
    agent = object.__new__(GPTAgent)
    agent.resolved = SimpleNamespace(extra_params={"reasoning_effort": "low"}, temperature_mode="omit", temperature_value=None)
    agent._param_overrides = {}
    agent._usage_label = ""
    with agent.params_override(_label="candidate(abc)", reasoning_effort="high"):
        assert agent._usage_label == "candidate(abc)"
        assert agent._request_params(0)["reasoning_effort"] == "high"
    assert agent._usage_label == ""
    assert agent._request_params(0)["reasoning_effort"] == "low"


def test_a_candidate_labels_every_agent_it_uses():
    from contextlib import ExitStack
    from types import SimpleNamespace
    from faultseeker.utils.agent import GPTAgent
    from faultseeker.function_analysis.function_analyzer import FunctionAnalyzer

    def make_agent():
        a = object.__new__(GPTAgent)
        a.resolved = SimpleNamespace(extra_params={"reasoning_effort": "low"}, temperature_mode="omit", temperature_value=None)
        a._param_overrides = {}
        a._usage_label = ""
        return a

    class _Stub(FunctionAnalyzer):
        def __init__(self):
            self.__dict__.update({name: make_agent() for name in
                                  ("reasoning_agent", "generation_agent", "processing_agent",
                                   "organization_agent", "children_call_filtering_agent", "agent")})

    stub = _Stub()
    with stub._candidate_scope("candidate(abc)"):
        labels = {name: getattr(stub, name)._usage_label for name in
                  ("reasoning_agent", "generation_agent", "processing_agent",
                   "organization_agent", "children_call_filtering_agent", "agent")}
        # Every call names its candidate and the agent that made it, so the log says which step spent the tokens.
        assert all(label.startswith("candidate(abc)/") for label in labels.values())
        assert len(set(labels.values())) == 6, "each agent's calls stay distinguishable"
        assert labels["reasoning_agent"] == "candidate(abc)/reasoning"
    assert all(a._usage_label == "" for a in stub._candidate_agents())
