"""Offline regression tests using the real ASGI loop and candidate review passes."""
import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import httpx
import pytest

from tests.conftest import USER_KEY, start_run
from tests.test_function_analysis_state import analyzer, entry, idents, A


def test_hung_probe_leaves_console_responsive(make_client, monkeypatch):
    code = "local test access only"
    c = make_client(FAULTSEEKER_ACCESS_CODE=code, OPENAI_API_KEY=USER_KEY)
    assert c.post("/auth/login", json={"code": code}).status_code == 200
    run_id = start_run(c)
    entered, release = threading.Event(), threading.Event()

    def hang(prompt):
        entered.set()
        release.wait(2)
        return "late"

    monkeypatch.setattr(c.app_module.utils, "build_agent", lambda *args: SimpleNamespace(query_text=hang))
    monkeypatch.setattr(c.app_module, "PROBE_TIMEOUT", 0.5, raising=False)
    with ThreadPoolExecutor(1) as executor:
        probe = executor.submit(c.post, "/api/model-probe", json={"mode": "gpt-4o-mini"})
        try:
            assert entered.wait(1)
            responses = [c.post("/auth/login", json={"code": code}), c.get(f"/api/runs/{run_id}"),
                         c.get("/api/health")]
            assert [r.status_code for r in responses] == [200, 200, 200]
            assert not probe.done()
            assert probe.result(timeout=1).json()["ok"] is False
        finally:
            release.set()


def test_hung_key_transport_is_bounded():
    from faultseeker.server.keycheck import check_key, UNAVAILABLE

    def hang(request):
        time.sleep(.4)
        return httpx.Response(200)

    provider = SimpleNamespace(type="openai_compatible", key_validation="models", label="test")
    start = time.monotonic()
    result = asyncio.run(check_key(provider, "https://example.invalid", "test",
                                   transport=httpx.MockTransport(hang), timeout=.05))
    assert time.monotonic() - start < .3
    assert result.status == UNAVAILABLE


def test_hung_model_attempt_is_bounded():
    from tests.test_selection_completion import Script
    from faultseeker.utils.agent import ProviderFailure
    agent = Script("ok")
    agent.resolved = SimpleNamespace(provider=SimpleNamespace(timeout_seconds=.05))
    with pytest.raises(ProviderFailure):
        agent._chat_strict("test", lambda: time.sleep(.4) or "late")


def review(tmp_path, index, previous="", size=5):
    a = analyzer(inspected={f"f{i}_{A}": entry() for i in range(size)})
    a.txn_hash, a.chain = "0x" + "ab" * 32, "avax"
    a.carry_in = previous
    a.carry_out = str(tmp_path / f"{index}.jsonl")
    return a


@pytest.mark.parametrize("size,window", [(5, 2), (361, 121)])
def test_three_runs_equal_uninterrupted(tmp_path, monkeypatch, size, window):
    monkeypatch.setenv("FAULTSEEKER_ANALYZE_ALL", "1")
    from faultseeker.function_analysis import function_analyzer as module
    clock = [0]
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock[0], time=time.time))
    full = review(tmp_path, "full", size=size)
    full._review_function_calls()
    previous, calls = "", []
    for i in range(3):
        a = review(tmp_path, i, previous, size)
        a.segment_deadline = clock[0] + window
        original = a._function_analysis_init

        def analyze():
            original()
            clock[0] += 1

        a._function_analysis_init = analyze
        a._review_function_calls()
        calls.extend(idents(a))
        previous = a.carry_out
        cov = a.coverage_report()
        assert cov["analyzed"] == min(size, window * (i + 1))
        if i < 2:
            assert cov["resume_at"] == f"f{window*(i+1)}@{A}"
            assert cov["limited"]
    assert calls == idents(full) and len(set(calls)) == size
    assert a.function_results() == full.function_results()
    assert cov == full.coverage_report()
    print(f"{size} candidates, {len(set(calls))} unique, identical coverage and function_results")


def test_preparation_failure_is_recorded_and_review_continues(tmp_path):
    a = review(tmp_path, 0, size=2)

    def prepare(address, name):
        if name == "f0":
            raise ValueError("bad candidate")
        return {}

    a._retrieve_related_info = prepare
    a._review_function_calls()
    assert idents(a) == [("f1", A)]
    assert "bad candidate" in a.function_results()[0]["failure"]
    b = review(tmp_path, 1, a.carry_out, size=2)
    b._review_function_calls()
    assert not idents(b) and b.function_results() == a.function_results()


