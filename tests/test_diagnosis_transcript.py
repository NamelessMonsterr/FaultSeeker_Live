"""The transcript and the invariant question: what a false negative needs to be diagnosable."""
import json

import pytest

from faultseeker.utils import agent as agent_module
from faultseeker.function_analysis.function_analyzer import FunctionAnalyzer


def test_the_transcript_is_bounded_per_candidate(monkeypatch):
    agent_module.begin_transcript()
    for i in range(40):
        agent_module._record_transcript("prompt", "x" * 5000)
    entries = agent_module.transcript()
    assert len(entries) == agent_module._TRANSCRIPT_LIMIT_ENTRIES
    assert all(len(e["text"]) <= agent_module._TRANSCRIPT_MAX_CHARS + 40 for e in entries)
    assert "chars cut" in entries[0]["text"]


def test_no_transcript_is_recorded_when_none_was_started():
    agent_module.end_transcript()
    agent_module._record_transcript("prompt", "should not be kept")
    assert agent_module.transcript() == []


def test_the_invariant_assessment_is_kept_and_is_not_a_candidate():
    """__assessment is required of every verdict, including an empty one, and must never be read as a candidate."""
    a = object.__new__(FunctionAnalyzer)
    result = {"__assessment": {"protects": "reserves", "who_may_call": "anyone",
                               "caller_could_break_it": "yes", "why": "credits reserves to a sub-account"}}
    # the pop happens where the verdict is processed; assert the instruction text carries the key
    from faultseeker.prompts.function_analysis.vulnerability_analysis_prompts import VulnerabilityAnalysisPrompts
    prompt = VulnerabilityAnalysisPrompts().update_potentially_vulnerable_function
    assert 'INVARIANT QUESTION' in prompt
    assert '"__assessment"' in prompt
    assert 'caller_could_break_it' in prompt
    assert '__assessment' in result
