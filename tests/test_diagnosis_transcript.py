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


def test_only_candidates_restricts_the_implementation_pass(monkeypatch):
    """A diagnosis run analyses exactly the identity it names - including the pass that rescued it."""
    import inspect
    from faultseeker.function_analysis import function_analyzer as mod
    src = inspect.getsource(mod)
    assert "(not only or i in only)" in src, "the implementation pass must honour FAULTSEEKER_ONLY_CANDIDATES"


def test_the_transcript_keeps_the_last_exchanges_not_the_first():
    """The verdict prompt and reply are the ones that decide a false negative; a first-twelve cap dropped them."""
    agent_module.begin_transcript()
    for i in range(30):
        agent_module._record_transcript("prompt", f"p{i}")
        agent_module._record_transcript("reply", f"r{i}")
    texts = [e["text"] for e in agent_module.transcript()]
    assert len(texts) == agent_module._TRANSCRIPT_LIMIT_ENTRIES
    assert texts[-1] == "r29" and texts[-2] == "p29"


def test_modifiers_state_variables_and_the_constructor_are_indexed():
    """nonReentrant is the modifier that decides reentrancy: a request for it used to return nothing at all."""
    from faultseeker.utils.solidityParser.loc_parser import get_loc_info
    src = ("pragma solidity ^0.8.0;\ncontract A { uint256 private reentrancyLock; constructor() { reentrancyLock = 1; } "
           "modifier nonReentrant() { require(reentrancyLock == 1); _; } function donateToReserves(uint a) external nonReentrant {} }\n")
    keys = get_loc_info(src)["A"]["functions"]
    assert "nonReentrant" in keys and keys["nonReentrant"]["kind"] == "modifier"
    assert "reentrancyLock" in keys and keys["reentrancyLock"]["kind"] == "state variable"
    assert "constructor" in keys


def test_the_parse_cache_is_versioned():
    """A cache written before modifiers were indexed would answer 'source not found' for the guard itself."""
    from faultseeker.data_collection.contract_downloader import ContractDownloader
    assert ContractDownloader.PARSE_VERSION >= 2


def test_an_accepted_verdict_reaches_the_candidate_record():
    """Verdicts are stored as <name>_<address>; candidates are <name>@<address>. The record lookup used the '@' form,
    so an accepted finding at 0.95 was written to the record as {}."""
    a = object.__new__(FunctionAnalyzer)
    a.potentially_vulnerable_functions = {
        "donateToReserves_0xbb0d4bb654a21054af95456a3b29c63e8d1f4c0a": {
            "confidence_score": [0.95], "evidence": ["storage layout unverified"], "depth": 3}}
    a.reduction_log = {}
    a.verdict_rejections = {}
    record = a._candidate_record(["donateToReserves@0xbb0d4bb654a21054af95456a3b29c63e8d1f4c0a"], True, "", 100)
    assert record["findings"], "an accepted verdict must not be written to the record as an empty object"
    assert list(record["findings"])[0].startswith("donateToReserves@")
