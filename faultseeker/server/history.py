"""Off-box run records: one JSON file per run in a private GitHub repository.

The instance has no persistent disk, so a container restart takes data/runs with it. A record
that matters has to leave the box. Run ownership changes use the observed file revision.
A worker with history enabled must publish its claim before doing paid work.

Environment:
  FAULTSEEKER_HISTORY_TOKEN  a token with contents:write on the repository (required to push)
  FAULTSEEKER_HISTORY_REPO   "owner/name"; defaults to the private run-history repository
  FAULTSEEKER_HISTORY_FLUSH_SECONDS  minimum interval between periodic run updates
"""
import base64
import json
import logging
import os
import urllib.error
import urllib.request

log = logging.getLogger(__name__)

DEFAULT_REPO = "NamelessMonsterr/faultseeker-run-history"
API = "https://api.github.com"


def enabled() -> bool:
    return bool(os.environ.get("FAULTSEEKER_HISTORY_TOKEN", "").strip())


def repo() -> str:
    return os.environ.get("FAULTSEEKER_HISTORY_REPO", DEFAULT_REPO).strip() or DEFAULT_REPO


def record_path(run_id: str) -> str:
    return f"runs/{run_id}.json"


def _request(url: str, token: str, method: str, payload: dict = None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
        "Content-Type": "application/json", "User-Agent": "faultseeker-console"})
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.loads(response.read().decode("utf-8") or "{}")


def _current_sha(path: str, token: str) -> str:
    try:
        body = _request(f"{API}/repos/{repo()}/contents/{path}", token, "GET")
        return body.get("sha", "")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return ""
        raise


def inventory():
    """List both records and snapshots without the Contents directory's 1,000-entry limit."""
    tree = _request(f"{API}/repos/{repo()}/git/trees/HEAD?recursive=1", _token(), "GET")
    if tree.get("truncated"):
        raise ValueError("Incomplete history tree")
    return {entry["path"]: entry["sha"] for entry in tree["tree"]
            if entry.get("type") == "blob" and entry["path"].startswith("runs/")}


def _content(body, token):
    # Contents omits inline data above 1 MiB. Resolve the exact blob, never a new HEAD.
    if body.get("encoding") == "none":
        body = _request(f"{API}/repos/{repo()}/git/blobs/{body['sha']}", token, "GET")
    return base64.b64decode(body["content"]).decode("utf-8")


def push(document: dict, run_id: str, *, expected_sha=None, owned=False) -> bool:
    """Write one run record to the repository, replacing the previous version of that run."""
    token = os.environ.get("FAULTSEEKER_HISTORY_TOKEN", "").strip()
    if not token:
        return False
    path = record_path(run_id)
    body = {
        "message": f"run {run_id}: {document.get('state', 'unknown')} at {document.get('current_stage', '')}".strip(),
        "content": base64.b64encode(json.dumps(document, indent=1).encode("utf-8")).decode("ascii"),
    }
    if expected_sha is not None:
        sha = expected_sha  # empty means create only, including deterministic continuations
    elif owned:
        current = _request(f"{API}/repos/{repo()}/contents/{path}", token, "GET")
        previous = json.loads(_content(current, token))
        if previous.get("owner") != document["owner"] or previous.get("state") != "running":
            return False
        sha = current["sha"]
    else:
        sha = _current_sha(path, token)
    if sha:
        body["sha"] = sha
    try:
        _request(f"{API}/repos/{repo()}/contents/{path}", token, "PUT", body)
        return True
    except Exception as exc:                                  # noqa: BLE001 - never let history break a run
        log.warning("could not push the record of run %s: %s", run_id, exc)
        return False


def candidates_path(run_id: str) -> str:
    return f"runs/{run_id}.candidates.jsonl"


