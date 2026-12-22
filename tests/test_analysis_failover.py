"""Offline candidate failover using real agent request and candidate checkpoint paths."""
import json
from types import SimpleNamespace

import pytest

from faultseeker.function_analysis.function_analyzer import FunctionAnalyzer
from faultseeker.server.runs import Run, RunManager, settings
from faultseeker.utils import agent
from tests.test_function_analysis_state import analyzer, entry, A, B
from tests.test_provider_resilience import status_error, Transport, Clock

PRIMARY = "qwen4-35b-nim"
SECOND = "gemini-3.8-flash"


@pytest.fixture
def review(monkeypatch, tmp_path):
    monkeypatch.setenv("FAULTSEEKER_ISOLATED_RUN", "1")
    monkeypatch.setenv("FAULTSEEKER_ENABLED_MODELS", f"{PRIMARY},{SECOND}")
    monkeypatch.setenv("FAULTSEEKER_ANALYSIS_FALLBACK_MODELS", f"{SECOND},{PRIMARY},{SECOND}")
    monkeypatch.setenv("NIM_API_KEY", "dummy")
    monkeypatch.setenv("GEMINI_API_KEY", "dummy2")
    monkeypatch.setattr(settings, "RUNS_DIR", tmp_path)
    clock = Clock()
    monkeypatch.setattr(agent, "monotonic", clock.monotonic)
    monkeypatch.setattr(agent, "sleep", clock.sleep)
    monkeypatch.setattr(agent, "_RATE_SLOTS", {})
    monkeypatch.setattr(agent, "_TOKENS_SPENT", 0)
    transports = {PRIMARY: Transport(status_error(504)), SECOND: Transport("ok")}
    monkeypatch.setattr(agent, "OpenAI", lambda api_key, **kw: transports[PRIMARY if api_key == "dummy" else SECOND])
    run = Run("hash", "avax", PRIMARY, "server", "server")
    path = tmp_path / run.id / "candidates.jsonl"
    a = FunctionAnalyzer(PRIMARY, carry_out=str(path))
    a.__dict__.update(vars(analyzer({f"foo_{A}": entry(), f"bar_{B}": entry()})))
    calls = []

    def analyze():
        calls.append((a.function_call_info_summary["function"], a.agent.resolved.id))
        agent._report_usage(SimpleNamespace(usage=SimpleNamespace(prompt_tokens=17, completion_tokens=3)))
        a.agent.query_text("review")

    a._function_analysis_init = analyze
    return SimpleNamespace(a=a, calls=calls, transports=transports, run=run, clock=clock,
                           rows=lambda: [json.loads(line) for line in path.read_text().splitlines()])


def test_504_retries_same_candidate(review):
    review.a._review_function_calls()
    assert review.calls[:2] == [("foo", PRIMARY), ("foo", SECOND)]
    assert review.transports[PRIMARY].calls == 1
    row = review.rows()[0]
    assert row["ok"] and row["tokens"] == 40 and row["failed_tokens"] == 20
    assert row["failed_attempts"][0]["model"] == PRIMARY


def test_exhaustion_stops_run_with_cost(review):
    review.transports[SECOND].script = [status_error(504)]
    with pytest.raises(RuntimeError) as caught:
        review.a._review_function_calls()
    assert review.calls == [("foo", PRIMARY), ("foo", SECOND)]
    run = review.run
    run.worker_error = {"type": type(caught.value).__name__, "message": str(caught.value)}
    manager = RunManager()
    manager._collect_candidates(run)
    manager._decide(run, False)
    assert run.state == "failed" and run.error["code"] == "all_providers_degraded"
    assert len(run.candidates) == 1 and run.candidates[0]["failed_tokens"] == 40
    assert run.summary["failed_candidate_costs"][0]["tokens"] == 40


def test_degraded_lane_stays_out(review):
    review.a._review_function_calls()
    assert review.calls == [("foo", PRIMARY), ("foo", SECOND), ("bar", SECOND)]
    assert len(review.a.examined_function_memo) == 2


def test_candidate_budget_restarts_on_next_lane(review):
    original = review.a._function_analysis_init

    def attempt():
        if review.a.agent.resolved.id == PRIMARY:
            review.a.potentially_vulnerable_functions["discard"] = {}
            review.clock.now += agent.remaining_seconds() + 1
            return
        assert "discard" not in review.a.potentially_vulnerable_functions
        original()

    review.a._function_analysis_init = attempt
    review.a._review_function_calls()
    assert review.calls == [("foo", SECOND), ("bar", SECOND)]
    assert "wall-clock" in review.rows()[0]["failed_attempts"][0]["reason"]


