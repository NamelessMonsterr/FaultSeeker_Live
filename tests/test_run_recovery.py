"""Regression paths through FastAPI, the supplied workers and the real GitHub history adapter."""
import asyncio
import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import urllib.error

import pytest

from tests.conftest import CLEARED_ENV, HASH, ROOT, USER_KEY, start_run, wait_final
from tests import pipeline_fakes as fakes
from faultseeker.server import history

FOO = f"foo@{fakes.A}"
TX = "0x" + fakes.HASH_PREFIX["nullcheckonce"] + "00" * 30


@pytest.fixture(autouse=True)
def offline_env(monkeypatch):
    for key in ("HISTORY_TOKEN", "CHECKPOINT_ACK", "REQUIRE_CARRY", "CANDIDATE_TOKENS", "RUN_TOKENS"):
        monkeypatch.delenv("FAULTSEEKER_" + key, raising=False)


def one_candidate(run, folder):
    from faultseeker.function_analysis.function_analyzer import FunctionAnalyzer
    # As in test_usage_line, initialize only the analyzer state used by this path.
    a = object.__new__(FunctionAnalyzer)
    a.chain, a.txn_hash = run.chain, run.txn_hash
    a.txn_analyzer_model = run.model
    a.resume_at = a.review_stop = None
    a._terminal_gaps = set()
    a._limit_stops = {}
    a.task_tree = a.current_task = a.processing_result = a.understanding_result = ""
    a.function_call_info_summary = fakes.call("foo", fakes.A)
    a.children_call_memo, a.children_call_memo_single = {}, {}
    a.potentially_vulnerable_functions, a.evidence_gaps = {}, {}
    a.functions_to_be_inspected = {FOO.replace("@", "_"): {}}
    a.address_calls_with_created_contract_in_params, a.repeated_patterns = {}, []
    a.failed_function_memo, a.unresolved_failures = {}, {}
    a.examined_function_memo, a.attempted_function_memo = [], []
    a.selection_rejected = a.selection_replies_ignored = 0
    a.carry_out = str(folder / "candidates.jsonl")
    a._carry_load()
    a.processing_agent = fakes.GPTBoundary("processing", fakes.State("ok"))
    a._function_analysis_init = lambda: a.processing_agent.query_text("test")
    return a


