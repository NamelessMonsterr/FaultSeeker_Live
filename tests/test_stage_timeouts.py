"""Exercise the classifier and both timeout layers with an offline provider."""
from dataclasses import replace
import os
import threading
import time
from types import SimpleNamespace

import pytest

from faultseeker.providers import load_registry
from faultseeker.utils import agent
from tests.test_address_role_batching import addr, make_classifier, module


def classifier(monkeypatch, seconds, create):
    resolved = load_registry().resolve("qwen4-35b-nim")
    model = object.__new__(agent.GPTAgent)
    agent.AbstractAgent.__init__(model, "", resolved.model_id)
    model.resolved = replace(resolved, provider=replace(resolved.provider, timeout_seconds=seconds,
                                                        requests_per_minute=0))
    model._client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    c = make_classifier(model, [addr(1)], monkeypatch)
    c.model = resolved.id
    c.txn_sequencer = SimpleNamespace(run=lambda *_: {"chain": "avax"})
    c.txn_info_collector = SimpleNamespace(run=lambda *_: {"transaction_hash": "offline"})
    c.fundflow_analyzer = SimpleNamespace(run=lambda *_: {"balance_change": {}})
    c._filter_address_based_on_victim_attacker = lambda: None
    trace = dict(repeated_patterns={}, function_calls_to_expand_loc={}, address_calls_with_created_contract_in_params=[])
    monkeypatch.setattr(module, "TraceAnalyzer", lambda *_: SimpleNamespace(run=lambda: trace))
    return c


@pytest.mark.parametrize("seconds", [120, 600])
def test_slow_classify(monkeypatch, seconds):
    monkeypatch.delenv("FAULTSEEKER_CLASSIFY_TIMEOUT_SECONDS", raising=False)
    real_wait = os.getenv("TEST_REAL_150_SECONDS") == "1" and seconds == 120
    bounds = []
    original = agent.bounded_call

    def wait(call, bound):
        bounds.append(bound)
        if not real_wait and bound < 150:
            raise TimeoutError
        return original(call, bound)

    def answer(**kwargs):
        assert 150 < kwargs["timeout"] <= bounds[-1]
        if real_wait:
            time.sleep(150)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"a1":["lending"]}'))])

    monkeypatch.setattr(agent, "bounded_call", wait)
    c = classifier(monkeypatch, seconds, answer)
    start = time.monotonic()
    with agent.deadline(900):
        result = c.run("offline", "avax")
    assert result["inspected_address"][addr(1)]["role"] == ["lending"]
    assert len(bounds) == 1 and 299 < bounds[0] <= 300
    if real_wait:
        assert time.monotonic() - start >= 150
    print("provider", seconds, "bound", bounds, "elapsed", time.monotonic() - start)


def test_silent_classify(monkeypatch):
    monkeypatch.setenv("FAULTSEEKER_CLASSIFY_TIMEOUT_SECONDS", "0.2")
    release = threading.Event()
    calls = []

    def silent(**kwargs):
        calls.append(kwargs.get("timeout"))
        release.wait()

    c = classifier(monkeypatch, .5, silent)
    start = time.monotonic()
    try:
        with pytest.raises(agent.ProviderFailure, match="timed out"):
            c.run("offline", "avax")
        elapsed = time.monotonic() - start
        print("silent provider", calls, "elapsed", elapsed)
        assert len(calls) == 1 and 0 < calls[0] <= .2 and .19 <= elapsed < .45
    finally:
        release.set()


def test_stage_bounds_restore_and_respect_deadlines(monkeypatch):
    provider = SimpleNamespace(timeout_seconds=120)
    monkeypatch.setenv("FAULTSEEKER_TRACE_TIMEOUT_SECONDS", "45")
    monkeypatch.setenv("FAULTSEEKER_CLASSIFY_TIMEOUT_SECONDS", "750")
    monkeypatch.setenv("FAULTSEEKER_ANALYZE_TIMEOUT_SECONDS", "90")
    monkeypatch.setenv("FAULTSEEKER_RANK_TIMEOUT_SECONDS", "60")
    for stage, expected in (("trace", 45), ("classify", 750), ("analyze", 90), ("rank", 60)):
        with agent.provider_stage(stage):
            assert agent._attempt_seconds(provider) == expected
            with agent.deadline(15):
                assert 14 < agent._attempt_seconds(provider) <= 15
        assert agent._attempt_seconds(provider) == 120


@pytest.mark.parametrize("bad", ["nan", "inf", "0", "-5", "bad"])
def test_invalid_override_keeps_finite_classify_bound(monkeypatch, bad):
    monkeypatch.setenv("FAULTSEEKER_CLASSIFY_TIMEOUT_SECONDS", bad)
    with agent.provider_stage("classify"):
        assert agent._attempt_seconds(SimpleNamespace(timeout_seconds=120)) == 300
