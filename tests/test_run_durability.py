"""A run must leave a readable record even if the process is killed mid-run.

The platform's 512 MB ceiling has already OOM-killed a run; until now the record of a running
run lived only in memory, so the kill took the stage, the memory number and the run id with it.
These tests pin that state is written as the run progresses and that a restart marks it
interrupted with the last stage it reached. OFFLINE.
"""
import json

import pytest

try:
    from faultseeker.server import runs as runs_module
    from faultseeker.server import settings
except ImportError as exc:
    pytest.skip(f"full requirements not installed: {exc}", allow_module_level=True)


@pytest.fixture()
def manager(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "RUNS_DIR", tmp_path / "runs")
    settings.RUNS_DIR.mkdir(parents=True, exist_ok=True)
    return runs_module.RunManager()


def new_run(manager):
    run = runs_module.Run("0x" + "ab" * 32, "optimism", "mercury", "custom", "server")
    manager.runs[run.id] = run
    manager._write_meta(run)
    return run


def meta_on_disk(run_id):
    return json.loads((settings.RUNS_DIR / run_id / "meta.json").read_text(encoding="utf-8"))


def test_a_running_run_reaches_disk_while_it_is_still_running(manager):
    run = new_run(manager)
    assert meta_on_disk(run.id)["state"] == "running"


def test_progress_lines_update_the_record_on_disk(manager):
    run = new_run(manager)
    run.last_persist_at = 0                       # nothing written by the throttle yet
    manager._handle_line(run, "      → Ranking suspicious functions...\n")
    manager._handle_line(run, "   ✓ Ranking completed - 50 addresses to analyze\n")
    on_disk = meta_on_disk(run.id)
    assert on_disk["stages"], "stages must be on disk, not only in memory"
    assert any(s["status"] in ("done", "active") for s in on_disk["stages"])


def test_the_memory_line_is_recorded_and_persisted(manager):
    run = new_run(manager)
    manager._handle_line(run, "      [memory] after stage 1 (trace and sources collected): peak RSS 210.5 MB\n")
    assert run.memory == "after stage 1 (trace and sources collected): peak RSS 210.5 MB"
    assert meta_on_disk(run.id)["memory"] == run.memory


def test_a_restart_marks_the_run_interrupted_with_the_stage_it_reached(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "RUNS_DIR", tmp_path / "runs")
    settings.RUNS_DIR.mkdir(parents=True, exist_ok=True)
    first = runs_module.RunManager()
    run = new_run(first)
    first._handle_line(run, "   ✓ Ranking completed - 50 addresses to analyze\n")
    reached = [s["id"] for s in meta_on_disk(run.id)["stages"] if s["status"] != "pending"]
    assert reached, "the run must have recorded progress before the simulated kill"

    second = runs_module.RunManager()              # a fresh process over the same directory
    on_disk = meta_on_disk(run.id)
    assert on_disk["state"] == "interrupted"
    assert on_disk["error"]["code"] == "interrupted"
    assert [s["id"] for s in on_disk["stages"] if s["status"] != "pending"] == reached
    assert second.history(5)[0]["id"] == run.id


def test_the_record_is_pushed_off_box_when_the_run_finishes(manager, monkeypatch):
    """A record that dies with the container is the failure this exists to prevent."""
    import asyncio
    pushed = []
    monkeypatch.setenv("FAULTSEEKER_HISTORY_TOKEN", "test-token")
    monkeypatch.setattr(runs_module.history, "push", lambda document, run_id: pushed.append((run_id, document)) or True)
    run = new_run(manager)

    async def scenario():
        await manager._finish(run, timed_out=False)
        for _ in range(20):
            if pushed:
                break
            await asyncio.sleep(0.05)

    asyncio.run(scenario())
    assert [run_id for run_id, _ in pushed] == [run.id]
    document = pushed[0][1]
    assert document["id"] == run.id and "stages" in document and "memory" in document