def finish_one(tmp_path, monkeypatch, cap):
    import io
    from contextlib import redirect_stdout
    from types import SimpleNamespace
    from tests.test_run_durability import new_run
    from faultseeker.server import runs, settings
    monkeypatch.setattr(settings, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.delenv("FAULTSEEKER_HISTORY_TOKEN", raising=False)
    monkeypatch.setenv("FAULTSEEKER_CANDIDATE_TOKENS", str(cap))
    manager = runs.RunManager()
    run = new_run(manager)
    folder = settings.RUNS_DIR / run.id
    a = one_candidate(run, folder)
    with redirect_stdout(io.StringIO()) as stream:
        a._run_candidate([FOO], "foo")
        a._raise_if_unresolved_failures()
    for line in stream.getvalue().splitlines():
        manager._handle_line(run, line)
    a._compute_coverage(a.functions_to_be_inspected, [])
    raw = dict(coverage=a.coverage_report(), function_results=a.function_results())
    (folder / "result.raw.json").write_text(json.dumps(raw), encoding="utf-8")
    run.proc = SimpleNamespace(returncode=0)
    manager._handle_line(run, runs.MARKER + ' {"event":"result"}')
    asyncio.run(manager._finish(run, False))
    return run


def test_refusal_reaches_finalization(tmp_path, monkeypatch):
    run = finish_one(tmp_path, monkeypatch, 100)
    assert run.summary["analyzed"] == 0
    assert run.summary["failed_count"] == 0
    assert run.summary["limit_stops"] == {FOO: "candidate_token_budget"}
    assert "ProviderFailure" not in json.dumps(run.meta())
    assert run.current["title"] == "Report ready with limitations"
    assert run.summary["blocked_count"] == 1


def test_estimate_reaches_both_records(tmp_path, monkeypatch):
    run = finish_one(tmp_path, monkeypatch, 5000)
    assert run.tokens_total == run.candidates[0]["tokens"] > 0
    assert run.token_basis == run.candidates[0]["token_basis"] == "estimated_utf8_4"
    assert run.candidates[0]["unconfirmed_reserve"] == 0


def test_partial_then_total_receipt(monkeypatch):
    from types import SimpleNamespace
    from faultseeker.utils import agent
    client = fakes.GPTBoundary("processing", fakes.State("ok"))
    original = client.provider_answer
    receipts = iter([SimpleNamespace(completion_tokens=40), SimpleNamespace(total_tokens=100)])

    def answer(text):
        reply = original(text)
        reply.usage = next(receipts)
        return reply

    monkeypatch.setattr(client, "provider_answer", answer)
    with agent.token_budget("candidate") as ledger:
        client.query_text("test")
        assert agent.tokens_spent() - ledger.start == 40 and ledger.reserved == 0
        client.query_text("test")
        assert agent.tokens_spent() - ledger.start == 140 and ledger.reserved == 0
        assert ledger.basis == "provider"


def test_separate_receipt_is_scoped_to_one_dispatch():
    from types import SimpleNamespace
    from faultseeker.utils import agent
    client = fakes.GPTBoundary("processing", fakes.State("ok"))
    with agent.token_budget("candidate") as ledger, agent.candidate_requests():
        agent._report_usage(SimpleNamespace(usage=SimpleNamespace(prompt_tokens=17, completion_tokens=3)))
        client.query_text("review")
        assert agent.tokens_spent() - ledger.start == 20
        assert ledger.reserved == 0
        client.query_text("review")
        assert agent.tokens_spent() - ledger.start > 20
        assert ledger.basis == "mixed" and ledger.reserved == 0


def test_candidate_retry_preserves_receipts_and_transcript(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from faultseeker.function_analysis import function_analyzer as module
    from faultseeker.server.runs import Run
    from faultseeker.utils import agent

    # Exercise the same explicit receipt sequence as the live failover fixture.
    for prior in (0, 100):
        run = Run(TX, "bsc", "primary", "server", "server")
        a = one_candidate(run, tmp_path / run.id)
        a._lanes = ["primary", "second"]
        a.session_prompts = SimpleNamespace(function_call_reasoning_init="", function_call_task_generation_init="",
                                            function_call_info_processing_init="", function_call_organization_init="",
                                            function_call_children_call_filtering_init="")
        primary = a.processing_agent
        second = fakes.GPTBoundary("processing", fakes.State("ok"))

        def timeout(text):
            error = urllib.error.HTTPError("https://example.invalid", 504, "timeout", {}, None)
            error.status_code = 504
            raise error

        monkeypatch.setattr(primary, "provider_answer", timeout)
        monkeypatch.setattr(module, "build_agent", lambda task, model: second)
        seen = []

        def analyze():
            seen.append(a.txn_analyzer_model)
            if prior and len(seen) == 1:
                agent._report_usage(SimpleNamespace(usage=SimpleNamespace(total_tokens=prior)))
            agent._report_usage(SimpleNamespace(usage=SimpleNamespace(prompt_tokens=17, completion_tokens=3)))
            a.processing_agent.query_text("review")

        a._function_analysis_init = analyze
        a._run_candidate([FOO], "foo")
        row = json.loads(Path(a.carry_out).read_text(encoding="utf-8"))
        assert seen == ["primary", "second"] and row["ok"]
        assert row["tokens"] == 40 + prior and row["failed_tokens"] == 20 + prior
        assert row["token_basis"] == "provider"
        assert row["transcript"][-1] == {"role": "reply", "text": "ok"}
        assert "invariant_assessment" in row


def test_timed_out_sdk_cannot_bill_a_later_candidate(monkeypatch):
    import threading
    from types import SimpleNamespace
    from faultseeker.utils import agent
    client = fakes.GPTBoundary("processing", fakes.State("ok"))
    client.resolved.provider = SimpleNamespace(id="openai", timeout_seconds=.05)
    original = client.provider_answer
    release, returned = threading.Event(), threading.Event()

    def delayed(text):
        release.wait(2)
        reply = original(text)
        reply.usage = SimpleNamespace(total_tokens=140)
        returned.set()
        return reply

    monkeypatch.setattr(client, "provider_answer", delayed)
    start = agent.tokens_spent()
    with agent.token_budget("candidate") as candidate:
        try:
            with pytest.raises(agent.ProviderFailure, match="timed out"):
                client.query_text("test")
        finally:
            release.set()
        assert candidate.reserved == 0
    with agent.token_budget("candidate") as following:
        assert returned.wait(2)
        assert agent.tokens_spent() == start and following.basis == "none"


def test_periodic_timer_and_stdout_share_the_flush_interval(tmp_path, monkeypatch):
    from faultseeker.server import runs, settings
    from tests.test_run_durability import new_run
    monkeypatch.setattr(settings, "RUNS_DIR", tmp_path / "runs")
    manager = runs.RunManager()
    run = new_run(manager)
    monkeypatch.setenv("FAULTSEEKER_HISTORY_TOKEN", "offline")
    monkeypatch.setattr(settings, "HISTORY_FLUSH_SECONDS", 300)
    puts = []
    request = github(tmp_path / "remote")

    def record(url, token, method, payload=None):
        if method == "PUT":
            puts.append(url)
        return request(url, token, method, payload)

    monkeypatch.setattr(history, "_request", record)

    async def scenario():
        manager._handle_line(run, "[tokens] prompt 2, completion 1, total 3")
        await asyncio.gather(*list(manager._tasks))
        at = run.last_history_push_at
        manager._flush_history_if_due(run, at + 299)
        assert len(puts) == 1 and run.id not in manager._history_tasks
        manager._flush_history_if_due(run, at + 300)
        manager._handle_line(run, "[tokens] prompt 1, completion 1, total 2, basis estimated_utf8_4")
        await asyncio.gather(*list(manager._tasks))
        assert len(puts) == 2
        run.cancel_requested = True
        await manager._finish(run, False)
        await asyncio.gather(*list(manager._tasks))
        assert len(puts) == 3
        doc = history.fetch_record(run.id)
        assert doc["state"] == "cancelled" and doc["tokens_total"] == 5 and doc["token_basis"] == "mixed"

    asyncio.run(scenario())


def checkpoint_owner(remote, server):
    from faultseeker.server import runs, settings
    from tests.test_run_durability import new_run
    history._request = github(remote)
    manager = runs.RunManager()
    run = new_run(manager)
    if server:
        run.rpc_mode, run.chain, run.model, run.provider = "server", "bsc", "gpt-4o-mini", "openai"
    run.owner = "previous-process"
    assert history.push(history.document(run), run.id)
    os.environ["FAULTSEEKER_RUN_ID"] = run.id
    a = one_candidate(run, settings.RUNS_DIR / run.id)
    a._run_candidate([FOO], "foo")

    async def publish():
        manager._handle_line(run, "[candidates] 1 recorded")
        await asyncio.gather(*list(manager._tasks))

    asyncio.run(publish())
    # No finalization, no shutdown and no local files survive.
    os._exit(73)


def cold_archive(tmp_path, monkeypatch, server=False):
    import multiprocessing
    from faultseeker.server import runs, settings
    if "fork" not in multiprocessing.get_all_start_methods():
        pytest.skip("This owner-loss check uses the Linux deployment process model")
    remote = tmp_path / "remote"
    monkeypatch.setenv("FAULTSEEKER_HISTORY_TOKEN", "offline")
    monkeypatch.setattr(settings, "RUNS_DIR", tmp_path / "lost")
    proc = multiprocessing.get_context("fork").Process(target=checkpoint_owner, args=(remote, server))
    proc.start()
    proc.join(10)
    if proc.is_alive():
        proc.kill()
        proc.join()
    assert proc.exitcode == 73
    shutil.rmtree(settings.RUNS_DIR)
    monkeypatch.setattr(settings, "RUNS_DIR", tmp_path / "fresh")
    monkeypatch.setattr(history, "_request", github(remote))
    path, = (remote / "runs").glob("*.json")
    assert history.fetch_record(path.stem)["state"] == "running"
    doc = history.fetch_record(path.stem)
    doc["lease_until"] = time.time() - 1
    path.write_text(json.dumps(doc))
    manager = runs.RunManager()

    async def reload():
        for _ in range(500):
            rows = manager.history()
            if rows and (not server or any(r["state"] == "completed" for r in rows)):
                break
            await asyncio.sleep(.01)
        await manager.shutdown()
        assert rows, "archive empty after owner and disk loss"
        return next(r for r in rows if r["id"] == path.stem)

    return manager, asyncio.run(reload())


def test_expired_record_repaired_off_box(tmp_path, monkeypatch):
    from faultseeker.server import settings
    manager, row = cold_archive(tmp_path, monkeypatch)
    rid = row["id"]
    disk = settings.RUNS_DIR / rid / "meta.json"
    for item in (row, json.loads(disk.read_text()), history.fetch_record(rid)):
        assert item["state"] == "interrupted" and item["finished_at"]
        assert item["error"]["code"] == "interrupted"
        assert item["summary"]["stop_reason"] == "owner_lease_expired"


def test_paid_checkpoint_reconstructed_without_user_credentials(tmp_path, monkeypatch):
    from faultseeker.server import settings
    manager, row = cold_archive(tmp_path, monkeypatch)
    rid = row["id"]
    run = manager.get(rid)
    assert not run.continue_after_restart  # new_run uses a custom RPC
    assert run.candidates[0]["identities"] == [FOO]
    assert manager.prepare_resume(rid, run.txn_hash, run.chain, 1)
    a = one_candidate(run, tmp_path)
    a.carry_in = str(settings.RUNS_DIR / rid / "candidates.jsonl")
    a._carry_load()
    assert not a._candidate_pending(FOO)
    assert a._candidate_pending("bar@" + fakes.B)


def test_automatic_admission_after_disk_loss(tmp_path, monkeypatch):
    from faultseeker.server import settings
    monkeypatch.setenv("OPENAI_API_KEY", USER_KEY)
    monkeypatch.setenv("FAULTSEEKER_ENABLED_MODELS", "gpt-4o-mini")
    monkeypatch.setenv("FAKE_MODE", "empty")
    monkeypatch.setenv("FAKE_DELAY", "0")
    monkeypatch.setattr(settings, "WORKER_MODULE", "tests.fake_worker")
    manager, row = cold_archive(tmp_path, monkeypatch, server=True)
    rid = row["id"]
    child, = [r for r in manager.history() if r.get("resume_from") == rid]
    assert child["state"] == "completed", child
    assert history.fetch_record(child["id"])["state"] == "completed"
    run = manager.get(rid)
    a = one_candidate(run, tmp_path)
    a.carry_in = str(settings.RUNS_DIR / rid / "candidates.jsonl")
    a.txn_seq, a.trace = {"address_calls": {}}, [{"children": []}]
    a.functions_to_be_inspected = {
        f"{name}_{addr}": {"count": 1, "calls": [fakes.call(name, addr)]}
        for name, addr in (("foo", fakes.A), ("bar", fakes.B))
    }
    a._retrieve_related_info = lambda address, name: {}
    monkeypatch.setenv("FAULTSEEKER_REQUIRE_CARRY", "1")
    a._review_function_calls()
    assert a.attempted_function_memo == ["bar@" + fakes.B]
    assert a.coverage_report()["analyzed"] == 2
    records = [json.loads(line) for line in Path(a.carry_out).read_text().splitlines()]
    assert len(records) == 2 and records[0]["run_id"] == rid and records[1]["ok"]


def test_local_limit_is_not_a_provider_failure(make_client):
    client = make_client(FAULTSEEKER_WORKER_MODULE="tests.pipeline_fake_worker",
                         FAULTSEEKER_CANDIDATE_TOKENS=100)
    rid = start_run(client, txn_hash=TX)
    data = wait_final(client, rid)
    run = data["run"]
    assert run["state"] == "completed", data
    assert run["summary"]["stop_reason"] == "candidate_token_budget"
    assert run["summary"]["stopped_at"] == FOO
    assert run["summary"]["failed_count"] == run["summary"]["analyzed"] == 0
    assert run["summary"]["limit_stops"] == {FOO: "candidate_token_budget"}
    assert "ProviderFailure" not in json.dumps(run["candidates"])
    assert run["current"]["title"] == "Report ready with limitations"
    assert run["summary"]["report_status"] == "limited"
    report = client.get(f"/api/runs/{rid}/result").json()
    assert report["coverage"]["stop_reason"] == "candidate_token_budget"
    assert any(FOO in warning for warning in report["warnings"])


def test_unmetered_run_and_candidate(make_client):
    client = make_client(FAULTSEEKER_WORKER_MODULE="tests.pipeline_fake_worker",
                         FAULTSEEKER_CANDIDATE_TOKENS=400000)
    rid = start_run(client, txn_hash=TX)
    data = wait_final(client, rid)
    run = data["run"]
    assert run["state"] == "completed", data
    row, = run["candidates"]
    assert row["tokens"] > 0 and row["unconfirmed_reserve"] == 0
    assert run["tokens_total"] >= row["tokens"]
    assert row["token_basis"] == run["token_basis"] == "estimated_utf8_4"
    assert any("[tokens]" in line and "estimated_utf8_4" in line for line in data["logs"])


def test_fifteen_small_answers_do_not_consume_fifteen_output_ceilings(monkeypatch):
    from faultseeker.utils import agent
    monkeypatch.setenv("FAULTSEEKER_CANDIDATE_TOKENS", "5000")
    client = fakes.GPTBoundary("processing", fakes.State("ok"))
    with agent.token_budget() as run, agent.token_budget("candidate") as candidate:
        for _ in range(15):
            assert client.query_text("test") == "ok"
            assert run.reserved == candidate.reserved == 0
        assert 0 < agent.tokens_spent() - candidate.start < 900
        assert candidate.basis == run.basis == "estimated_utf8_4"
        with pytest.raises(agent.ApplicationLimit, match="candidate_token_budget"):
            client.query_text("x" * 5000)


def github(directory, crash=False):
    """Fake only history._request, as in test_history_resume. Preserve file revisions across processes."""
    folder = directory / "runs"
    folder.mkdir(parents=True, exist_ok=True)

    def sha(path):
        return hashlib.sha1(path.read_bytes()).hexdigest() if path.exists() else None

    def fake_request(url, token, method, payload=None):
        assert token == "offline"
        if "/git/trees/" in url:
            return {"tree": [{"type": "blob", "path": "runs/" + p.name, "sha": sha(p)}
                             for p in folder.glob("*.json*")]}
        path = directory / url.split("/contents/")[1]
        if method == "PUT":
            if payload.get("sha") != sha(path):
                raise urllib.error.HTTPError(url, 409, "conflict", {}, None)
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(base64.b64decode(payload["content"]))
            tmp.replace(path)
            if crash and path.name.endswith(".candidates.jsonl"):
                # The snapshot landed. Kill its owner before the ACK or any terminal push.
                os._exit(73)
            return {"content": {"sha": sha(path)}}
        if not path.exists():
            raise urllib.error.HTTPError(url, 404, "not found", {}, None)
        return {"sha": sha(path), "content": base64.b64encode(path.read_bytes()).decode()}

    return fake_request


async def lose_owner(directory):
    from faultseeker.server.runs import RunManager
    history._request = github(directory, crash=True)
    manager = RunManager()
    manager.start(txn_hash=HASH, chain="bsc", model="gpt-4o-mini", model_key="", rpc_url="")
    while manager.active:
        await asyncio.sleep(.02)
    raise AssertionError("The first candidate did not reach history")


@pytest.fixture
def lost(tmp_path, monkeypatch, shims):
    remote = tmp_path / "remote"
    disk = tmp_path / "lost-data"
    clean = {k: v for k, v in os.environ.items() if k not in CLEARED_ENV}
    env = dict(clean, FAULTSEEKER_DATA_DIR=str(disk), FAULTSEEKER_ANALYZE_ALL="1",
               FAULTSEEKER_HISTORY_TOKEN="offline", OPENAI_API_KEY=USER_KEY,
               FAULTSEEKER_WORKER_MODULE="tests.segment_worker", TEST_SEGMENT="1",
               PATH=shims + os.pathsep + os.environ["PATH"], PYTHONPATH=str(ROOT))
    result = subprocess.run([sys.executable, "-m", "tests.test_run_recovery", str(remote)],
                            env=env, timeout=60)
    assert result.returncode == 73
    shutil.rmtree(disk)
    monkeypatch.setattr(history, "_request", github(remote))
    path, = (remote / "runs").glob("*.json")
    doc = json.loads(path.read_text())
    assert doc["state"] == "running"
    assert USER_KEY not in path.read_text()
    doc["lease_until"] = time.time() - 1  # advance to the expiry boundary without a real wait
    path.write_text(json.dumps(doc))
    return path


def restart(make_client):
    return make_client(FAULTSEEKER_HISTORY_TOKEN="offline", OPENAI_API_KEY=USER_KEY,
                       FAULTSEEKER_ANALYZE_ALL="1", TEST_SEGMENT="1",
                       FAULTSEEKER_WORKER_MODULE="tests.segment_worker")


def archive(client, predicate):
    end = time.monotonic() + 15
    while time.monotonic() < end:
        rows = client.get("/api/runs").json()["runs"]
        if predicate(rows):
            return rows
        time.sleep(.05)
    raise AssertionError(rows)


def test_reconcile_after_process_and_disk_loss(lost, make_client):
    rid = lost.stem
    client = restart(make_client)
    rows = archive(client, lambda items: any(i["id"] == rid and i["state"] == "interrupted" for i in items))
    listed = next(i for i in rows if i["id"] == rid)
    disk = client.app_module.settings.RUNS_DIR / rid / "meta.json"
    for record in (listed, client.get(f"/api/runs/{rid}").json()["run"],
                   json.loads(disk.read_text()), history.fetch_record(rid)):
        assert record["state"] == "interrupted"
        assert record["summary"]["stop_reason"] == "owner_lease_expired"
        assert record["finished_at"] and record["error"]["code"] == "interrupted"


def test_resume_paid_candidate_once(lost, make_client):
    rid = lost.stem
    client = restart(make_client)
    rows = archive(client, lambda items: any(i.get("resume_from") == rid for i in items))
    child, = [i["id"] for i in rows if i.get("resume_from") == rid]
    data = wait_final(client, child, timeout=90)
    assert data["run"]["state"] == "completed", data
    paid = json.loads(history.fetch_candidates(rid).splitlines()[0])
    assert paid["ok"] and paid["findings"]
    assert data["run"]["candidates"][0]["identities"] == paid["identities"]
    assert data["run"]["candidates"][0]["run_id"] == rid
    carry = client.app_module.settings.RUNS_DIR / child / "candidates.jsonl"
    assert json.loads(carry.read_text().splitlines()[0])["findings"] == paid["findings"]
    analyzed = [line.strip().split("TEST analyzed ")[1] for line in data["logs"] if "TEST analyzed " in line]
    assert analyzed and not set(analyzed).intersection(paid["identities"])
    assert data["run"]["summary"]["analyzed"] == len(analyzed) + len(paid["identities"])
    client.portal.call(client.app_module.manager._reconcile)
    assert sum(i.get("resume_from") == rid for i in client.get("/api/runs").json()["runs"]) == 1


def test_live_owner_is_not_interrupted(lost, make_client):
    doc = json.loads(lost.read_text())
    doc["lease_until"] = time.time() + 120
    lost.write_text(json.dumps(doc))
    client = restart(make_client)
    rows = archive(client, bool)
    assert [i["state"] for i in rows] == ["running"]
    assert history.fetch_record(lost.stem)["state"] == "running"


def test_foreign_checkpoint_cannot_start_cold(lost, make_client):
    snapshot = lost.parent / (lost.stem + ".candidates.jsonl")
    row = json.loads(snapshot.read_text())
    row["chain"] = "eth"
    snapshot.write_text(json.dumps(row) + "\n")
    client = restart(make_client)
    archive(client, bool)
    client.portal.call(client.app_module.manager._reconcile)
    assert [r["state"] for r in client.get("/api/runs").json()["runs"]] == ["interrupted"]


def test_legacy_running_record_is_closed_without_spending(lost, make_client):
    doc = json.loads(lost.read_text())
    for key in ("owner", "lease_until", "key_source", "rpc_mode", "only_candidates"):
        doc.pop(key, None)
    lost.write_text(json.dumps(doc))
    client = restart(make_client)
    row, = archive(client, bool)
    assert row["state"] == "interrupted"
    assert row["summary"]["stop_reason"] == "legacy_owner_unknown"
    assert not history.fetch_record(lost.stem)["continue_after_restart"]


def test_renewal_beats_stale_reconciler(lost, make_client, monkeypatch):
    original = history._request
    renewed = []

    def race(url, token, method, payload=None):
        if method == "PUT" and url.endswith(lost.name) and not renewed:
            doc = json.loads(lost.read_text())
            doc["lease_until"] = time.time() + 120
            lost.write_text(json.dumps(doc))
            renewed.append(True)
        return original(url, token, method, payload)

    monkeypatch.setattr(history, "_request", race)
    client = restart(make_client)
    end = time.monotonic() + 10
    while not renewed and time.monotonic() < end:
        time.sleep(.02)
    assert renewed
    client.portal.call(client.app_module.manager._reconcile)
    assert [row["state"] for row in archive(client, bool)] == ["running"]
    assert history.fetch_record(lost.stem)["state"] == "running"


if __name__ == "__main__":
    asyncio.run(lose_owner(Path(sys.argv[1])))
