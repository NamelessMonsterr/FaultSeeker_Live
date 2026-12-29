"""Regressions for implicit state transitions. Offline."""
import asyncio
import json

from faultseeker.server import history, runs, settings


def manager(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "RUNS_DIR", tmp_path)
    monkeypatch.setattr(history, "enabled", lambda: False)
    return runs.RunManager()


def test_prune_removes_run_folders_with_subfolders(tmp_path, monkeypatch):
    m = manager(tmp_path, monkeypatch)
    monkeypatch.setattr(settings, "MAX_STORED_RUNS", 0)
    (tmp_path / "old" / "scratch" / "cache").mkdir(parents=True)
    m._prune()
    assert not (tmp_path / "old").exists()


def test_failed_renewal_is_retried_on_the_next_heartbeat(tmp_path, monkeypatch):
    m = manager(tmp_path, monkeypatch)
    monkeypatch.setattr(history, "enabled", lambda: True)
    monkeypatch.setattr(settings, "HISTORY_FLUSH_SECONDS", 300)
    run = runs.Run("0x" + "1" * 64, "eth", "m", "server", "none")
    run.owner = "o"

    async def refused(*a, **k):
        return False
    monkeypatch.setattr(m, "_publish", refused)

    async def go():
        run.last_history_push_at = runs.time.time()
        await m._spawn_history_push(run)
    asyncio.run(go())
    assert runs.time.time() - run.last_history_push_at >= 300 - runs.HEARTBEAT_SECONDS


def test_lost_lease_is_not_reported_as_a_restart(tmp_path, monkeypatch):
    m = manager(tmp_path, monkeypatch)
    run = runs.Run("0x" + "1" * 64, "eth", "m", "server", "none")
    run.shutting_down = run.lease_lost = True
    asyncio.run(m._finish(run, False))
    assert run.state == "interrupted" and run.stop_reason == "owner_lease_expired"
    assert "ownership" in json.loads((tmp_path / run.id / "meta.json").read_text())["error"]["message"]


def test_carried_provider_gap_is_kept_until_retried(tmp_path):
    from tests.test_resume import _bare_analyzer
    record = str(tmp_path / "c.jsonl")
    first = _bare_analyzer(carry_out=record)
    first._carry_append(first._candidate_record(["swap@0xdef"], False, "ProviderFailure: HTTP 503", 5))
    second = _bare_analyzer(carry_in=record)
    second.unresolved_failures = {}
    second._carry_load()
    assert "swap@0xdef" in second.retry_records and "swap@0xdef" not in second.deferred_budget_retry