def test_failure_after_item_300_reaches_summary(tmp_path, monkeypatch):
    from faultseeker.server.runs import Run, RunManager
    from faultseeker.server import settings
    monkeypatch.setattr(settings, "RUNS_DIR", tmp_path)
    monkeypatch.setenv("FAULTSEEKER_ANALYZE_ALL", "1")
    a = review(tmp_path, 0, size=361)
    original = a._function_analysis_init

    def analyze():
        if a.function_call_info_summary["function"] == "f99":  # last in lexicographic order
            raise RuntimeError("invalid data")
        original()

    a._function_analysis_init = analyze
    a._review_function_calls()
    manager = RunManager()
    run = Run(a.txn_hash, a.chain, "test", "server", "server")
    run.proc, run.result_ready = SimpleNamespace(returncode=0), True
    raw = {"coverage": a.coverage_report(), "function_results": a.function_results()}
    monkeypatch.setattr(manager, "result", lambda *args, **kw: raw)
    monkeypatch.setattr(manager, "_write_result", lambda *args: None)
    manager._decide(run, False)
    assert run.state == "completed"
    assert len(raw["function_results"]) == 361
    assert run.summary["failed_count"] == 1
    assert "invalid data" in run.summary["failures"][0]["reason"]


def test_connection_streak_within_candidate_is_not_fatal(client, monkeypatch):
    from faultseeker.server.runs import Run
    manager = client.app_module.manager
    monkeypatch.setattr(manager, "_log", lambda *args: None)
    run = Run("0xabc", "eth", "test", "server", "server")
    monkeypatch.setattr(manager, "_spawn_kill", lambda r: pytest.fail("killed candidate"))
    manager._handle_line(run, "         [1/2] Analyzing foo...")
    for _ in range(5):
        manager._handle_line(run, "openai.APIConnectionError: Connection error.")
    assert not run.fatal


def test_three_worker_processes_match_full_report(make_client, monkeypatch):
    from tests.conftest import wait_final
    c = make_client(FAULTSEEKER_WORKER_MODULE="tests.segment_worker", FAULTSEEKER_ANALYZE_ALL="1")

    def run(**kw):
        rid = start_run(c, **kw)
        data = wait_final(c, rid)
        assert data["run"]["state"] == "completed", data
        report = c.get(f"/api/runs/{rid}/result").json()
        raw = c.app_module.manager.result(rid, raw=True)
        return rid, data["run"]["summary"], report, raw

    _, _, full, full_raw = run()
    monkeypatch.setenv("TEST_SEGMENT", "1")
    previous = ""
    seen = []
    for i in range(3):
        c.app_module.manager.runs.clear()  # force disk recovery
        previous, summary, report, raw = run(resume_from=previous)
        assert summary["analyzed"] == [121, 242, 361][i]
        print("Segment", i + 1, previous, summary["analyzed"], raw["coverage"]["resume_at"])
        if i < 2:
            assert summary["paused"] and summary["resume_from"] == previous
            assert summary["resume_at"] == report["coverage"]["resume_at"]
            assert summary["resume_at"] == f"item{121 * (i + 1)}@{A}"
        else:
            assert not summary.get("paused")
        logs = c.app_module.manager.get(previous).logs
        seen.extend(line for line in logs if "TEST analyzed" in line)
    assert len(seen) == len(set(seen)) == 361
    assert raw["function_results"] == full_raw["function_results"]
    assert raw["coverage"] == full_raw["coverage"]
    assert report["coverage"] == full["coverage"]
    assert report["candidate_accounting"] == full["candidate_accounting"]
    assert report["ranking"] == full["ranking"] and len(report["ranking"]) == 361
    assert report["ranking_coverage"] == full["ranking_coverage"] == {"entries": 361, "candidates": 361}
    assert [r["function"] for r in report["ranking"]] == [f"item{i:03d}" for i in range(361)]
    assert not any(r.get("unranked") for r in report["ranking"])


def test_malformed_child_path_does_not_stop_next_item(tmp_path):
    a = review(tmp_path, 0, size=2)
    a.functions_to_be_inspected[f"f0_{A}"] = entry(depth=(0, 7))
    a._review_function_calls()
    assert idents(a) == [("f1", A)]
    assert "IndexError" in a.function_results()[0]["failure"]


def test_no_finished_item_is_lost_at_mid_attempt_expiry(tmp_path, monkeypatch):
    from faultseeker.function_analysis import function_analyzer as module
    a = review(tmp_path, 0, size=3)
    clock = [0]
    a.segment_deadline = 2
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock[0], time=time.time))
    original = a._function_analysis_init

    def expire():
        clock[0] += 1
        if clock[0] == 2:
            raise module.ProviderFailure("deadline", "no time left")
        original()

    a._function_analysis_init = expire
    a._review_function_calls()
    assert a.coverage_report()["resume_at"] == f"f1@{A}"
    assert not a.unresolved_failures
    b = review(tmp_path, 1, a.carry_out, size=3)
    b._review_function_calls()
    assert idents(b) == [("f1", A), ("f2", A)]


