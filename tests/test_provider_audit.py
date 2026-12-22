"""Offline regressions for provider resource ownership and spend."""
import asyncio
import threading
from types import SimpleNamespace

import pytest

from faultseeker.utils import agent, provider_io
from tests.test_provider_resilience import Clock, Transport, status_error


@pytest.mark.parametrize("asynchronous", [False, True])
def test_eight_abandoned_calls_do_not_block_fast_call(asynchronous, monkeypatch):
    slots = threading.BoundedSemaphore(8)
    monkeypatch.setattr(provider_io, "_slots", slots)
    release = threading.Event()
    returned = [threading.Event() for _ in range(8)]

    def slow(done):
        release.wait(5)
        done.set()

    def request(fn, seconds):
        if asynchronous:
            return asyncio.run(provider_io.offload(fn, seconds))
        return provider_io.bounded_call(fn, seconds)

    try:
        for done in returned:
            with pytest.raises(TimeoutError):
                request(lambda done=done: slow(done), .03)
        assert request(lambda: 42, 1) == 42
    finally:
        release.set()
        assert all(done.wait(1) for done in returned)
    assert all(slots.acquire(False) for _ in range(8))
    assert not slots.acquire(False)


@pytest.mark.parametrize("limit,token_limit,expected", [(2, 500000, 2), (8, 21000, 1)])
def test_logical_budget_and_failed_spend(monkeypatch, capsys, tmp_path, limit, token_limit, expected):
    from faultseeker.server import runs, history
    monkeypatch.setenv("FAULTSEEKER_CALL_MAX_ATTEMPTS", str(limit))
    monkeypatch.setenv("FAULTSEEKER_CALL_MAX_TOKENS", str(token_limit))
    monkeypatch.setenv("FAULTSEEKER_ISOLATED_RUN", "1")
    monkeypatch.setattr(runs.settings, "RUNS_DIR", tmp_path)
    monkeypatch.setattr(agent, "sleep", lambda _: None)
    calls = []

    def request(**kw):
        calls.append(kw)
        return SimpleNamespace(usage=SimpleNamespace(prompt_tokens=10000, completion_tokens=1000, total_tokens=11000),
                               choices=[SimpleNamespace(message=SimpleNamespace(content="invalid" if len(calls) > 1 else ""))])

    monkeypatch.setenv("OPENAI_API_KEY", "offline")
    monkeypatch.setattr(agent, "OpenAI", lambda **kw: SimpleNamespace(chat=SimpleNamespace(
        completions=SimpleNamespace(create=request))))
    client = agent.GPTAgent("sys", "gpt-4o-mini")
    with pytest.raises(agent.ProviderFailure) as exc:
        client.query_json("request")
    assert exc.value.kind == "call_budget"
    assert len(calls) == expected
    manager = runs.RunManager()
    run = runs.Run("hash", "avax", "model", "server", "server")
    manager._write_meta(run)
    for line in capsys.readouterr().out.splitlines():
        manager._handle_line(run, line)
    manager._persist(run)
    spend, = history.document(runs.RunManager().get(run.id))["call_spend"]
    assert spend["attempts"] == spend["failed_attempts"] == expected
    assert spend["failed_tokens"] == 11000 * expected
    assert spend["reason"] == "call_budget"


def test_fresh_manager_restores_complete_run_record(tmp_path, monkeypatch):
    from faultseeker.server import runs
    monkeypatch.setattr(runs.settings, "RUNS_DIR", tmp_path)
    original = runs.Run("hash", "avax", "model", "server", "server")
    original.state = "completed"
    fields = dict(memory={"peak_mb": 242}, tokens_total=214610, log_offset=145,
                  candidates=[{"identities": ["foo@0x1"], "ok": False, "failed_tokens": 14233}],
                  connection_errors=3, model_errors=4,
                  stage_attempts={"classify": [{"model": "primary", "prompt_tokens": None,
                                                "completion_tokens": None, "reason": "timeout"}],
                                  "analyze": [{"model": "backup", "outcome": "ok"}]})
    for key, value in fields.items():
        setattr(original, key, value)
    runs.RunManager()._persist(original)
    restored = runs.RunManager().get(original.id)
    assert {key: getattr(restored, key) for key in fields} == fields
    assert restored.meta() == original.meta()


def test_candidate_pacing_precedes_transport_bound(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(agent, "monotonic", clock.monotonic)
    monkeypatch.setattr(agent, "_wait_for_slot", lambda *_: clock.sleep(40))
    monkeypatch.setenv("FAULTSEEKER_ANALYSIS_SLOW_SECONDS", "10")
    monkeypatch.setenv("OPENAI_API_KEY", "offline")
    transport = Transport("ok")
    monkeypatch.setattr(agent, "OpenAI", lambda **kw: transport)
    model = agent.GPTAgent("sys", "gpt-4o-mini")
    with agent.deadline(46), agent.candidate_requests():
        assert model.query_text("request") == "ok"
    assert transport.kwargs[0]["timeout"] == 6
    assert clock.sleeps == [40]