def test_slow_reply_is_degraded(review, monkeypatch):
    monkeypatch.setenv("FAULTSEEKER_ANALYSIS_SLOW_SECONDS", "0.5")
    review.transports[PRIMARY].script = ["ok"]
    review.transports[PRIMARY].clock = review.clock
    review.a._review_function_calls()
    assert review.transports[PRIMARY].kwargs[0]["timeout"] == 0.5
    assert review.calls == [("foo", PRIMARY), ("foo", SECOND), ("bar", SECOND)]


def test_outer_deadline_pauses_without_failover(review):
    review.transports[PRIMARY].clock = review.clock
    with agent.deadline(2):
        review.a._review_function_calls()
    assert review.transports[PRIMARY].kwargs[0]["timeout"] == 2
    assert review.calls == [("foo", PRIMARY)]
    assert review.a.resume_at == f"foo@{A}"
    assert not review.a.examined_function_memo


def test_timeout_skips_primary(review):
    review.transports[PRIMARY].script = [TimeoutError()]
    review.a._review_function_calls()
    assert review.calls == [("foo", PRIMARY), ("foo", SECOND), ("bar", SECOND)]
    assert review.transports[PRIMARY].calls == 1


def test_registry_default_stays_on_same_service():
    from faultseeker.providers import load_registry
    reg = load_registry()
    env = {"NIM_API_KEY": "dummy", "GEMINI_API_KEY": "dummy2"}
    assert reg.analysis_lanes(PRIMARY, env) == [PRIMARY, "nemotron-3-ultra-nim"]
    env["FAULTSEEKER_ENABLED_MODELS"] = PRIMARY
    assert reg.analysis_lanes(PRIMARY, env) == [PRIMARY]


def test_explicit_cross_service_key_isolation(make_client):
    from tests.conftest import start_run, wait_final
    from tests.test_secret_isolation import ENV, SERVER, USER, sha, worker_env
    client = make_client(**ENV, **SERVER, FAULTSEEKER_ANALYSIS_FALLBACK_MODELS="mercury")
    rid = start_run(client, mode="gpt-4o", model_key=USER)
    wait_final(client, rid)
    env = worker_env(client, rid)
    assert env["OPENAI_API_KEY"] == sha(USER)
    assert env["MERCURY_API_KEY"] == sha(SERVER["MERCURY_API_KEY"])
    assert env["CODEX_PROXY_API_KEY"] is None


def test_blocked_attempt_is_interrupted(review, monkeypatch):
    import time
    monkeypatch.setattr(review.a, "_candidate_budget_seconds", lambda raised: .15)

    def attempt():
        if review.a.agent.resolved.id == PRIMARY:
            time.sleep(3)
        else:
            review.calls.append((review.a.function_call_info_summary["function"], review.a.agent.resolved.id))

    review.a._function_analysis_init = attempt
    start = time.monotonic()
    review.a._review_function_calls()
    assert time.monotonic() - start < 2
    assert review.calls == [("foo", SECOND), ("bar", SECOND)]


def test_real_blocked_request_fails_over_at_bound(review, monkeypatch):
    import threading
    import time
    release = threading.Event()
    monkeypatch.setenv("FAULTSEEKER_ANALYSIS_SLOW_SECONDS", ".2")

    def silent(**kwargs):
        release.wait(4)
        return SimpleNamespace(choices=[])

    review.transports[PRIMARY].chat.completions.create = silent
    start = time.monotonic()
    try:
        review.a._review_function_calls()
        assert .15 < time.monotonic() - start < 2
        assert review.calls == [("foo", PRIMARY), ("foo", SECOND), ("bar", SECOND)]
    finally:
        release.set()


def test_total_only_usage_counts_toward_failure(review):
    original = review.a._function_analysis_init

    def attempt():
        if review.a.agent.resolved.id == PRIMARY:
            agent._report_usage(SimpleNamespace(usage=SimpleNamespace(total_tokens=100)))
        original()

    review.a._function_analysis_init = attempt
    review.a._review_function_calls()
    assert review.rows()[0]["failed_tokens"] == 120
    assert review.rows()[0]["tokens"] == 140