def push_candidates(run_id: str, text: str) -> bool:
    """Store the per-candidate record off the box, so a container restart costs one candidate rather than the run."""
    token = os.environ.get("FAULTSEEKER_HISTORY_TOKEN", "").strip()
    if not token or not text:
        return False
    path = candidates_path(run_id)
    body = {
        "message": f"run {run_id}: {len(text.splitlines())} candidate(s) recorded",
        "content": base64.b64encode(text.encode("utf-8")).decode("ascii"),
    }
    try:
        sha = _current_sha(path, token)
        if sha:
            body["sha"] = sha
        _request(f"{API}/repos/{repo()}/contents/{path}", token, "PUT", body)
        return True
    except Exception as exc:                                  # noqa: BLE001 - never let history break a run
        log.warning("could not push the candidate record of run %s: %s", run_id, exc)
        return False


def _token() -> str:
    """The history token, under the name the deployment actually sets.

    fetch_candidates used to read "FAULTSEKER_HISTORY_TOKEN" (one E), a name nothing sets, so the off-box
    candidate record could never be read back and every resume after a restart started cold.
    """
    return os.environ.get("FAULTSEEKER_HISTORY_TOKEN", "").strip() or os.environ.get("FAULTSEKER_HISTORY_TOKEN", "").strip()


def fetch_record(run_id: str):
    """The run record an earlier run left off the box, or None when there is none."""
    token = _token()
    if not token or not run_id:
        return None
    try:
        body = _request(f"{API}/repos/{repo()}/contents/{record_path(run_id)}", token, "GET")
        return json.loads(_content(body, token))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        log.warning("could not fetch the record of run %s: %s", run_id, exc)
        return None
    except Exception as exc:                                  # noqa: BLE001 - a missing record is a cold run
        log.warning("could not fetch the record of run %s: %s", run_id, exc)
        return None


def fetch_candidates(run_id: str):
    """The candidate record an earlier run left off the box, or None when there is none."""
    token = _token()
    if not token or not run_id:
        return None
    try:
        body = _request(f"{API}/repos/{repo()}/contents/{candidates_path(run_id)}", token, "GET")
        return _content(body, token)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        log.warning("could not fetch the candidate record of run %s: %s", run_id, exc)
        return None
    except Exception as exc:                                  # noqa: BLE001 - a missing record is a cold run
        log.warning("could not fetch the candidate record of run %s: %s", run_id, exc)
        return None


def document(run) -> dict:
    """The record: what the run is, where it got to, and what it was holding when it got there."""
    meta = run.meta()
    stages = meta.get("stages") or []
    reached = [s for s in stages if s.get("status") != "pending"]
    return {
        # The run's own configuration travels with it: without these a recovered run falls back to the Run defaults,
        # and a demo run is then reported as "Evidence (full limits)" - a claim about the limits that is simply false.
        **{k: meta.get(k) for k in ("key_source", "rpc_mode", "only_candidates", "first_candidates", "profile",
                                     "token_basis", "owner", "lease_until", "continue_after_restart", "stop_reason")},
        "id": meta.get("id"), "txn_hash": meta.get("txn_hash"), "chain": meta.get("chain"),
        "model": meta.get("model"), "provider": meta.get("provider"), "state": meta.get("state"),
        "created_at": meta.get("created_at"), "finished_at": meta.get("finished_at"),
        "last_activity_at": meta.get("last_activity_at"), "error": meta.get("error"),
        "memory": meta.get("memory"), "current": meta.get("current"), "stages": stages,
        "current_stage": reached[-1].get("label") if reached else "",
        "events": (run.events or [])[-200:],
        # What the run cost and what it has settled so far: a record without these could not answer "where did it get to".
        "tokens_total": meta.get("tokens_total"),
        "call_spend": meta.get("call_spend", []),
        "stage_attempts": meta.get("stage_attempts", {}),
        "resume_from": meta.get("resume_from"), "summary": meta.get("summary"),
        "candidates": list(getattr(run, "candidates", []) or []),
    }