def test_blocked_item_yields_to_wall_clock(tmp_path, monkeypatch):
    a = review(tmp_path, 0, size=2)
    monkeypatch.setenv("FAULTSEEKER_ISOLATED_RUN", "1")
    a._function_analysis_init = lambda: time.sleep(1)
    start = time.monotonic()
    a.segment_deadline = start + .1
    a._review_function_calls()
    assert time.monotonic() - start < .7
    assert a.coverage_report()["resume_at"] == f"f0@{A}"
    assert a.coverage_report()["analyzed"] == 0
    assert not a.unresolved_failures


def test_only_item_with_a_local_error_still_produces_limited_coverage(tmp_path):
    a = review(tmp_path, 0, size=1)

    def malformed():
        raise ValueError("bad local item")

    a._function_analysis_init = malformed
    a._review_function_calls()
    a._raise_if_unresolved_failures()
    assert a.coverage_report()["status"] == "limited"
    assert a.function_results()[0]["failure"] == "ValueError: bad local item"


def test_resume_retains_reductions_and_source_gaps(tmp_path):
    a = review(tmp_path, 0, size=1)
    identity = f"f0@{A}"
    a.reduction_log = {identity: [dict(step="read", section="code", tier="source",
                                       original_bytes=200, kept_bytes=100, action="shortened")]}
    a._review_function_calls()
    b = review(tmp_path, 1, a.carry_out, size=1)
    b._review_function_calls()
    assert b.function_results() == a.function_results()
    assert b.coverage_report()["reduced_count"] == 1
    assert b.coverage_report()["source_missing_count"] == 1


def test_missing_segment_cannot_silently_repeat_work(client, monkeypatch):
    from tests.conftest import payload
    from faultseeker.server import history
    monkeypatch.setattr(history, "fetch_record", lambda rid: {
        "txn_hash": payload()["txn_hash"], "chain": "bsc", "summary": {"analyzed": 2, "paused": True}})
    monkeypatch.setattr(history, "fetch_candidates", lambda rid: None)
    response = client.post("/api/runs", json=payload(resume_from="abcd" * 4))
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "checkpoint_unavailable"
    assert not client.app_module.manager.active


def test_real_silent_provider_socket(make_client, tmp_path):
    import json
    import socket
    from tests.conftest import ROOT

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(5)
        config = json.loads((ROOT / "config/models.json").read_text())
        config["providers"]["openai"].update(
            base_url=f"http://127.0.0.1:{listener.getsockname()[1]}/v1", timeout_seconds=2, max_retries=0)
        path = tmp_path / "models.json"
        path.write_text(json.dumps(config))
        login = {"code": "offline socket test"}
        c = make_client(FAULTSEEKER_MODELS_FILE=path, OPENAI_API_KEY=USER_KEY,
                        FAULTSEEKER_ACCESS_CODE=login["code"])
        assert c.post("/auth/login", json=login).status_code == 200
        rid = start_run(c)
        with ThreadPoolExecutor(1) as executor:
            start = time.monotonic()
            probe = executor.submit(c.post, "/api/model-probe", json={"mode": "gpt-4o-mini"})
            with listener.accept()[0] as upstream:
                upstream.settimeout(3)
                assert b"POST /v1/chat/completions" in upstream.recv(4096)
                for url in ("/auth/login", f"/api/runs/{rid}", "/api/health"):
                    then = time.monotonic()
                    response = c.post(url, json=login) if url == "/auth/login" else c.get(url)
                    elapsed = time.monotonic() - then
                    print(url, response.status_code, round(elapsed * 1000, 2), "ms", flush=True)
                    assert response.status_code == 200 and elapsed < .5 and not probe.done()
                result = probe.result(timeout=3).json()
                elapsed = time.monotonic() - start
                print("probe", result, round(elapsed, 3), "s")
                assert not result["ok"] and 1.85 <= elapsed < 2.6


def test_deferred_retry_survives_a_segment_boundary(tmp_path, monkeypatch):
    first = review(tmp_path, 0, size=2)
    identity = f"f0@{A}"
    first._carry_append(first._candidate_record([identity], False, "wall-clock budget ended", 0))
    middle = review(tmp_path, 1, first.carry_out, size=2)
    middle.segment_deadline = time.monotonic() + 60
    middle._function_analysis_init = lambda: setattr(middle, "segment_deadline", 0)
    middle._review_function_calls()
    assert middle.coverage_report()["resume_at"] == identity
    assert middle.coverage_report()["pending"] == [identity]
    assert middle.function_results()[0]["execution"] == "pending"
    last = review(tmp_path, 2, middle.carry_out, size=2)
    last.tx_analysis = {}
    attempts = []

    def exhaust():
        attempts.append(last._budget_raised_attempt)
        raise RuntimeError("wall-clock budget ended")

    last._function_analysis_init = exhaust
    last._review_function_calls()
    assert attempts == [True]
    frozen = review(tmp_path, 3, last.carry_out, size=2)
    frozen._review_function_calls()
    assert not frozen.analyzed and frozen.coverage_report()["failed"] == [identity]
