"""Run lifecycle: start a worker subprocess, stream its output into progress state, persist results.

State machine of one run (all transitions happen on the event loop, never from another thread):

    running --(finalization decides, in this precedence)--> interrupted   server shutdown        (shutting_down)
                                                         > cancelled     cancel was accepted     (cancel_requested)
                                                         > failed        timeout
                                                         > failed        fatal provider error
                                                         > completed / failed   worker outcome and its result file
    A failure while finalizing (normalising or writing the result, classifying the failure) ends as `failed`,
    never as a stranded `running`.

Admission: a run occupies `active` from start() until finalization, on every path including errors in start() itself.

Cancellation policy: the LAST decision wins ("late cancel wins"). A cancel is accepted for as long as the run is
`running`, which includes the window after the worker exited successfully but before finalization ran; that run
ends `cancelled` and its result is discarded. A cancel accepted before the worker exists means it is never
spawned; one that races the spawn terminates the worker right after it appears. Repeated cancels are idempotent.
"""
import asyncio
import json
import logging
import os
import re
import shutil
import signal
import sys
import time
import uuid
from pathlib import Path
from typing import Dict, List, Optional

from faultseeker import chains
from . import history, progress, results, settings
from .security import RUN_ID_RE, Redactor
from .worker import MARKER

log = logging.getLogger(__name__)
SHUTDOWN_WAIT_SECONDS = 15
HEARTBEAT_SECONDS = 45
LEASE_SECONDS = max(180, settings.HISTORY_FLUSH_SECONDS + 3 * HEARTBEAT_SECONDS)
FINAL_STATES = {"completed", "failed", "cancelled", "interrupted"}


class ResultProcessingError(Exception):
    """The worker succeeded but its result could not be normalised or stored."""


class BusyError(Exception):
    def __init__(self, active_id: str, started_at: float):
        super().__init__("busy")
        self.active_id, self.started_at = active_id, started_at


def _check_attempt_label(row):
    """Correct limit labels without losing the worker's evidence on reload."""
    outcome, reason = row.get("outcome"), row.get("reason")
    if outcome != "output_limit" and reason not in ("cap_hit", "truncated"):
        if outcome == "failed" and not reason:
            row["reason"] = "unknown"
        return
    used, cap = row.get("completion_tokens"), row.get("output_cap")
    if type(used) is int and used >= 0 and type(cap) is int and cap > 0:
        corrected = ("output_limit", "cap_hit") if used >= cap else ("failed", "truncated")
    elif outcome == "output_limit" or reason == "cap_hit":
        corrected = ("failed", "unknown")
    else:
        return  # Explicit truncation without usage is still evidence.
    if (outcome, reason) != corrected:
        row.setdefault("original_outcome", outcome or "unknown")
        row.setdefault("original_reason", reason or "unknown")
        row["outcome"], row["reason"] = corrected


class Run:
    def __init__(self, txn_hash: str, chain: str, model: str, rpc_mode: str, key_source: str):
        self.id = uuid.uuid4().hex[:16]
        self.txn_hash, self.chain, self.model = txn_hash, chain, model
        self.rpc_mode, self.key_source = rpc_mode, key_source
        self.provider = ""
        self.key_check = ""
        self.resume_from = ""            # id of the run whose finished candidates this run carries, when resuming
        self.candidates = []             # one compact record per finished candidate, for the off-box record
        self.candidates_pushed = 0       # how many of them the history repository already has
        self.candidates_push_task = None  # the push in flight, if any: one at a time, or an older snapshot can land last
        self.candidates_push_pending = False
        self.only_candidates = []
        # Candidates named to be attempted FIRST (ordering only, never a filter): with a run cap, the candidate
        # analysed last is the one the cap cuts.
        self.first_candidates = []
        self.profile = "evidence"      # the limit profile this run was started with; "demo" trades depth for finishing
        self.owner = ""
        self.lease_until = 0
        self.continue_after_restart = False
        self.stop_reason = None
        self.last_history_push_at = 0.0
        self.claim_failed = False
        self.require_checkpoint = False
        self.publish_lock = asyncio.Lock()
        self.connection_errors = 0
        self.state = "running"
        self.created_at = time.time()
        self.finished_at: Optional[float] = None
        self.error: Optional[dict] = None
        self.stages = [dict(s, status="pending") for s in progress.STAGES]
        self.current = {"title": "Starting the pipeline",
                        "description": "Waiting for the first confirmed progress event."}
        self.last_activity_at = self.created_at
        self.events: List[dict] = []
        self.logs: List[str] = []
        self.log_offset = 0           # number of lines dropped from the front of the ring buffer
        self.summary: Optional[dict] = None
        # supervisor-only state
        self.proc: Optional[asyncio.subprocess.Process] = None
        self.redactor = Redactor()
        self.shutting_down = False
        self.lease_lost = False
        self.cancel_requested = False
        self.provider_window = None
        self.provider_issue = None
        self.fatal: Optional[dict] = None
        self.cast_error = ""
        self.explorer_error = ""
        self.collect_error = None
        self.model_errors = 0
        self.worker_error: Optional[dict] = None
        self.result_ready = False
        self.log_bytes = 0
        # durable progress: a run must leave a readable record even if the process is killed
        self.memory = ""
        self.stage_attempts = {}
        self.call_spend = []
        self.tokens_total = 0
        self.token_basis = "none"
        self.last_persist_at = 0.0

    # -- serialisation -----------------------------------------------------------------------------
    def meta(self) -> dict:
        return {
            "owner": self.owner, "lease_until": self.lease_until, "only_candidates": self.only_candidates,
            "first_candidates": self.first_candidates,
            "profile": self.profile,
            "continue_after_restart": self.continue_after_restart, "stop_reason": self.stop_reason,
            "id": self.id, "txn_hash": self.txn_hash, "chain": self.chain, "model": self.model,
            "provider": self.provider, "key_check": self.key_check,
            "rpc_mode": self.rpc_mode, "key_source": self.key_source, "state": self.state,
            "created_at": self.created_at, "finished_at": self.finished_at,
            "last_activity_at": self.last_activity_at, "error": self.error,
            "stages": self.stages, "current": self.current, "summary": self.summary,
            "memory": self.memory, "token_basis": self.token_basis, "tokens_total": self.tokens_total, "stage_attempts": self.stage_attempts,
            "candidates": self.candidates, "log_offset": self.log_offset,
            "connection_errors": self.connection_errors, "model_errors": self.model_errors,
            "call_spend": self.call_spend, "resume_from": self.resume_from,
            "cancel_requested": self.cancel_requested, "provider_window": getattr(self, "provider_window", None),
        }


def chain_env(chain: str) -> str:
    return re.sub(r'[^A-Za-z0-9]', '_', str(chain or '')).upper() or '<CHAIN>'


