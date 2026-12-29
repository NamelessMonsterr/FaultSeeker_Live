"""Round-2 state-machine regressions. Each test fails on the reaudit base tree."""
import json
import os
import stat
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TX = "0x" + "ab" * 32
A = "0x" + "aa" * 20


def test_replay_timeout_is_bounded_by_run_timeout_and_heartbeats(tmp_path, monkeypatch, capsys):
    from faultseeker.data_collection.txn_replayer import TransactionReplayer

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    cast = bin_dir / "cast"
    cast.write_text("#!/bin/sh\nif [ \"$1\" = \"--version\" ]; then echo 'cast 1.9.0'; exit 0; fi\n"
                    "echo 'Traces:'; sleep 3; echo 'Transaction successfully executed.'; echo 'Gas used: 1'\n")
    cast.chmod(cast.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + "/usr/bin:/bin")
    monkeypatch.setenv("FAULTSEEKER_RUN_TIMEOUT", "3600")
    monkeypatch.setenv("FAULTSEEKER_REPLAY_TIMEOUT_SECONDS", "1")
    monkeypatch.setenv("FAULTSEEKER_REPLAY_HEARTBEAT_SECONDS", "0.2")
    started = time.monotonic()
    assert TransactionReplayer.transaction_replay(TX, "eth") is None
    assert time.monotonic() - started < 2.5
    out = capsys.readouterr().out
    assert "replay" in out and "timed out" in out
    assert TransactionReplayer.replay_timeout_seconds() < 3600


def test_console_candidate_fields_reset_between_transactions():
    js = (ROOT / "web/assets/console.js").read_text(encoding="utf-8")
    assert "resetCandidateFields" in js
    assert "candidateTxn" in js
    # preset pick and successful submit both clear the scoped fields
    assert js.count("resetCandidateFields(") >= 3


def test_filtered_requested_completion_is_its_own_axis():
    from faultseeker.utils.report_state import state

    cov = {"status": "limited", "limited": True, "candidates": 53, "analyzed": 1,
           "omitted_count": 52, "pending_count": 0, "failed_count": 0,
           "request_scope": {"requested": 1, "matched": 1, "selected": 1, "completed": 1},
           "pre_scope_only_count": 24}
    result = state(cov, ranked=True, unranked=False, ranking_problem=False,
                   rank_stop=False, diagnostic=None)
    assert result["report_status"] == "limited"  # honest overall badge, not COMPLETE
    assert result["scope_status"] == "requested_complete"
    assert result["requested_complete"] is True


def test_ranking_reserve_scales_to_selected_scope(monkeypatch):
    import networkx as nx
    from faultseeker.function_analysis.function_analyzer import FunctionAnalyzer
    from faultseeker.utils import agent

    monkeypatch.setenv("FAULTSEEKER_RUN_RESERVE_TOKENS", "50000")
    a = object.__new__(FunctionAnalyzer)
    a.fundflow_analysis = {"balance_change": {}}
    a.txn_seq = {"address_calls": {}}
    a.address_relation = nx.Graph()
    a._retrieved_sources = set()
    a._limit_stops = {}
    a._selected_count = 1
    called = []
    monkeypatch.setattr(a, "_run_candidate_impl",
                        lambda identities, label, budget_raised=False: called.append(identities))
    ledger = agent.TokenLedger("run", 40000)
    token = agent._SPENDING.set((ledger,))
    try:
        a._run_candidate([f"foo@{A}"], "foo")
    finally:
        agent._SPENDING.reset(token)
    assert called == [[f"foo@{A}"]], "44k of the reserve is not needed to rank one candidate"


