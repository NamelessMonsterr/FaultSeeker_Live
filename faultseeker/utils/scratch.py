"""Per-run scratch space.

Every run used to write to the same relative folders (`./temp2`, `./Implementation`, `./logs`), and ContractDownloader
deletes `./Implementation` wholesale after each address, so two runs in one service could delete each other's files
mid-parse. The service passes the run's own directory in FAULTSEEKER_WORK_DIR; with it unset every path is exactly what
it was before, so a single run behaves as it always did.

The contract cache is deliberately NOT per-run: it is the one thing worth sharing between runs (a demo re-analyses the
same contracts, and re-downloading them spends the explorer's rate limit). Its writes are atomic instead (see
contract_downloader._write_cache), so a concurrent reader sees a complete file or none.
"""
import os


def work_dir() -> str:
    """The run's private scratch root, or '' when the process was not given one."""
    return (os.environ.get("FAULTSEEKER_WORK_DIR") or "").strip()


def scratch_path(*parts: str) -> str:
    """A path under the run's scratch root, or the same relative path as before when there is no root."""
    base = work_dir()
    return os.path.join(base, *parts) if base else os.path.join(".", *parts)