class RunManager:
    def __init__(self):
        self.runs: Dict[str, Run] = {}
        self.active: Dict[str, Run] = {}
        self._tasks: set = set()          # supervisor tasks, retained so shutdown() can await them
        self._history_tasks: set = set()  # in-flight off-box record pushes
        settings.RUNS_DIR.mkdir(parents=True, exist_ok=True)
        self._remote = {}
        self.recovering = history.enabled()
        self._recovery = None
        self._closing = False
        self._mark_interrupted()
        self._ensure_recovery()

    def _ensure_recovery(self):
        if self._closing or not history.enabled() or self._recovery is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # module-level manager, retry on the first API call
        self._recovery = loop.create_task(self._recover())

    async def _recover(self):
        while not self._closing:
            try:
                await self._reconcile()
                self.recovering = False
            except Exception:
                log.exception("Could not reconcile history")
            await asyncio.sleep(min(HEARTBEAT_SECONDS, max(1, settings.HISTORY_FLUSH_SECONDS)))

    @staticmethod
    def _interrupt(doc, reason):
        doc.update(state="interrupted", lease_until=0, finished_at=time.time(), stop_reason=reason,
                   summary=dict(doc.get("summary") or {}, stop_reason=reason),
                   error={"code": "interrupted", "message": "Run ownership ended: " + reason,
                          "hint": "Check the archive for a continuation."},
                   current={"title": "Run interrupted", "description": reason})
        for stage in doc.get("stages") or []:
            if stage.get("status") == "active":
                stage["status"] = "interrupted"

    def _restore(self, doc):
        rid = doc["id"]
        folder = self._dir(rid)
        folder.mkdir(parents=True, exist_ok=True)
        run = Run(doc["txn_hash"], doc["chain"], doc["model"], "server", "none")
        for key in run.meta():
            if key in doc and doc[key] is not None:
                setattr(run, key, doc[key])
        run.events = doc.get("events") or []
        self.runs[rid] = run
        self._persist(run)
        if isinstance(doc.get("report"), dict):
            self._write_result(run, doc["report"])
        return run

    async def _reconcile(self):
        files = await asyncio.to_thread(history.inventory)
        pending = []
        for path, sha in files.items():
            rid = Path(path).stem
            if (not RUN_ID_RE.fullmatch(rid) or path != history.record_path(rid)
                    or rid in self.active or rid in self._history_tasks):
                continue
            try:
                cached, doc = self._remote.get(rid, (None, None))
                if cached != sha:
                    doc = await asyncio.to_thread(history.fetch_record, rid)
                    if not doc or doc.get("id") != rid or rid in self.active:
                        continue
                    for key in ("chain", "txn_hash", "model"):
                        if not isinstance(doc.get(key), str):
                            raise ValueError("Invalid run metadata")
                local = self.runs.get(rid) or self._load(rid)
                if doc["state"] == "running" and local and local.owner == doc.get("owner") and (
                        local.state in FINAL_STATES or getattr(local, "cancel_requested", False)):
                    if local.state not in FINAL_STATES:
                        local.state = "cancelled"
                        local.finished_at = local.finished_at or time.time()
                        self._persist(local)
                    # The final write never landed. This process knows the outcome, so publish it, never "interrupted".
                    await self._publish(local, final=True)
                    continue
                expiry = doc.get("lease_until")
                if doc["state"] == "running" and not (
                        doc.get("owner") and type(expiry) in (int, float) and time.time() < expiry <= time.time() + LEASE_SECONDS + 30):
                    doc = json.loads(json.dumps(doc))
                    reason = "owner_lease_expired" if doc.get("owner") else "legacy_owner_unknown"
                    self._interrupt(doc, reason)
                    if history.candidates_path(rid) in files:
                        text = await asyncio.to_thread(history.fetch_candidates, rid)
                        try:
                            rows = self._verified_rows(doc, text)
                        except (ValueError, TypeError, AttributeError):
                            rows = []
                        if rows:
                            doc["candidates"] = self._compact(rows)
                            own = [row for row in rows if row.get("run_id") == rid]
                            # The JSONL can land before the next heartbeat. Its spend is a lower bound.
                            spent = sum(row.get("tokens", 0) for row in own if type(row.get("tokens")) is int)
                            doc["tokens_total"] = max(doc.get("tokens_total") or 0, spent)
                            bases = {row.get("token_basis") for row in own} | {doc.get("token_basis")}
                            bases -= {None, "none"}
                            doc["token_basis"] = "mixed" if len(bases) > 1 else next(iter(bases), "none")
                            outcomes = {i: row for row in rows for i in row["identities"]}
                            doc["summary"].update(analyzed=sum(row["ok"] for row in outcomes.values()),
                                                  checkpoint_identities=len(outcomes))
                    # Old records have no proof that server credentials and selection are reproducible.
                    doc["continue_after_restart"] = (bool(doc.get("owner")) and not doc.get("cancel_requested")
                                                      and self._recoverable(doc))
                    if not await asyncio.to_thread(history.push, doc, rid, expected_sha=sha):
                        continue  # a renewal or terminal write won
                    cached = None
                if cached != sha:
                    local = self.runs.get(rid)
                    if not (local and local.state in FINAL_STATES and local.state == doc["state"]
                            and local.owner == doc.get("owner") and local.finished_at == doc.get("finished_at")):
                        self._restore(doc)
                    self._remote[rid] = (sha, doc)
                if doc["state"] == "interrupted" and doc.get("continue_after_restart") and self._recoverable(doc):
                    pending.append(doc)
            except Exception:
                log.exception("Invalid history record %s", rid)
        for doc in pending:
            if self._closing or len(self.active) >= settings.MAX_CONCURRENT_RUNS:
                break
            rid = doc["id"]
            child = uuid.uuid5(uuid.NAMESPACE_URL, "faultseeker/resume/" + rid).hex[:16]
            if (child in self.active or child in self._history_tasks or history.record_path(child) in files
                    or (child in self.runs and self.runs[child].owner)):
                continue
            try:
                await self._continue(doc, child, await asyncio.to_thread(history.inventory))
            except Exception:
                log.exception("Could not continue %s", rid)

    @staticmethod
    def _recoverable(doc):
        return (doc.get("key_source") in ("server", "none") and doc.get("rpc_mode") == "server"
                and isinstance(doc.get("only_candidates"), list)
                and all(isinstance(i, str) for i in doc["only_candidates"])
                and isinstance(doc.get("first_candidates") or [], list)
                and all(isinstance(i, str) for i in (doc.get("first_candidates") or [])))

    @staticmethod
    def _verified_rows(doc, text):
        rows = []
        for line in (text or "").splitlines():
            row = json.loads(line)
            ids = row.get("identities")
            if (row.get("chain") != doc["chain"] or str(row.get("txn_hash")).lower() != doc["txn_hash"].lower()
                    or type(row.get("ok")) is not bool or not isinstance(ids, list) or not ids
                    or any(not isinstance(row.get(k, {}), dict) for k in
                           ("findings", "evidence_gaps", "reduction_log", "verdict_rejections"))
                    or not all(isinstance(i, str) and i for i in ids)):
                return []
            rows.append(row)
        seen = {i: row["ok"] for row in rows for i in row["identities"]}
        summary = doc.get("summary") or {}
        expected = max(summary.get("checkpoint_identities", 0),
                       summary.get("analyzed", 0) + summary.get("failed_count", 0) + len(summary.get("limit_stops") or {}))
        if len(seen) < expected:
            return []
        for previous in doc.get("candidates") or []:
            for identity in previous["identities"]:
                if identity not in seen or (previous["ok"] and not seen[identity]):
                    return []
        return rows

    async def _continue(self, doc, child, files):
        rid = doc["id"]
        # A resumed worker can die before copying the inherited checkpoint forward.
        source = rid
        visited = set()
        ancestor = doc
        while history.candidates_path(source) not in files and ancestor.get("resume_from"):
            visited.add(source)
            source = ancestor["resume_from"]
            if not RUN_ID_RE.fullmatch(source) or source in visited:
                return
            ancestor = await asyncio.to_thread(history.fetch_record, source)
            if not ancestor or ancestor.get("txn_hash") != doc["txn_hash"] or ancestor.get("chain") != doc["chain"]:
                return
        if history.candidates_path(source) in files:
            text = await asyncio.to_thread(history.fetch_candidates, source)
            rows = self._verified_rows(doc, text)
            if not rows or (ancestor is not doc and not self._verified_rows(ancestor, text)):
                return
            seen = {i for row in rows for i in row["identities"]}
            path = self._dir(rid) / "candidates.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".resume")
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, path)
            if not self.prepare_resume(rid, doc["txn_hash"], doc["chain"], len(seen)):
                return
        elif any(d.get("candidates") or (d.get("summary") or {}).get("analyzed")
                 or (d.get("summary") or {}).get("checkpoint_identities") for d in (doc, ancestor)):
            return
        if (doc["chain"] not in settings.CHAIN_IDS or not re.fullmatch(r"0x[0-9a-fA-F]{64}", doc["txn_hash"])
                or doc["model"] not in {m["id"] for m in settings.models()}):
            return
        resolved = settings.registry().resolve(doc["model"])
        if resolved.provider.id != doc.get("provider") or resolved.id != doc["model"]:
            return
        if resolved.provider.api_key_env and not settings.server_has_key(resolved.provider):
            return
        if not self._closing and history.record_path(child) not in files:
            self.start(txn_hash=doc["txn_hash"], chain=doc["chain"], model=doc["model"],
                       model_key="", rpc_url="", resume_from=rid, only_candidates=doc["only_candidates"],
                       first_candidates=doc.get("first_candidates") or [],
                       _continuation_id=child)


    # -- storage helpers ---------------------------------------------------------------------------
    def _dir(self, run_id: str) -> Path:
        return settings.RUNS_DIR / run_id

    def prepare_resume(self, run_id, txn_hash, chain, expected):
        """Verify the snapshot before admission. A lagging remote copy must not repeat paid work."""
        path = self._dir(run_id) / "candidates.jsonl"
        local = path.exists()
        text = path.read_text(encoding="utf-8") if local else history.fetch_candidates(run_id)
        if not text:
            return not expected
        settled = set()
        for line in text.splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if (isinstance(row, dict) and row.get("chain") == chain
                    and str(row.get("txn_hash")).lower() == txn_hash.lower()
                    and isinstance(row.get("ok"), bool) and isinstance(row.get("identities"), list)):
                settled.update(i for i in row["identities"] if isinstance(i, str))
        if len(settled) < expected:
            return False
        if not local:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
            temporary.write_text(text, encoding="utf-8")
            os.replace(temporary, path)
        return True

    def _write_meta(self, run: Run):
        d = self._dir(run.id)
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / "meta.json.tmp"
        tmp.write_text(json.dumps(run.meta()), encoding="utf-8")
        os.replace(tmp, d / "meta.json")

    def _mark_interrupted(self):
        for d in settings.RUNS_DIR.glob("*/meta.json"):
            try:
                meta = json.loads(d.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if meta.get("state") == "running":
                expiry = meta.get("lease_until")
                if (history.enabled() and meta.get("owner") and type(expiry) in (int, float)
                        and time.time() < expiry <= time.time() + LEASE_SECONDS + 30):
                    continue
                self._interrupt(meta, "server_restart")
                tmp = d.with_name("meta.json.tmp")
                tmp.write_text(json.dumps(meta), encoding="utf-8")
                os.replace(tmp, d)

    def _prune(self):
        dirs = sorted((p for p in settings.RUNS_DIR.iterdir() if p.is_dir()), key=lambda p: p.stat().st_mtime)
        excess = len(dirs) - settings.MAX_STORED_RUNS
        for p in dirs:
            if excess <= 0:
                break
            if p.name in self.active or any(r.resume_from == p.name for r in self.active.values()):
                continue
            # A run folder holds subfolders (scratch/). A folder that cannot be removed must not block admission.
            shutil.rmtree(p, ignore_errors=True)
            self.runs.pop(p.name, None)
            excess -= 1

    # -- public API --------------------------------------------------------------------------------
    def start(self, *, txn_hash: str, chain: str, model: str, model_key: str, rpc_url: str,
              key_check: str = "", resume_from: str = "", only_candidates=None, profile: str = "evidence",
              first_candidates=None,
              _continuation_id=None) -> Run:
        self._ensure_recovery()
        if len(self.active) >= settings.MAX_CONCURRENT_RUNS:
            current = next(iter(self.active.values()))
            raise BusyError(current.id, current.created_at)
        reg = settings.registry()
        resolved = reg.resolve(model)                       # explicit provider from the registry, never guessed
        provider = resolved.provider
        key_env = provider.api_key_env
        server_key = os.environ.get(key_env, "").strip() if key_env else ""
        effective_key = model_key or server_key
        run = Run(txn_hash, chain, resolved.id, "custom" if rpc_url else "server",
                  "user" if model_key else ("server" if server_key else "none"))
        if _continuation_id:
            run.id = _continuation_id
        run.only_candidates = list(only_candidates or [])
        run.first_candidates = list(first_candidates or [])
        run.profile = profile
        run.owner = uuid.uuid4().hex
        run.provider = provider.id
        run.key_check = key_check
        run.resume_from = resume_from or ""
        if run.resume_from:
            run.require_checkpoint = (self._dir(run.resume_from) / "candidates.jsonl").is_file()
        run.redactor = Redactor(*self._secrets(reg, model_key, effective_key, rpc_url, resolved))
        self.runs[run.id] = run
        self.active[run.id] = run               # admission is taken here ...
        supervisor = None
        try:
            self._prune()
            self._write_meta(run)
            self._event(run, "Run accepted", "info")
            worker_env = self._worker_env(reg, provider, effective_key, rpc_url)
            worker_env["FAULTSEEKER_RUN_ID"] = run.id
            # Only explicitly configured cross-provider fallbacks receive their own server key.
            for lane in reg.analysis_lanes(resolved.id)[1:]:
                key = reg.resolve(lane).provider.api_key_env
                if key and key != key_env:
                    worker_env[key] = os.environ[key]
            # A demo run's shorter limits reach the worker the same way every other limit does: through its own env.
            from . import profiles as _profiles
            worker_env.update(_profiles.env(run.profile))
            # Provider-window awareness: shrink this run's cap to the estimated
            # remainder of the quota window; refuse only on a provider-reported
            # future reset or when nothing usable remains.
            from .provider_window import WindowExhaustedError, estimate_window, window_config
            cfg = window_config()
            if cfg["window_tokens"] > 0 and run.key_source == "server" and provider.id == cfg["provider"]:
                metas = []
                for meta_path in settings.RUNS_DIR.glob("*/meta.json"):
                    try:
                        metas.append(json.loads(meta_path.read_text(encoding="utf-8")))
                    except (OSError, ValueError):
                        continue
                metas = [m for m in metas if m.get("id") != run.id]
                est = estimate_window(metas, window_tokens=cfg["window_tokens"],
                                      window_seconds=cfg["window_seconds"], provider=cfg["provider"])
                reserve = int(worker_env.get("FAULTSEEKER_RUN_RESERVE_TOKENS") or 0)
                if not _continuation_id and est["resets_at"]:
                    raise WindowExhaustedError(est["resets_at"])
                if not _continuation_id and est["remaining_tokens"] <= reserve:
                    raise WindowExhaustedError(est["resets_at"])
                current_cap = worker_env.get("FAULTSEEKER_RUN_TOKENS")
                effective = min(int(current_cap), est["remaining_tokens"]) if current_cap else est["remaining_tokens"]
                worker_env["FAULTSEEKER_RUN_TOKENS"] = str(max(1, effective))
                run.provider_window = {**est, "effective_run_tokens": max(1, effective)}
                self._write_meta(run)
            if only_candidates:
                # A diagnosis re-runs one candidate, not a chain: the worker analyses only these identities.
                worker_env["FAULTSEEKER_ONLY_CANDIDATES"] = ",".join(str(c) for c in only_candidates)
            if first_candidates:
                # Ordering, not filtering: these are attempted first and every other candidate is still attempted.
                worker_env["FAULTSEEKER_FIRST_CANDIDATES"] = ",".join(str(c) for c in first_candidates)
            supervisor = self._supervise(run, worker_env)
            task = asyncio.get_running_loop().create_task(supervisor)
        except BaseException:
            # ... so it must be given back on any failure before the supervisor owns the run.
            self.active.pop(run.id, None)
            self.runs.pop(run.id, None)
            if supervisor is not None:
                supervisor.close()
            shutil.rmtree(self._dir(run.id), ignore_errors=True)
            raise
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return run

    @staticmethod
    def _secrets(reg, model_key, effective_key, rpc_url, resolved):
        """Everything that must never appear in logs, errors, stored metadata or API responses."""
        out = [model_key, effective_key, rpc_url, os.environ.get("ETHERSCAN_API_KEY", "").strip(), settings.ACCESS_CODE]
        out += [os.environ.get(n, "").strip() for n in reg.all_key_envs()]      # server-held keys of every provider
        out += [os.environ.get(f"FAULTSEEKER_DEFAULT_RPC_{c.upper()}", "").strip() for c in chains.CHAINS]   # operator RPC defaults may embed a key
        for provider in reg.providers.values():                                   # private endpoints are sensitive too
            if provider.type == "openai_compatible" and not provider.public_endpoint:
                out.append((provider.base_url or os.environ.get(provider.base_url_env or "", "")).strip().rstrip("/"))
        out.append(resolved.host or "")
        return out

    @staticmethod
    def _worker_env(reg, provider, effective_key, rpc_url):
        """The worker gets only what this run needs: one provider key, no access code, no other providers' keys."""
        env = dict(os.environ, PYTHONUNBUFFERED="1", PYTHONPATH=str(settings.ROOT), FAULTSEEKER_ISOLATED_RUN="1")
        for name in reg.all_key_envs() + ["FAULTSEEKER_ACCESS_CODE", "FAULTSEEKER_SESSION_SECRET",
                                         "FAULTSEEKER_HISTORY_TOKEN", "FAULTSEKER_HISTORY_TOKEN",
                                         "FAULTSEEKER_CHECKPOINT_ACK", "FAULTSEEKER_REQUIRE_CARRY"]:
            env.pop(name, None)
        if provider.api_key_env and effective_key:
            env[provider.api_key_env] = effective_key
        if rpc_url:
            env["FAULTSEEKER_RPC_URL"] = rpc_url
        else:
            env.pop("FAULTSEEKER_RPC_URL", None)
        # The Python RPC client re-validates the endpoint at connect time (public addresses only, pinned) unless private endpoints
        # were explicitly allowed for this server.
        if settings.ALLOW_PRIVATE_RPC:
            env.pop("FAULTSEEKER_ENFORCE_PUBLIC_RPC", None)
        else:
            env["FAULTSEEKER_ENFORCE_PUBLIC_RPC"] = "1"
        return env

    def get(self, run_id: str) -> Optional[Run]:
        self._ensure_recovery()
        if not RUN_ID_RE.match(run_id or ""):
            return None
        if run_id in self.runs:
            return self.runs[run_id]
        if run_id in self._remote:
            return self._restore(self._remote[run_id][1])
        return self._load(run_id)

    def _load(self, run_id: str) -> Optional[Run]:
        d = self._dir(run_id)
        try:
            meta = json.loads((d / "meta.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        run = Run(meta["txn_hash"], meta["chain"], meta["model"], meta.get("rpc_mode", "server"),
                  meta.get("key_source", "none"))
        run.id = run_id
        # Restore only persisted fields. Older runs retain defaults for missing keys.
        for key in run.meta():
            if key != "id" and key in meta:
                setattr(run, key, meta[key])
        for row in run.stage_attempts.get("classify", []):
            _check_attempt_label(row)
        try:
            run.events = [json.loads(x) for x in (d / "events.jsonl").read_text(encoding="utf-8").splitlines() if x]
        except (OSError, ValueError):
            run.events = []
        try:
            run.logs = (d / "logs.txt").read_text(encoding="utf-8").splitlines()[-settings.MAX_LOG_LINES_MEMORY:]
        except OSError:
            run.logs = []
        self.runs[run_id] = run
        return run

    def result(self, run_id: str, raw: bool = False) -> Optional[dict]:
        self._ensure_recovery()
        if not RUN_ID_RE.match(run_id or ""):
            return None
        path = self._dir(run_id) / ("result.raw.json" if raw else "result.json")
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def history(self, limit: int = 50) -> List[dict]:
        self._ensure_recovery()
        items = []
        fields = ("id", "txn_hash", "chain", "model", "state", "created_at", "finished_at", "summary",
                  "error", "resume_from", "stop_reason")
        for d in settings.RUNS_DIR.glob("*/meta.json"):
            try:
                meta = json.loads(d.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            live = self.runs.get(meta.get("id"))
            if live:
                meta = live.meta()
            items.append({k: meta.get(k) for k in fields})
        local = {m["id"] for m in items}
        for rid, (_, doc) in self._remote.items():
            if rid not in local:
                items.append({k: doc.get(k) for k in fields})
        items.sort(key=lambda m: m.get("created_at") or 0, reverse=True)
        return items[:limit]

    def known_hashes(self) -> List[dict]:
        seen, out = set(), []
        for item in self.history(200):
            if item["txn_hash"] not in seen:
                seen.add(item["txn_hash"])
                out.append({"hash": item["txn_hash"], "chain": item["chain"]})
        replay = settings.ROOT / "data" / "cache" / "replay"
        if replay.exists():
            for f in sorted(replay.glob("0x*.txt"), key=lambda p: p.stat().st_mtime, reverse=True)[:50]:
                h = f.stem.lower()
                if h not in seen:
                    seen.add(h)
                    out.append({"hash": h, "chain": ""})
        return out

    async def cancel(self, run: Run) -> bool:
        """Accept a cancellation. True while the run is still running (repeat calls are no-ops), False once finished."""
        if run.state != "running" or run.id not in self.active:
            return False
        if run.cancel_requested:
            return True                                      # idempotent: no second event, no second kill
        run.cancel_requested = True
        self._event(run, "Cancellation requested", "warn")
        if history.enabled() and run.lease_until:
            task = asyncio.create_task(self._publish(run))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        await self._kill(run)                                # no process yet? _supervise checks the flag around spawn
        return True

    async def shutdown(self):
        self._closing = True
        if self._recovery:
            self._recovery.cancel()
            await asyncio.gather(self._recovery, return_exceptions=True)
        runs = list(self.active.values())
        for run in runs:
            run.shutting_down = True
        await asyncio.gather(*(self._kill(run) for run in runs), return_exceptions=True)
        tasks = [t for t in self._tasks if not t.done()]
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=SHUTDOWN_WAIT_SECONDS)
            for task in pending:                             # a supervisor that is stuck must not hang shutdown
                task.cancel()
            if pending:
                await asyncio.wait(pending, timeout=5)

    def _spawn_kill(self, run: Run):
        """Kill from synchronous code (line handlers). The task is retained so shutdown() can await it."""
        task = asyncio.get_running_loop().create_task(self._kill(run))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    @staticmethod
    def _stop_requested(run: Run) -> bool:
        return run.cancel_requested or run.shutting_down

    # -- supervision -------------------------------------------------------------------------------
    async def _kill(self, run: Run):
        proc = run.proc
        if not proc or proc.returncode is not None:
            return
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            return
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except asyncio.TimeoutError:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                return
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except asyncio.TimeoutError:
                pass

    def _event(self, run: Run, message: str, level: str = "info"):
        now = time.time()
        run.last_activity_at = now
        run.events.append({"seq": len(run.events) + 1, "ts": now, "level": level, "message": message})

    def _log(self, run: Run, line: str):
        line = run.redactor.clean(line.rstrip("\r\n"))[:settings.MAX_LOG_LINE_CHARS]
        run.logs.append(line)
        if len(run.logs) > settings.MAX_LOG_LINES_MEMORY:
            drop = len(run.logs) - settings.MAX_LOG_LINES_MEMORY
            del run.logs[:drop]
            run.log_offset += drop
        if run.log_bytes < settings.MAX_LOG_FILE_BYTES:
            run.log_bytes += len(line) + 1
            with open(self._dir(run.id) / "logs.txt", "a", encoding="utf-8") as fh:
                fh.write(line + "\n")

    def _set_stage(self, run: Run, stage_id: str, status: str):
        idx = progress.STAGE_INDEX[stage_id]
        for i, stage in enumerate(run.stages):
            if i < idx and stage["status"] != "done":
                stage["status"] = "done"
        run.stages[idx]["status"] = status

    def _apply(self, run: Run, update: progress.Update):
        if update.complete_stage:
            self._set_stage(run, update.complete_stage, "done")
        else:
            self._set_stage(run, update.stage, "active")
        run.current = {"title": update.title, "description": update.description}
        if update.activity:
            self._event(run, update.activity, "info")
        else:
            run.last_activity_at = time.time()

    def _handle_line(self, run: Run, line: str):
        line = run.redactor.clean(line)
        if line.startswith(MARKER):
            try:
                payload = json.loads(line[len(MARKER):].strip())
            except ValueError:
                return
            event = payload.get("event")
            if event == "start":
                self._set_stage(run, "collect", "active")
                run.current = {"title": "Pipeline started", "description": "Preparing to fetch the transaction."}
                self._event(run, "Pipeline started", "info")
            elif event == "call_spend":
                fields = ("attempts", "failed_attempts", "failed_tokens", "unconfirmed_reserve")
                if all(type(payload.get(k)) is int and payload[k] >= 0 for k in fields):
                    row = {k: payload[k] for k in fields}
                    stage, reason = payload.get("stage"), payload.get("reason")
                    statuses = payload.get("http_statuses")
                    row["stage"] = stage if stage in ("classify", "rank", "analyze") else None
                    row["reason"] = reason if reason is None or re.fullmatch(r"[a-z_]{1,40}", str(reason)) else "failed"
                    row["http_statuses"] = [n for n in statuses if type(n) is int and 100 <= n <= 599] if isinstance(statuses, list) else []
                    run.call_spend.append(row)
            elif event == "stage_attempt":
                stage = payload.get("stage")
                latency = payload.get("latency_ms")
                if (stage in ("classify", "analyze", "rank") and
                        payload.get("outcome") in ("ok", "limit", "failed", "timeout", "output_limit", "reasoning_exhausted") and
                        isinstance(latency, (int, float)) and 0 <= latency < float("inf") and
                        all(isinstance(payload.get(k), str) for k in ("model", "operation"))):
                    run.stage_attempts.setdefault(stage, []).append({
                        "model": payload["model"][:160], "operation": payload["operation"][:100],
                        "outcome": payload["outcome"], "latency_ms": latency,
                    })
                    attempt = run.stage_attempts[stage][-1]
                    if attempt["outcome"] == "limit" and payload.get("reason") in results.LIMITS:
                        attempt["reason"] = payload["reason"]
                    if attempt["outcome"] == "reasoning_exhausted":
                        attempt["reason"] = "reasoning_exhausted"
                        chars = payload.get("reasoning_chars")
                        if type(chars) is int and chars > 0:
                            attempt["reasoning_chars"] = chars
                    if stage == "analyze":
                        for key in ("attempt", "timeout_seconds", "request_timeout_seconds"):
                            value = payload.get(key)
                            if type(value) in (int, float) and 0 < value < float("inf"):
                                attempt[key] = value
                    if stage == "rank":
                        entries, candidates = payload.get("entries"), payload.get("candidates")
                        if type(entries) is int and type(candidates) is int and 0 <= entries <= candidates:
                            attempt.update(entries=entries, candidates=candidates)
                        if payload.get("reason") == "partial_ranking":
                            attempt["reason"] = "partial_ranking"
                    if stage == "classify":
                        reason = payload.get("reason")
                        if "reason" in payload and (reason in (None, "cap_hit", "disproportionate", "truncated",
                                                             "malformed_json", "invalid_response", "timeout",
                                                             "provider_error", "input_limit", "oversized", "verbosity",
                                                             "workers_busy", "call_budget", "pacing_deadline")
                                                    or re.fullmatch(r"http_[1-5][0-9]{2}", str(reason))):
                            attempt["reason"] = reason
                        for key in ("prompt_chars", "prompt_tokens", "completion_tokens", "output_cap"):
                            value = payload.get(key)
                            attempt[key] = value if type(value) is int and value >= 0 else None
                        _check_attempt_label(attempt)
                    run.last_activity_at = time.time()
            elif event == "result":
                run.result_ready = True
            elif event == "error":
                run.worker_error = payload
                # The detail belongs in the (redacted, bounded) technical log; only a sanitized summary is published.
                self._log(run, f"worker error {str(payload.get('type', ''))[:80]}: {str(payload.get('message', ''))[:500]}")
            return
        self._log(run, line)
        stripped = line.strip()
        update = progress.parse_line(stripped)
        if update:
            self._apply(run, update)
        tokens = progress.TOKENS_LINE.search(stripped)
        if tokens:
            run.tokens_total += int(tokens.group(1))
            basis = "estimated_utf8_4" if stripped.endswith("basis estimated_utf8_4") else "provider"
            run.token_basis = basis if run.token_basis in ("none", basis) else "mixed"
            # A [tokens] line means a provider call ANSWERED. The unreachable-provider kill below counts CONSECUTIVE failures,
            # so a timeout that our own retry ladder then recovered from, or one that only ended one candidate, must not add
            # up across a healthy run: three such lines used to end a 79-minute scroll run at function 3 of 70.
            run.connection_errors = 0
        if progress.CANDIDATES_LINE.match(stripped):
            self._collect_candidates(run)
        memory = progress.MEMORY_LINE.match(stripped)
        if memory:
            run.memory = f"{memory.group(1).strip()}: peak RSS {memory.group(2)} MB"
            self._event(run, f"Memory {run.memory}", "info")
            self._persist(run)
            run.last_persist_at = time.time()
        m = progress.CAST_ERROR.match(stripped)
        if m:
            run.cast_error = m.group(2)[:400]
            self._event(run, "Transaction replay reported an error", "error")
        m = progress.COLLECT_ERROR.match(stripped)
        if m:
            run.collect_error = (m.group(1), m.group(2)[:300])
            self._event(run, "Transaction record could not be read over RPC", "error")
        if progress.EXPLORER_ERROR.match(stripped):
            run.explorer_error = stripped[:300]
            self._event(run, "Explorer lookup failed", "error")
        # During review the analyzer owns retries and terminal candidate outcomes.
        reviewing = run.stages[progress.STAGE_INDEX["analyze"]]["status"] == "active"
        if not reviewing and progress.CONNECTION_ERROR.match(stripped):
            run.connection_errors += 1
            if run.connection_errors >= progress.CONNECTION_ERROR_LIMIT and not run.fatal:
                run.fatal = dict(progress.PROVIDER_UNREACHABLE)
                self._event(run, run.fatal["message"], "error")
                self._spawn_kill(run)
        if progress.MODEL_ERROR.match(stripped):
            run.model_errors += 1
            if run.model_errors == 1:
                self._event(run, "A model request failed", "warn")
        now = time.time()
        self._flush_history_if_due(run, now)
        if now - run.last_persist_at >= settings.RUN_PERSIST_SECONDS:
            # Cheap and atomic, every few seconds: an out-of-memory kill leaves the stage it died in on disk.
            run.last_persist_at = now
            self._persist(run)
        for pattern, code, message, hint in progress.FATAL_PATTERNS:
            # Only provider exception lines count; the same words inside logged source code must not.
            if not reviewing and progress.MODEL_ERROR.match(stripped) and pattern.search(stripped) and not run.fatal:
                run.fatal = {"code": code, "message": message, "hint": hint}
                self._event(run, message, "error")
                self._spawn_kill(run)

    async def _supervise(self, run: Run, env: dict):
        # Share the supervisor's monotonic clock across the local worker process.
        # Reserve time for serializing the partial report and draining stdout.
        end = time.monotonic() + settings.RUN_TIMEOUT_SECONDS
        reserve = min(60.0, settings.RUN_TIMEOUT_SECONDS * 0.1)
        env["FAULTSEEKER_SEGMENT_DEADLINE"] = str(end - reserve)
        out_path = self._dir(run.id) / "result.raw.json"
        cmd = [sys.executable, "-u", "-m", settings.WORKER_MODULE, "--hash", run.txn_hash,
               "--chain", run.chain, "--model", run.model, "--out", str(out_path),
               "--carry-out", str(self._dir(run.id) / "candidates.jsonl"),
               "--work-dir", str(self._dir(run.id) / "scratch")]
        timed_out = False
        heartbeat = None
        try:
            if history.enabled():
                if not await self._publish(run, initial=True):
                    run.fatal = {"code": "history_unavailable", "message": "Could not claim this run in history.",
                                 "hint": "Check the history repository and try again."}
                    run.claim_failed = True
                    run.owner = ""
                    return
                run.last_history_push_at = time.time()
                heartbeat = asyncio.create_task(self._heartbeat(run))
                env["FAULTSEEKER_CHECKPOINT_ACK"] = "1"
            if run.resume_from:
                source = self._dir(run.resume_from) / "candidates.jsonl"
                if run.require_checkpoint and not source.is_file():
                    run.fatal = {"code": "checkpoint_unavailable", "message": "The verified checkpoint is missing.",
                                 "hint": "Restore the checkpoint before resuming."}
                    return
                if source.is_file():
                    cmd += ["--carry-in", str(source), "--carry-in-label", run.resume_from]
                    if heartbeat:
                        env["FAULTSEEKER_REQUIRE_CARRY"] = "1"
            if not self._stop_requested(run):               # cancelled / shutting down before spawn: never launch
                run.proc = await asyncio.create_subprocess_exec(
                    *cmd, cwd=str(settings.ROOT), env=env, stdout=asyncio.subprocess.PIPE,
                    stdin=asyncio.subprocess.PIPE if heartbeat else None,
                    stderr=asyncio.subprocess.STDOUT, start_new_session=True, limit=settings.MAX_LINE_BYTES)

                async def pump():
                    async for raw in run.proc.stdout:
                        line = raw.decode("utf-8", errors="replace")
                        self._handle_line(run, line)
                        if heartbeat and progress.CANDIDATES_LINE.match(line.strip()):
                            await self._flush_candidates(run)
                            if not run.candidates or run.candidates_pushed < len(run.candidates):
                                run.fatal = {"code": "checkpoint_failed", "message": "Candidate checkpoint failed.",
                                             "hint": "Check history access before resuming."}
                                await self._kill(run)
                                return
                            run.proc.stdin.write(b"ok\n")
                            await run.proc.stdin.drain()
                    await run.proc.wait()

                if self._stop_requested(run):               # the request arrived while the process was being spawned
                    await self._kill(run)
                else:
                    try:
                        await asyncio.wait_for(pump(), timeout=max(0, end - time.monotonic()))
                    except asyncio.TimeoutError:
                        timed_out = True
                        await self._kill(run)
        except asyncio.CancelledError:                      # the supervisor itself was cancelled (loop teardown)
            run.shutting_down = True
            try:
                await self._kill(run)
            except Exception:    # noqa: BLE001
                pass
            raise
        except Exception as exc:  # noqa: BLE001
            started = run.proc is not None
            run.worker_error = {"type": type(exc).__name__, "supervisor": True,
                                "message": ("Lost the worker's output stream." if started else "Could not start the analysis worker.")}
            try:
                self._log(run, f"worker supervision error {type(exc).__name__}: {exc}")
            except Exception:    # noqa: BLE001 - logging must never block finalization
                pass
            await self._kill(run)   # never leave a worker running once the run is finished
        finally:
            try:
                await self._drain(run)
            except BaseException:    # noqa: BLE001 - even a cancellation here must not skip finalization
                pass
            if heartbeat:
                heartbeat.cancel()
                await asyncio.gather(heartbeat, return_exceptions=True)
            await self._finish(run, timed_out)

    @staticmethod
    async def _drain(run: Run):
        """After a kill the output pipe may still hold unread data; reading it to EOF lets asyncio close the transport."""
        if run.proc is None or run.proc.stdout is None:
            return
        try:
            await asyncio.wait_for(run.proc.stdout.read(), timeout=2)
        except Exception:    # noqa: BLE001 - best effort; the process is already dead
            pass

    def _collect_candidates(self, run: Run):
        """Keep the run's finished candidates in the record and push them off the box as they land.

        One candidate is the shortest thing that can be lost to a container restart, so the push follows each one rather
        than the five-minute record flush."""
        text, records = self._candidate_record_text(run)
        if not records:
            return
        run.candidates = self._compact(records)
        if len(records) > run.candidates_pushed and history.enabled():
            self._spawn_candidates_push(run)

    @staticmethod
    def _compact(records):
        return [{"identities": r.get("identities"), "ok": r.get("ok"), "reason": r.get("reason"),
                           **{k: r[k] for k in ("failed_attempts", "failed_tokens", "model", "run_id",
                                               "token_basis", "stop_reason", "token_limit", "wall_limit_seconds", "elapsed_seconds",
                                               "unconfirmed_reserve", "empty_verdict", "evidence_gaps") if k in r},
                           "tokens": r.get("tokens"), "finished_at": r.get("finished_at")} for r in records]

    def _candidate_record_text(self, run: Run):
        """The record file as it stands now: (text to push, parsed records)."""
        path = self._dir(run.id) / "candidates.jsonl"
        try:
            lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        except OSError:
            return "", []
        records = []
        for line in lines:
            try:
                records.append(json.loads(line))
            except ValueError:
                continue
        return ("\n".join(lines) + "\n" if lines else ""), records

    def _spawn_candidates_push(self, run: Run):
        """Push the candidate record off the box, one push at a time.

        The push is fire-and-forget and was never retried, so a push that failed - or was still in flight when the run
        ended - left the record one line short: run 3e37e2babde844f3 counted 52 recorded candidates and its history file
        held 51. Overlapping pushes also fight over the same file sha, so one of them loses. A spawn while a push is
        running now asks for one more push of the newest file instead of racing it, and finalization awaits the last
        push (see _flush_candidates)."""
        if not history.enabled():
            return
        task = run.candidates_push_task
        if task is not None and not task.done():
            run.candidates_push_pending = True
            return

        async def push():
            try:
                while True:
                    run.candidates_push_pending = False
                    text, records = self._candidate_record_text(run)
                    if text:
                        try:
                            pushed = await asyncio.to_thread(history.push_candidates, run.id, text)
                            if pushed:
                                run.candidates_pushed = max(run.candidates_pushed, len(records))
                            else:
                                log.warning("candidate record push for run %s did not land; it is retried on the next candidate", run.id)
                        except Exception as exc:          # noqa: BLE001 - best effort only
                            log.warning("candidate record push failed for run %s: %s", run.id, exc)
                    if not run.candidates_push_pending:
                        return
            finally:
                run.candidates_push_task = None

        run.candidates_push_task = asyncio.get_running_loop().create_task(push())
        self._tasks.add(run.candidates_push_task)

    async def _flush_candidates(self, run: Run):
        """The last candidate is the one a fire-and-forget push loses, so finalization waits for the record to land.

        A run whose record is one line short is a run whose next resume either redoes an item or drops one."""
        if not history.enabled():
            return
        task = run.candidates_push_task
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=20)
            except Exception:                            # noqa: BLE001 - a slow push must not hold the run open
                if not task.done():
                    return
        text, records = self._candidate_record_text(run)
        if not text or len(records) <= run.candidates_pushed:
            return
        try:
            landed = await asyncio.wait_for(asyncio.to_thread(history.push_candidates, run.id, text), timeout=20)
        except Exception as exc:                          # noqa: BLE001
            landed = False
            log.warning("final candidate record push failed for run %s: %s", run.id, exc)
        if landed:
            run.candidates_pushed = max(run.candidates_pushed, len(records))
        else:
            self._event(run, f"The candidate record did not reach the history repository ({len(records)} candidates); "
                             f"a resume will read the copy that did.", "warn")

    def _flush_history_if_due(self, run, now):
        # Reserve the interval before scheduling. A burst of stdout and the timer can coincide.
        if (run.state == "running" and history.enabled() and not run.claim_failed
                and now - run.last_history_push_at >= settings.HISTORY_FLUSH_SECONDS
                and run.id not in self._history_tasks):
            run.last_history_push_at = now
            self._spawn_history_push(run)

    def _spawn_history_push(self, run: Run):
        """Queue a snapshot. Only the terminal caller may publish after the state changes."""
        if not history.enabled():
            return
        final = run.state in FINAL_STATES
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def push():
            try:
                for delay in ((0, 1, 3) if final and run.owner else (0,)):
                    if delay:
                        await asyncio.sleep(delay)
                    if await self._publish(run, final=final):
                        break
                else:
                    if not final and run.owner and run.state == "running":
                        # A missed renewal is retried on the next heartbeat. A full flush interval can outlast the lease.
                        run.last_history_push_at = time.time() - max(0, settings.HISTORY_FLUSH_SECONDS - HEARTBEAT_SECONDS)
            finally:
                if final or run.state == "running":
                    self._history_tasks.discard(run.id)

        self._history_tasks.add(run.id)
        task = loop.create_task(push())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _publish(self, run, initial=False, final=False):
        async with run.publish_lock:
            if not final and run.state != "running":
                return False
            doc = json.loads(json.dumps(history.document(run)))
            until = time.time() + LEASE_SECONDS if run.state == "running" else 0
            doc["lease_until"] = until
            doc["cancel_requested"] = run.cancel_requested
            if run.state == "completed":
                doc["report"] = self.result(run.id)
            try:
                if not run.owner:
                    # Directly supervised runs predate the claim protocol.
                    return await asyncio.to_thread(history.push, doc, run.id)
                if await asyncio.to_thread(history.push, doc, run.id, expected_sha="" if initial else None, owned=True):
                    run.lease_until = until
                    return True
            except Exception:
                log.exception("History write failed for %s", run.id)
            return False

    async def _heartbeat(self, run):
        while True:
            await asyncio.sleep(min(HEARTBEAT_SECONDS, max(1, settings.HISTORY_FLUSH_SECONDS)))
            now = time.time()
            if now + HEARTBEAT_SECONDS >= run.lease_until:
                run.lease_lost = True
                run.shutting_down = True
                await self._kill(run)
                return
            self._flush_history_if_due(run, now)

    async def _finish(self, run: Run, timed_out: bool):
        """Always ends with a terminal state and releases admission, whatever goes wrong while finalizing."""
        run.finished_at = time.time()
        try:
            if run.resume_from and not run.candidates:
                # Inherited rows produce no stdout marker if there is no new work.
                _, records = self._candidate_record_text(run)
                if records:
                    run.candidates = self._compact(records)
            self._decide(run, timed_out)
        except Exception as exc:  # noqa: BLE001
            self._finalization_failed(run, exc)
        finally:
            if run.state == "interrupted":
                run.stop_reason = "owner_lease_expired" if run.lease_lost else "server_restart"
                run.summary = dict(run.summary or {}, stop_reason=run.stop_reason)
                run.continue_after_restart = not run.cancel_requested and self._recoverable(run.meta())
            elif run.summary:
                run.stop_reason = run.summary.get("stop_reason")
            run.lease_until = 0
            self._history_tasks.add(run.id)
            self.active.pop(run.id, None)
            self._persist(run)
            try:
                await self._flush_candidates(run)   # the candidate record must be complete before this container can go
            except Exception as exc:  # noqa: BLE001 - finalization never fails on the record
                log.warning("final candidate record flush failed for run %s: %s", run.id, exc)
            try:
                if history.enabled() and not run.claim_failed:
                    final = self._spawn_history_push(run)
                    if final is not None:
                        await final
            finally:
                self._history_tasks.discard(run.id)

    def _decide(self, run: Run, timed_out: bool):
        rc = run.proc.returncode if run.proc else None
        if run.shutting_down:
            run.state = "interrupted"
            run.error = {"code": "interrupted",
                         "message": ("Run ownership could not be renewed in history, so the run was stopped." if run.lease_lost
                                     else "The server restarted while this run was in progress."),
                         "hint": "Check the archive for a continuation."}
        elif run.cancel_requested:
            run.state = "cancelled"
        elif timed_out:
            run.state = "failed"
            run.error = {"code": "timeout", "message": "The analysis exceeded the time limit and was stopped.",
                         "hint": "Try a smaller transaction or raise FAULTSEEKER_RUN_TIMEOUT."}
        elif run.fatal:
            run.state, run.error = "failed", run.fatal
        elif rc == 0 and run.result_ready:
            raw = self.result(run.id, raw=True)
            if raw is None:
                run.state = "failed"
                run.error = {"code": "result_missing", "message": "The analysis finished but its result could not be read.",
                             "hint": "Check the technical logs and run again."}
            elif str(raw.get("ranking_problem", "")).startswith("partial_ranking:"):
                # A diagnostic unranked result is not a successful ranking.
                run.state, run.error = "failed", self._partial_ranking_error()
            else:
                try:
                    normalized = results.normalize(raw, model_errors=run.model_errors, requested=run.only_candidates)
                    ranked = [r for r in normalized["ranking"] if not r.get("unranked")]
                    top = ranked[0]["function"] if len(ranked) > 1 else None
                    summary = {"findings": len(normalized["ranking"]), "top_function": top,
                               "warnings": len(normalized["warnings"]), "duration": normalized.get("duration")}
                    summary.update(ranked_count=len(ranked), unranked_count=len(normalized["ranking"]) - len(ranked)
                                   + len(normalized["candidates"]))
                    for key in ("report_status", "ranking_status", "pause_reason", "provider_issue"):
                        if key in normalized:
                            summary[key] = normalized[key]
                    if raw.get("run_stop_reason") == "run_token_budget":
                        summary.update(stop_reason="run_token_budget", stopped_at="rank", remaining_candidates=0)
                    for key in ("run_token_limit", "run_unconfirmed_reserve"):
                        if type(raw.get(key)) is int:
                            summary[key] = raw[key]
                    accounting = normalized.get("candidate_accounting")
                    if accounting:
                        failures = [i for i in accounting["items"] if i["disposition"] == "failed"]
                        summary.update(analyzed=accounting["analyzed"], failed_count=accounting["failed"],
                                       failures=failures)
                    coverage = normalized.get("coverage") or {}
                    if coverage:
                        if coverage.get("request_scope"):
                            summary["request_scope"] = coverage["request_scope"]
                        summary.update(pending_count=coverage.get("pending_count", 0),
                                       candidate_count=coverage["candidates"],
                                       incomplete_count=coverage["failed_count"],
                                       blocked_count=coverage["blocked_count"])
                    limits = coverage.get("limit_stops") or {}
                    if limits and accounting:
                        failures = [i for i in failures if not i.get("stop_reason")]
                        summary.update(limit_stops=limits, failed_count=len(failures), failures=failures)
                    resume_at = coverage.get("resume_at")
                    if coverage.get("stop_reason") and summary.get("stopped_at") != "rank":
                        summary.update({k: coverage[k] for k in ("stop_reason", "stopped_at", "remaining_candidates")})
                    if resume_at:
                        summary.update(paused=True, resume_at=resume_at, resume_from=run.id)
                    self._write_result(run, normalized)
                except Exception as exc:  # noqa: BLE001
                    raise ResultProcessingError(f"{type(exc).__name__}: {exc}") from exc
                # Everything fallible is done: only now does the run become 'completed'.
                run.state = "completed"
                for stage in run.stages:
                    stage["status"] = "done"
                run.summary = summary
                outcome = summary["report_status"]
                if outcome == "paused":
                    self._set_stage(run, "analyze", "paused")
                    title = "Analysis paused"
                    description = f"{summary['pause_reason']}. Pending candidates: {summary['pending_count']}."
                elif outcome == "stopped":
                    self._set_stage(run, "report", "limited")
                    title, description = "Ranking stopped", "Final ranking reached the run token limit."
                elif outcome == "limited":
                    self._set_stage(run, "report", "limited")
                    if coverage.get("limited"):
                        self._set_stage(run, "analyze", "limited")
                    title = "Report ready with limitations"
                    description = (f"{coverage['analyzed']} of {coverage['candidates']} candidates analyzed."
                                   if coverage else "Coverage unavailable.")
                elif outcome == "no_candidates":
                    self._set_stage(run, "analyze", "skipped")
                    title, description = "No candidates", "No functions were analyzed."
                elif outcome == "unknown":
                    title, description = "Report ready", "Coverage unavailable."
                else:
                    title, description = "Report ready", "The analysis finished."
                run.current = {"title": title, "description": description}
                self._event(run, title + " · " + description, "success" if outcome == "complete" else "warn")
        else:
            run.state, run.error = "failed", self._classify_failure(run, rc)
        if run.state in ("failed", "cancelled", "interrupted"):
            if (run.error or {}).get("code") == "partial_ranking":
                self._set_stage(run, "rank", "failed")
            # A complete outage still has individual reasons even without a report.
            outcomes = {identity: row for row in run.candidates for identity in row["identities"]}
            if outcomes:
                failures = [{"identity": identity, "reason": run.redactor.clean(row["reason"] or "")}
                            for identity, row in outcomes.items() if not row["ok"] and row.get("stop_reason") not in results.LIMITS]
                limits = {i: row["stop_reason"] for i, row in outcomes.items() if row.get("stop_reason") in results.LIMITS}
                run.summary = {"failed_count": len(failures), "failures": failures, "limit_stops": limits,
                               "analyzed": sum(bool(row["ok"]) for row in outcomes.values())}
            reason = (run.error or {}).get("code")
            if reason in results.LIMITS:
                stage = next((s["id"] for s in run.stages if s["status"] == "active"), "analysis")
                run.summary = dict(run.summary or {}, stop_reason=reason, stopped_at=stage)
            self._settle(run)
            if reason in results.LIMITS:
                run.current["title"] = f"Stopped at {reason}"
        # A single attempt may cover several identities. Charge it only once, in its original run.
        costs = [{"identities": row["identities"], "tokens": row["failed_tokens"]}
                 for row in run.candidates if row.get("run_id", run.id) == run.id and "failed_tokens" in row
                 and (not row["ok"] or row.get("failed_attempts"))]
        if costs:
            run.summary = dict(run.summary or {}, failed_candidate_costs=costs)

    def _settle(self, run: Run):
        """The ONE place a terminal non-success state is made consistent: no stage stays 'active', the headline text no longer says the
        pipeline is starting, and a terminal event is recorded. Stages that completed stay 'done'."""
        stage_status = {"failed": "failed", "cancelled": "cancelled", "interrupted": "interrupted"}[run.state]
        for stage in run.stages:
            if stage["status"] == "active":
                stage["status"] = stage_status
        if run.state == "failed":
            run.current = {"title": "Analysis failed", "description": run.error["message"]}
            self._event(run, run.error["message"], "error")
        elif run.state == "interrupted":
            run.current = {"title": "Run interrupted", "description": run.error["message"]}
            self._event(run, "Run interrupted", "warn")
        else:
            run.current = {"title": "Run cancelled", "description": "The analysis was stopped before it finished."}
            self._event(run, "Run cancelled", "warn")

    def _write_result(self, run: Run, normalized: dict):
        """Atomic: result.json either exists complete or not at all."""
        final = self._dir(run.id) / "result.json"
        tmp = self._dir(run.id) / "result.json.tmp"
        try:
            tmp.write_text(json.dumps(normalized), encoding="utf-8")
            os.replace(tmp, final)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    def _finalization_failed(self, run: Run, exc: Exception):
        """Plain assignments only: this must not be able to fail, or the run would be stranded."""
        log.error("finalizing run %s failed: %s: %s", run.id, type(exc).__name__, exc)
        if run.state in FINAL_STATES:
            return                                           # the outcome was already decided; keep it
        detail = self._safe_type(type(exc.__cause__ or exc).__name__)       # the type only; the text is in the server log above
        if isinstance(exc, ResultProcessingError):
            code, message = "result_processing_failed", f"The analysis finished but its result could not be processed ({detail})."
        else:
            code, message = "finalization_failed", f"The run could not be finalized ({detail})."
        run.state = "failed"
        run.error = {"code": code, "message": message, "hint": "Check the technical logs and run again."}
        run.current = {"title": "Analysis failed", "description": message}
        for stage in run.stages:
            if stage["status"] == "active":
                stage["status"] = "failed"

    def _persist(self, run: Run):
        """Best effort, each file on its own: a full disk must not undo the terminal state held in memory."""
        try:
            self._write_meta(run)
        except Exception as exc:  # noqa: BLE001
            log.error("could not store metadata of run %s: %s", run.id, exc)
        try:
            (self._dir(run.id) / "events.jsonl").write_text("\n".join(json.dumps(e) for e in run.events), encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            log.error("could not store events of run %s: %s", run.id, exc)

    @staticmethod
    def _safe_type(value) -> str:
        """An exception class name that is safe to publish; anything else is replaced."""
        text = str(value or "")
        return text if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,60}", text) else "unexpected error"

    @staticmethod
    def _partial_ranking_error():
        return {"code": "partial_ranking", "stage": "rank",
                "message": "The ranking omitted analyzed candidates after a second request.",
                "hint": "Check the ranking attempt counts and retry with a working ranker."}

    def _classify_failure(self, run: Run, rc) -> dict:
        err = run.worker_error or {}
        message = err.get("message", "")
        if err.get("type") == "PartialRanking":
            return self._partial_ranking_error()
        if err.get("type") in ("ApplicationLimit", "ProviderFailure") and message.startswith("run_token_budget:"):
            return {"code": "run_token_budget", "message": run.redactor.clean(message),
                    "hint": "Review token usage before starting another run."}
        if err.get("type") == "ClassifyProvidersDegraded":
            return {"code": "all_providers_degraded", "stage": "classify",
                    "message": run.redactor.clean(message) or "All configured classify providers failed.",
                    "hint": "Retry when a classify provider recovers or configure a working fallback."}
        if err.get("type") == "AllProvidersDegraded":
            return {"code": "all_providers_degraded",
                    "message": run.redactor.clean(message) or "All configured analysis providers are degraded.",
                    "hint": "Resume when a provider recovers or configure another analysis model."}
        if err.get("type") == "ProviderConfigError":
            return {"code": "provider_not_configured", "message": message,
                    "hint": "The operator needs to set the environment variables named above, then run again."}
        if run.collect_error and not run.explorer_error and ("Stage 1" in message or not message):
            kind, detail = run.collect_error
            hints = {
                "not_successful": "Only successful, mined transactions can be analyzed. Check the hash and the network.",
                "not_found": "The RPC node does not know this hash. Check the network selection and that the RPC endpoint is for the same chain.",
                "rejected": "The RPC endpoint refused the request. Check its URL and key, or use another endpoint.",
                "history_unavailable": "This endpoint does not keep history that far back (pruned or non-archive node). Provide an "
                                       "archive-capable RPC under “RPC connection”, then run again.",
                "wrong_chain": "The RPC endpoint is for a different network than the one selected. Use an endpoint for the selected "
                               "network, or select the network the endpoint serves.",
                "unknown_chain": "This network has no registered chain ID, so the RPC endpoint cannot be verified. Choose a supported network.",
            }
            code = {"not_successful": "tx_not_successful", "not_found": "tx_not_found",
                    "history_unavailable": "rpc_history_unavailable", "wrong_chain": "rpc_wrong_chain"}.get(kind, "rpc_failed")
            hint = hints.get(kind, "Check the RPC connection (URL, key, rate limits) and run again.")
            if kind in ("unreachable", "rejected") and run.rpc_mode == "server":
                # The run used the SERVER's endpoint: that is the operator's configuration, not the user's mistake.
                hint = ("The server's own RPC endpoint for this network did not work. Provide your own archive-capable RPC under "
                        "“RPC connection”, or ask the operator to set FAULTSEEKER_DEFAULT_RPC_" + chain_env(run.chain) + " to an archive endpoint.")
            return {"code": code, "message": detail, "hint": hint}
        if run.cast_error and ("Stage 1" in message or not message or "Forensics" in message):
            detail = run.cast_error
            hint = ("Replaying older transactions needs an archive-capable RPC. Provide one under "
                    "“RPC connection”, then run again.")
            return {"code": "rpc_failed", "message": f"Transaction replay failed: {detail}", "hint": hint}
        if run.explorer_error and "Stage 1" in message:
            return {"code": "explorer_unavailable", "message": run.explorer_error,
                    "hint": "The explorer page could not be read. Confirm the hash is on the selected network and that "
                            "it succeeded; if the server is being blocked, set FAULTSEEKER_HTTP_PROXY."}
        if "Stage 1" in message:
            return {"code": "no_forensics", "message": "Transaction data could not be collected.",
                    "hint": "Check the network selection and RPC connection, and that the transaction succeeded."}
        if err.get("type") == "ProviderFailure":
            return {"code": "provider_failed", "message": message,
                    "hint": "The model provider failed or returned an empty answer. Check its availability, quota and key, then run again."}
        if err.get("type") == "FunctionAnalysisIncomplete" or "Stage 2 (Function Analysis) incomplete" in message:
            if "InputLimitExceeded" in message or "input budget" in message:
                return {"code": "analysis_incomplete", "message": message,
                        "hint": "At least one request did not fit this model's input budget. That is an application limit, not a provider "
                                "outage. Use a model with a larger documented context window, or, if the configured limit is wrong, set "
                                "FAULTSEEKER_CONTEXT_TOKENS_<MODEL> (see GUIDE.md, Input budgets), then run again."}
            return {"code": "analysis_incomplete", "message": message,
                    "hint": "Some functions could not be analyzed, usually a model or provider problem. Check the provider "
                            "key, quota and availability, then run again."}
        if err.get("supervisor"):                      # our own fixed text, no exception text in it
            return {"code": "pipeline_error", "message": message, "hint": "See the technical logs for the full trace."}
        if err.get("type") == "ForensicsModelError":
            return {"code": "forensics_model_failed",
                    "message": "Transaction forensics could not use a model reply, so the analysis stopped instead of guessing.",
                    "hint": "The model answered in a form the pipeline cannot read. See the technical logs, then run again or try another model."}
        if err.get("type") == "InputLimitExceeded":
            return {"code": "input_too_large",
                    "message": "A model request did not fit this model's input budget, so the analysis stopped instead of sending a cut request.",
                    "hint": "This is an application limit, not a provider outage. Use a model with a larger documented context window or, if "
                            "the configured limit is wrong, set FAULTSEEKER_CONTEXT_TOKENS_<MODEL> (see GUIDE.md, Input budgets). "
                            "The technical logs show which request was too large."}
        if message or err.get("type"):
            # Generic worker error: only the exception type (made safe) is published; the raw text stays in the technical log.
            return {"code": "pipeline_error",
                    "message": f"The analysis stopped because of an internal error ({self._safe_type(err.get('type'))}).",
                    "hint": "See the technical logs for the full trace."}
        return {"code": "worker_crashed",
                "message": f"The analysis worker stopped unexpectedly (exit code {rc}).",
                "hint": "See the technical logs, then run again."}

    # -- views -------------------------------------------------------------------------------------
    def view(self, run: Run, after_event: int = 0, after_log: int = 0) -> dict:
        events = [e for e in run.events if e["seq"] > after_event]
        start = max(after_log - run.log_offset, 0)
        logs = run.logs[start:]
        return {"run": run.meta(), "server_time": time.time(), "events": events,
                "event_cursor": run.events[-1]["seq"] if run.events else 0,
                "logs": logs, "log_cursor": run.log_offset + len(run.logs)}