def test_a_long_run_flushes_off_box_at_most_once_per_interval(manager, monkeypatch):
    spawned = []
    monkeypatch.setenv("FAULTSEEKER_HISTORY_TOKEN", "test-token")
    monkeypatch.setattr(manager, "_spawn_history_push", lambda run: spawned.append(run.id))
    run = new_run(manager)
    run.last_history_push_at = 0
    manager._handle_line(run, "   ✓ Ranking completed - 50 addresses to analyze\n")
    manager._handle_line(run, "      [memory] after ranking: peak RSS 120.0 MB\n")
    manager._handle_line(run, "      [memory] after stage 2 (analysis): peak RSS 300.0 MB\n")
    assert spawned == [run.id], "one flush per interval, never per line"


def test_a_run_keeps_a_running_token_total(monkeypatch):
    """A whole-run token figure must exist in the record, not only in log lines that rotate away."""
    from faultseeker.server import progress

    line = "      [tokens] candidate(abc) prompt 1234, completion 56, total 1290"
    match = progress.TOKENS_LINE.search(line.strip())
    assert match and int(match.group(1)) == 1290


def test_a_failed_final_candidate_push_is_retried_before_the_run_finishes(manager, monkeypatch):
    """Run 3e37e2babde844f3 counted 52 recorded candidates and its history file held 51.

    The record push was fire-and-forget and was never retried, so a push that failed - a stale sha, a network blip, or one
    still in flight when the run ended - left the record a line short. That is the failure that makes a resume redo work
    or drop a result, so finalization now waits for the push and pushes again when the counter is behind.
    """
    import asyncio

    monkeypatch.setenv("FAULTSEEKER_HISTORY_TOKEN", "test-token")
    landed = []
    calls = {"n": 0}

    def push_that_fails_once(run_id, text):
        calls["n"] += 1
        if calls["n"] == 1:
            return False                       # the last push of the old code: it fails and nothing tries again
        landed.append(text)
        return True

    monkeypatch.setattr(runs_module.history, "push_candidates", push_that_fails_once)
    monkeypatch.setattr(runs_module.history, "push", lambda document, run_id: True)

    run = new_run(manager)
    path = manager._dir(run.id) / "candidates.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps({"identities": [f"f{i}@0xabc"], "ok": True, "reason": "",
                                           "tokens": 1, "finished_at": 1.0}) for i in range(3)) + "\n")

    async def scenario():
        manager._collect_candidates(run)       # first push: fails
        await manager._finish(run, timed_out=False)
        for _ in range(60):
            if landed:
                break
            await asyncio.sleep(0.05)

    asyncio.run(scenario())
    assert len(run.candidates) == 3
    assert landed, "the failed final push was never retried"
    assert landed[-1].count("\n") == 3, f"the record still holds {landed[-1].count(chr(10))} line(s)"
    assert run.candidates_pushed == 3


def test_only_one_candidate_push_is_in_flight_at_a_time(manager, monkeypatch):
    """Two overlapping pushes fight over the same file sha, and the loser takes a line with it."""
    import asyncio
    import time

    monkeypatch.setenv("FAULTSEEKER_HISTORY_TOKEN", "test-token")
    state = {"now": 0, "max": 0}
    landed = []

    def slow_push(run_id, text):
        state["now"] += 1
        state["max"] = max(state["max"], state["now"])
        time.sleep(0.1)
        state["now"] -= 1
        landed.append(text)
        return True

    monkeypatch.setattr(runs_module.history, "push_candidates", slow_push)
    monkeypatch.setattr(runs_module.history, "push", lambda document, run_id: True)

    run = new_run(manager)
    path = manager._dir(run.id) / "candidates.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)

    def write(count):
        path.write_text("\n".join(json.dumps({"identities": [f"f{i}@0xabc"], "ok": True, "reason": "",
                                              "tokens": 1, "finished_at": 1.0}) for i in range(count)) + "\n")

    async def scenario():
        write(1)
        manager._collect_candidates(run)
        write(2)
        manager._collect_candidates(run)
        write(3)
        manager._collect_candidates(run)
        await manager._finish(run, timed_out=False)
        for _ in range(60):
            if landed and landed[-1].count("\n") == 3:
                break
            await asyncio.sleep(0.05)

    asyncio.run(scenario())
    assert state["max"] == 1, "two pushes ran at the same time"
    assert landed[-1].count("\n") == 3
    assert run.candidates_pushed == 3
