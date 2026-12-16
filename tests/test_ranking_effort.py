"""Ranking gets its own reasoning effort, and a ranking that names nothing analysed is retried once.

Low effort on a reasoning model answered a real ranking call with a selector that matched no
analysed function; the report then showed candidates unranked. Ranking is one small call, so it can
afford a higher effort than the per-candidate analysis, and an unusable reply is retried once before
falling back to unranked rather than inventing an order.
"""
import os
from types import SimpleNamespace

from faultseeker.function_analysis.function_analyzer import (
    FunctionAnalyzer, RANKING_REASONING_EFFORT, RANKING_RETRY_REASONING_EFFORT)
from faultseeker.utils.agent import GPTAgent


def _agent(extra_params):
    agent = object.__new__(GPTAgent)
    agent.resolved = SimpleNamespace(extra_params=dict(extra_params), temperature_mode="omit", temperature_value=None)
    agent._param_overrides = {}
    return agent


def test_ranking_effort_is_a_step_setting_not_the_run_setting():
    assert RANKING_REASONING_EFFORT == os.environ.get("FAULTSEEKER_RANKING_REASONING_EFFORT", "high")
    assert RANKING_RETRY_REASONING_EFFORT == os.environ.get("FAULTSEEKER_RANKING_RETRY_REASONING_EFFORT", "max")


def test_override_applies_inside_the_block_and_is_undone_after():
    agent = _agent({"reasoning_effort": "low"})
    assert agent._request_params(0)["reasoning_effort"] == "low"
    with agent.params_override(reasoning_effort="high"):
        assert agent._request_params(0)["reasoning_effort"] == "high"
    assert agent._request_params(0)["reasoning_effort"] == "low"


def test_override_never_sends_a_parameter_the_model_does_not_declare():
    agent = _agent({})
    with agent.params_override(reasoning_effort="high"):
        assert "reasoning_effort" not in agent._request_params(0)


def test_a_ranking_of_unknown_names_is_not_usable():
    stub = SimpleNamespace(potentially_vulnerable_functions={"956afd68_0xc1e0": {}, "956afd68_0xf480": {}})
    covers = FunctionAnalyzer._ranking_covers_candidates
    assert covers(stub, ["956afd68_0xc1e0", "956afd68_0xf480"]) is True
    assert covers(stub, ["algebraSwapCallback"]) is False
    assert covers(stub, []) is False
    stub_empty = SimpleNamespace(potentially_vulnerable_functions={})
    assert covers(stub_empty, ["anything"]) is True