def test_only_candidates_normalized_and_applied_before_narrowing(monkeypatch):
    from tests.test_function_analysis_state import analyzer, entry

    checksummed = "0xAaAaAaAaAaAaAaAaAaAaAaAaAaAaAaAaAaAaAaAa"
    monkeypatch.setenv("FAULTSEEKER_ONLY_CANDIDATES", f"foo@{checksummed}")
    a = analyzer({f"foo_{A}": entry(), f"bar_{A}": entry()})
    narrowed = []
    monkeypatch.setattr(a, "_narrowing_reply", lambda prompt, n: narrowed.append(prompt) or ["bar"])
    a._review_function_calls()
    assert narrowed == [], "a request filter must not be narrowed away by the model"
    assert a.only_candidates == {f"foo@{A}"}
    assert f"foo@{A}" in a.examined_function_memo


def test_pending_row_keeps_its_own_cause_when_paused():
    from faultseeker.server.results import normalize

    raw = {
        "transaction_hash": TX, "chain": "eth",
        "coverage": {"status": "limited", "limited": True, "candidates": 2, "selected": 2,
                     "analyzed": 0, "pending": [f"foo@{A}", f"bar@{A}"], "failed": [],
                     "omitted": [], "resume_at": f"foo@{A}", "stop_reason": "provider_outage",
                     "limit_stops": {f"bar@{A}": "ranking_reserve"}},
        "function_results": [
            {"identity": f"foo@{A}", "function": "foo", "address": A, "execution": "pending",
             "evidence": "not_analyzed", "reason": "provider outage, awaiting resume"},
            {"identity": f"bar@{A}", "function": "bar", "address": A, "execution": "pending",
             "evidence": "not_analyzed", "reason": "ranking reserve, awaiting resume",
             "stop_reason": "ranking_reserve"},
        ],
        "potentially_vulnerable_functions": {}, "ranked_suspicious_functions": [],
    }
    out = normalize(raw)
    reasons = {r["function"]: r["reason"] for r in out["functions"]}
    assert "ranking reserve" in reasons["bar"]
    assert "provider" in reasons["foo"]


def test_reconciler_uses_persisted_terminal_state_after_restart(tmp_path, monkeypatch):
    import asyncio
    from faultseeker.server import history, runs as runs_module
    from faultseeker.server.runs import Run, RunManager, settings

    monkeypatch.setattr(settings, "RUNS_DIR", tmp_path)
    run = Run(TX, "eth", "codex-proxy-sol62", "server", "server")
    run.state = "cancelled"
    run.owner = "owner-1"
    run.finished_at = time.time()
    manager = RunManager.__new__(RunManager)
    manager.runs, manager.active, manager._history_tasks = {}, {}, set()
    manager._remote, manager._closing, manager._tasks = {}, False, set()
    manager._persist(run)  # local meta survives a process restart
    manager.runs = {}  # simulate restart: nothing in memory

    doc = run.meta()
    doc.update(state="running", lease_until=0, cancel_requested=False)
    published = {}
    monkeypatch.setattr(history, "inventory", lambda: {history.record_path(run.id): "sha1"})
    monkeypatch.setattr(history, "fetch_record", lambda rid: json.loads(json.dumps(doc)))
    monkeypatch.setattr(history, "push", lambda d, rid, **kw: published.update(d) or True)
    asyncio.run(manager._reconcile())
    assert published.get("state") == "cancelled", published


def test_provider_window_reactive_pause_and_admission_estimate():
    from faultseeker.server.provider_window import estimate_window
    from faultseeker.utils.report_state import describe_failure

    class Resp:
        text = json.dumps({"error": {"type": "usage_limit_reached", "resets_at": 1798489237}})

    class Exc(Exception):
        body = Resp.text
        response = Resp()

    issue = describe_failure(Exc(), 429)
    assert issue["kind"] == "usage_limit_reached" and issue["resets_at"] == 1798489237

    now = 1798480000
    metas = [{"provider": "codex_proxy", "key_source": "server", "created_at": now - 60,
              "tokens_total": 300000, "summary": {}},
             {"provider": "codex_proxy", "key_source": "user", "created_at": now - 60,
              "tokens_total": 999999, "summary": {}}]
    est = estimate_window(metas, now=now, window_tokens=370000, window_seconds=18000)
    assert est["remaining_tokens"] == 70000
    assert est["estimated"] is True
