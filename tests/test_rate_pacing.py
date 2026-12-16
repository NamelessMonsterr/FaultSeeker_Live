"""Pacing to a provider's requests-per-minute cap, and a 429 ladder that outlasts the cap.

Scroll run a9fbc664dc6c4d82 lost 64 of 69 candidates to RateLimitError HTTP 429: a candidate costs
about forty calls, the free tier allows forty requests a minute, and the old ladder gave up after
2s, 6s and 15s. These tests pin the two halves of the fix.
"""
import time

import pytest

from faultseeker.utils import agent as agent_module
from faultseeker.utils.agent import _retry_after_seconds, _wait_for_slot, RATE_LIMIT_RETRY_DELAYS


def test_rate_limit_ladder_is_longer_than_the_transient_one():
    assert len(RATE_LIMIT_RETRY_DELAYS) >= 4
    assert sum(RATE_LIMIT_RETRY_DELAYS) >= 120, "must be able to outlast a per-minute cap"


def test_no_pacing_when_no_cap_is_configured():
    started = time.monotonic()
    _wait_for_slot("provider-without-cap", 0)
    assert time.monotonic() - started < 0.5


def test_pacing_holds_the_request_under_the_cap(monkeypatch):
    agent_module._RATE_SLOTS.clear()
    # a cap of 2 per minute: the third request must wait for the window to roll
    _wait_for_slot("capped", 2)
    _wait_for_slot("capped", 2)
    assert len(agent_module._RATE_SLOTS["capped"]) == 2
    monkeypatch.setattr(agent_module, "sleep", lambda seconds: None)      # do not really wait
    monkeypatch.setattr(agent_module, "monotonic", lambda: agent_module._RATE_SLOTS["capped"][0] + 61)
    _wait_for_slot("capped", 2)
    assert len(agent_module._RATE_SLOTS["capped"]) == 1


def test_retry_after_is_read_from_the_response_headers():
    class Response:
        headers = {"retry-after": "42"}

    exc = type("RateLimitError", (Exception,), {"response": Response()})()
    assert _retry_after_seconds(exc) == 42.0


def test_missing_or_unusable_retry_after_is_ignored():
    class Response:
        headers = {}

    assert _retry_after_seconds(type("E", (Exception,), {"response": Response()})()) is None
    assert _retry_after_seconds(Exception("plain")) is None


def test_a_rate_limited_model_moves_to_the_provider_fallback():
    from types import SimpleNamespace
    from faultseeker.utils.agent import GPTAgent
    agent = object.__new__(GPTAgent)
    agent.resolved = SimpleNamespace(provider=SimpleNamespace(fallback_models=["qwen/qwen4-35b-a3b"]))
    agent.model = "nvidia/nemotron-3-ultra-550b-a55b"
    assert agent._switch_to_fallback_model("RateLimitError HTTP 429") is True
    assert agent.model == "qwen/qwen4-35b-a3b"
    assert agent._switch_to_fallback_model("again") is False      # already used; never loops


def test_no_fallback_configured_means_no_switch():
    from types import SimpleNamespace
    from faultseeker.utils.agent import GPTAgent
    agent = object.__new__(GPTAgent)
    agent.resolved = SimpleNamespace(provider=SimpleNamespace(fallback_models=[]))
    agent.model = "only-model"
    assert agent._switch_to_fallback_model("429") is False
    assert agent.model == "only-model"
