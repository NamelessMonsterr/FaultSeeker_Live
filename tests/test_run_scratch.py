"""Per-run scratch and a shared, atomically written contract cache. OFFLINE: no network, no model.

Two runs in one service share a repository and a working directory. The source downloader parses into a relative output
folder and deletes it after every address, so without a private root run B deletes run A's files mid-parse. The parsed
cache is the one thing worth sharing (re-downloading spends the explorer's rate limit), so it is shared and written
atomically instead: a concurrent reader sees a whole file or none.
"""
import json
import os
from pathlib import Path

import pytest

from faultseeker.data_collection import contract_downloader as cd
from faultseeker.utils import scratch

ROOT = Path(__file__).resolve().parent.parent
ADDRESS = "0x" + "ab" * 20


# ------------------------------------------------------------------------------------- the scratch root itself

def test_without_a_root_every_path_is_what_it_was_before(monkeypatch):
    monkeypatch.delenv("FAULTSEEKER_WORK_DIR", raising=False)
    assert scratch.work_dir() == ""
    assert scratch.scratch_path("temp2") == "./temp2"
    assert scratch.scratch_path("Implementation") == "./Implementation"
    assert cd.ContractDownloader("eth", [ADDRESS]).output_dir == "./temp2"


def test_a_run_gets_its_own_root(monkeypatch, tmp_path):
    monkeypatch.setenv("FAULTSEEKER_WORK_DIR", str(tmp_path))
    first = cd.ContractDownloader("eth", [ADDRESS])
    assert first.output_dir == str(tmp_path / "temp2")
    assert first.cache_dir == "./data/cache/contracts"          # shared on purpose: reuse beats isolation here


def test_two_runs_never_parse_into_the_same_folder(monkeypatch, tmp_path):
    monkeypatch.setenv("FAULTSEEKER_WORK_DIR", str(tmp_path / "run-a"))
    a = cd.ContractDownloader("eth", [ADDRESS])
    monkeypatch.setenv("FAULTSEEKER_WORK_DIR", str(tmp_path / "run-b"))
    b = cd.ContractDownloader("eth", [ADDRESS])
    assert a.output_dir != b.output_dir
    assert a.cache_dir == b.cache_dir


def test_the_cache_location_can_be_moved(monkeypatch, tmp_path):
    monkeypatch.setenv("FAULTSEEKER_CONTRACT_CACHE", str(tmp_path / "cache"))
    assert cd.ContractDownloader("eth", [ADDRESS]).cache_dir == str(tmp_path / "cache")


# ---------------------------------------------------------------------------------- the cache write is atomic

def test_a_cache_write_leaves_a_complete_file_and_no_temporary(tmp_path):
    target = tmp_path / "cache" / "entry.json"
    cd._write_cache(str(target), {"function": "transfer"})
    assert json.loads(target.read_text()) == {"function": "transfer"}
    assert [p.name for p in target.parent.iterdir()] == ["entry.json"]


def test_a_failed_cache_write_never_leaves_a_half_written_entry(tmp_path, monkeypatch):
    target = tmp_path / "cache" / "entry.json"

    def boom(*_args, **_kwargs):
        raise TypeError("not serialisable")

    monkeypatch.setattr(cd.json, "dump", boom)
    with pytest.raises(TypeError):
        cd._write_cache(str(target), {"function": "transfer"})
    assert not target.exists()                                   # no reader can ever see this entry


def test_the_downloader_writes_its_cache_through_the_atomic_path(tmp_path):
    source = (ROOT / "faultseeker/data_collection/contract_downloader.py").read_text()
    assert "_write_cache(os.path.join(self.cache_dir" in source
    assert "with open(os.path.join(self.cache_dir, f'{address.lower()}" not in source
    assert "shutil.rmtree('./Implementation')" not in source      # the one call that deleted another run's files


# ------------------------------------------------------------------------------------- the service wiring

def test_the_worker_is_given_the_run_directory_and_uses_it():
    runs = (ROOT / "faultseeker/server/runs.py").read_text()
    worker = (ROOT / "faultseeker/server/worker.py").read_text()
    assert '"--work-dir", str(self._dir(run.id) / "scratch")' in runs
    assert 'os.environ["FAULTSEEKER_WORK_DIR"] = args.work_dir' in worker
    assert 'os.path.join(args.work_dir, "cache")' in worker


def test_more_than_one_run_is_a_setting_not_a_constant(monkeypatch):
    settings_source = (ROOT / "faultseeker/server/settings.py").read_text()
    assert 'FAULTSEEKER_MAX_CONCURRENT_RUNS' in settings_source
    from faultseeker.server import settings
    assert settings.MAX_CONCURRENT_RUNS >= 1
