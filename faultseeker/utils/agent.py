import abc
import math
import re
import ast
from contextlib import contextmanager
from contextvars import ContextVar
import json
from types import SimpleNamespace
from typing import NamedTuple, Dict, List, Any, Union
import threading
from collections import deque
import traceback
from ollama import Client as OllamaClient, chat
from openai import OpenAI
import os
from faultseeker.prompts.answer_first import OBJECT_FIRST, ARRAY_FIRST, ADEQUACY_FIRST
from faultseeker.utils.usage_report import UsageReport
from faultseeker.utils.report_state import describe_failure
from faultseeker.utils.provider_io import ProviderBusy, bounded_call
from faultseeker.budget import BudgetExceeded, InputBudget, Part, fit_parts
from faultseeker.providers import ProviderConfigError, ResolvedModel, load_registry
from time import monotonic, sleep
from datetime import datetime



PROVIDER_ERROR_TEXT = "An error occurred."      # what _send_message returns when the provider call itself failed


# Tokens charged by this process so far. The per-candidate persistence needs to know what one candidate cost, and the
# provider only tells us per call.
_TOKENS_SPENT = 0
# Hidden reasoning and the visible answer share a single completion allowance.
STRUCTURED_FLOOR = 4096
_STRUCTURED = ContextVar("structured_reply", default=False)


@contextmanager
def _structured_request():
    token = _STRUCTURED.set(True)
    try:
        yield
    finally:
        _STRUCTURED.reset(token)


_CLASSIFY_METRICS = ContextVar("classify_metrics", default=None)


def tokens_spent() -> int:
    """Total tokens every provider call in this process has been charged for."""
    return _TOKENS_SPENT


_CALL = ContextVar("logical_provider_call", default=None)


def _positive_limit(name, default):
    try:
        value = int(os.getenv(name, default))
    except ValueError:
        return default
    return value if value > 0 else default


_SPENDING = ContextVar("token_limits", default=())


class TokenLedger:
    """Reserve before sending. Settle every answered request against measured or estimated usage."""

    def __init__(self, scope, limit):
        self.scope = scope
        self.limit = limit
        self.start = tokens_spent()
        self.reserved = 0
        self.blocked = False
        self.bases = set()
        self.last_provider_issue = None
        self.usage_report = UsageReport() if scope == "run" else None

    @property
    def basis(self):
        return "mixed" if len(self.bases) > 1 else next(iter(self.bases), "none")

    def check(self, cost=0):
        used = tokens_spent() - self.start + self.reserved
        if self.blocked or used >= self.limit or used + cost > self.limit:
            self.blocked = True
            reason = self.scope + "_token_budget"
            raise ApplicationLimit(reason, f"{reason}: {used} charged or reserved, "
                                  f"{cost} requested, limit {self.limit}")

    def remaining(self):
        """Tokens still spendable under this ledger, never negative."""
        return max(0, self.limit - (tokens_spent() - self.start + self.reserved))


def run_budget_reserve():
    """Tokens the analysis must leave unspent so the stage after it (ranking) can still run.

    A run that stops on the token budget while candidates are still going leaves nothing for the ranking step, and the
    report then reads "Stopped at run_token_budget" with its findings unranked. The reserve makes the candidate phase end
    early instead, cleanly, and the coverage line names each candidate it cost.
    """
    raw = os.getenv("FAULTSEEKER_RUN_RESERVE_TOKENS", "").strip()
    try:
        value = int(raw) if raw else 0
    except ValueError:
        return 0
    return value if value > 0 else 0


def current_ledger(scope):
    return next((ledger for ledger in _SPENDING.get() if ledger.scope == scope), None)


@contextmanager
def token_budget(scope="run"):
    # The pipeline covers collection through ranking. A standalone review
    # inherits that ledger or creates one when called directly.
    ledger = current_ledger(scope)
    if ledger is not None:
        yield ledger
        return
    # The observed 26 calls cost 343,252 tokens. One more large call
    # (27,689 in + 15,136 out) brings that to 386,077, leaving 13,923 at 400k.
    limit = _positive_limit(f"FAULTSEEKER_{scope.upper()}_TOKENS",
                            12000000 if scope == "run" else 400000)
    if scope == "candidate":
        # A candidate may spend only what the run has beyond the ranking reserve, so it can never dip into the share
        # that keeps the ranking step alive. Gating the candidate's START on that number was not enough: run
        # 44390043a1 started its third candidate with 105k left and then crossed the run cap from inside it.
        run_ledger = current_ledger("run")
        reserve = run_budget_reserve()
        if reserve and run_ledger is not None and getattr(run_ledger, "reserve_cap", None) is not None:
            reserve = min(reserve, run_ledger.reserve_cap)
        if run_ledger is not None and reserve:
            spare = run_ledger.remaining() - reserve
            limit = min(limit, max(0, spare))
    ledger = TokenLedger(scope, limit)
    token = _SPENDING.set((*_SPENDING.get(), ledger))
    try:
        yield ledger
    finally:
        _SPENDING.reset(token)


def check_token_limits(cost=0):
    for ledger in _SPENDING.get():
        ledger.check(cost)


def _output_allowance(client):
    """Use the actual request ceiling, including for unregistered transports."""
    params = getattr(getattr(client, "resolved", None), "extra_params", {})
    configured = params.get("max_completion_tokens", params.get("max_tokens"))
    limit = configured or getattr(client.budget, "output_reserve_tokens", STRUCTURED_FLOOR)
    return max(STRUCTURED_FLOOR, limit) if _STRUCTURED.get() else limit


class _CallBudget:
    """One ledger across structured re-asks, transport retries and lane switches."""

    def __init__(self):
        self.max_attempts = _positive_limit("FAULTSEEKER_CALL_MAX_ATTEMPTS", 10)
        self.max_tokens = _positive_limit("FAULTSEEKER_CALL_MAX_TOKENS", 524288)
        self.attempts = self.tokens = self.reserved = 0
        self.last_reserved = self.last_tokens = 0
        self.unconfirmed = 0
        self.statuses = []

    def reserve(self, client):
        # Count UTF-8 bytes plus framing rather than relying on a typical
        # chars/token ratio. Estimate actual input separately from the output ceiling.
        messages = client._truncate_history(client.memory) if client.budget else client.memory
        prompt = sum(len(m["content"].encode("utf-8")) + 16 for m in messages)
        sent = client._drop_empty_system(client._truncate_history(client.memory)) if isinstance(client, GPTAgent) else messages
        self.prompt_estimate = sum(math.ceil(len(m["content"].encode("utf-8")) / 4) + 4 for m in sent)
        output = (_output_allowance(client) if _SPENDING.get() or _STRUCTURED.get() else
                  getattr(client.budget, "output_reserve_tokens", 32768))
        metrics = _CLASSIFY_METRICS.get()
        if metrics is not None:
            output = metrics["output_cap"]
        cost = prompt + output
        if self.attempts >= self.max_attempts or self.tokens + self.reserved + cost > self.max_tokens:
            raise ProviderFailure("call_budget", "Logical provider call exhausted its attempt or token allowance")
        check_token_limits(cost)
        for ledger in _SPENDING.get():
            ledger.reserved += cost
        # Some adapters report a receipt just before dispatch within a candidate attempt.
        self.prepaid = _RECEIPT_REPORTED.get()
        _RECEIPT_REPORTED.set(False)
        self.attempts += 1
        self.last_tokens = 0
        self.last_reserved = cost
        self.reserved += cost

    def settle(self, total):
        self.tokens += total
        self.last_tokens = total
        for ledger in _SPENDING.get():
            ledger.reserved -= self.last_reserved
        self.reserved -= self.last_reserved
        self.last_reserved = 0

    def report(self, reason):
        failed = self.attempts - int(reason is None)
        if (failed > 0 or reason == "call_budget") and os.getenv("FAULTSEEKER_ISOLATED_RUN") == "1":
            from faultseeker.server.worker import emit
            emit(dict(event="call_spend", stage=_ATTEMPT_STAGE.get(), attempts=self.attempts,
                      failed_attempts=failed, failed_tokens=self.tokens - (0 if reason else self.last_tokens),
                      unconfirmed_reserve=self.unconfirmed,
                      http_statuses=self.statuses, reason=reason))


@contextmanager
def logical_call():
    if _CALL.get() is not None:
        yield
        return
    budget = _CallBudget()
    token = _CALL.set(budget)
    reason = None
    try:
        yield
    except BaseException as exc:
        reason = getattr(exc, "kind", "failed")
        raise
    finally:
        _CALL.reset(token)
        budget.report(reason)


class _ChatReply(NamedTuple):
    response: object
    text: object
    finish: object
    cap: object
    reasoning_chars: int = 0
    reasoning_bytes: int = 0


_RECEIPT_REPORTED = ContextVar("candidate_receipt_reported", default=False)


def _report_usage(completion, label="", reply=None):
    """Prefer receipts. Estimate only real replies without a receipt."""
    usage = getattr(completion, "usage", None)
    prompt = getattr(usage, "prompt_tokens", None)
    output = getattr(usage, "completion_tokens", None)
    total = getattr(usage, "total_tokens", None)
    metrics = _CLASSIFY_METRICS.get()
    if metrics is not None:
        metrics.update(prompt_tokens=prompt, completion_tokens=output)
    call = _CALL.get()
    basis = "provider"
    if usage is None:
        if reply is None or call is None or call.prepaid:
            return
        basis = "estimated_utf8_4"
        prompt = call.prompt_estimate
        visible = reply.text if isinstance(reply.text, str) else ""
        output = math.ceil((len(visible.encode("utf-8")) + (reply.reasoning_bytes or reply.reasoning_chars)) / 4)
    elif total is None and prompt is None and output is None:
        return
    elif call is None and _CANDIDATE_SLOW_LIMIT.get() is not None:
        _RECEIPT_REPORTED.set(True)
    if total is None:
        total = (prompt or 0) + (output or 0)
    global _TOKENS_SPENT
    charged = int(total)
    _TOKENS_SPENT += charged
    for ledger in _SPENDING.get():
        ledger.bases.add(basis)
        ledger.last_provider_issue = None
        if ledger.usage_report is not None:
            ledger.usage_report.receipt(prompt, output, charged, basis != "provider")
    if call is not None:
        call.settle(charged)
    step = f"{label} " if label else ""
    suffix = "" if basis == "provider" else f", basis {basis}"
    print(f"      [tokens] {step}prompt {prompt or 0}, completion {output or 0}, total {charged}{suffix}", flush=True)


# --- per-candidate transcript -------------------------------------------------------------------------------------
# A false negative is undiagnosable without the words that produced it: the verdict and the token count are not enough
# to say whether the prompt was wrong or the model could not do it. Each candidate records a bounded window of its own
# prompts and replies; the bound is per candidate, so a run's record cannot grow without limit.
_TRANSCRIPT_LIMIT_ENTRIES = 12
_TRANSCRIPT_MAX_CHARS = 1500
_transcript = ContextVar("faultseeker_transcript", default=None)


def begin_transcript():
    """Start recording this candidate's prompts and replies (bounded ring: the LAST exchanges are the ones kept)."""
    _transcript.set(deque(maxlen=_TRANSCRIPT_LIMIT_ENTRIES))


def transcript():
    """The recorded window for the current candidate, or [] when nothing was started."""
    return list(_transcript.get() or [])


def end_transcript():
    _transcript.set(None)


def _record_transcript(role, text):
    entries = _transcript.get()
    if entries is None:
        return
    body = str(text or "")
    if len(body) > _TRANSCRIPT_MAX_CHARS:
        body = body[:_TRANSCRIPT_MAX_CHARS] + f"...[{len(body) - _TRANSCRIPT_MAX_CHARS} chars cut]"
    entries.append({"role": role, "text": body})



class ModelResponseError(ValueError):
    """The model's reply is unusable under the JSON contract (provider failure, not JSON, or the wrong JSON shape).

    The message describes the problem and never quotes the reply, so nothing the model echoed can leak through it."""


class ProviderFailure(ModelResponseError):
    """The provider call failed, or answered without usable text (null, empty or non-text content). This is a provider
    failure, never a model answer: it can not be read as "yes", "not adequate" or any other reply.

    kind: call_failed | null_content | empty_content | non_text_content | deadline | output_limit | truncated | reasoning_exhausted | runaway_output. The message never quotes the provider's reply."""

    def __init__(self, kind: str, message: str, *, status=None, retry_after=None, content_failure=False, provider_issue=None):
        super().__init__(message)
        self.kind = kind
        self.status = status
        self.retry_after = retry_after
        self.content_failure = content_failure
        self.provider_issue = provider_issue


class ApplicationLimit(ProviderFailure):
    """Distinct local outcome, compatible with callers catching the historical base type."""


class ReasoningExhausted(ProviderFailure):
    def __init__(self, chars):
        super().__init__("reasoning_exhausted", "Completion ended during reasoning before any answer")
        self.reasoning_chars = chars


class InputLimitExceeded(ProviderFailure):
    """The request does not fit the model's input budget and was NOT sent (never silently cut).

    A ProviderFailure subclass on purpose: every caller already treats those as terminal and fail-closed (no retry of the same oversized
    request). kind is always 'input_limit'. The message gives sizes only and never quotes the prompt. `detail` carries the numbers
    (estimated tokens, limits, the budget's sources) for logs and reports; the cause is an application budget, not a provider outage."""

    def __init__(self, message: str, detail: dict = None):
        super().__init__("input_limit", message)
        self.detail = detail or {}


# Pauses before each re-ask when the provider answered 200 but with unusable content (null / empty / non-text).
CONTENT_RETRY_DELAYS = (1.0, 3.0, 8.0)
# Pauses before each re-send of a request that RAISED for a transient reason (timeout, connection error, HTTP 408/409/425/429/5xx).
# Permanent errors (400, 401, 403, 404, 422, ...) are never retried. Single-request operations (query_json_once) are never retried here.
TRANSIENT_RETRY_DELAYS = (2.0, 6.0, 15.0)
# A per-minute request cap is not a hiccup: 15 seconds of retrying cannot outlast it. A 429 gets a
# longer ladder, and the provider's own Retry-After is honoured when it sends one.
RATE_LIMIT_RETRY_DELAYS = (10.0, 30.0, 60.0, 60.0)

# The Codex proxy answers a rapid successive call with HTTP 429 and body code turn_rate_limit_exceeded ("Codex is at
# capacity, please try again later"), and the condition clears. Exactly that case is retried in the client, with a
# bounded exponential backoff and one log line per attempt. Every other 4xx is never retried here.
PROXY_CAPACITY_CODE = "turn_rate_limit_exceeded"
PROXY_CAPACITY_BACKOFF = (5.0, 10.0, 20.0, 40.0)
# The proxy caps turns in a window and refuses bursts at admission, so its calls are strictly sequential: at most one
# request to that provider is in flight, whatever the caller's batch size or threading.
PROXY_SEQUENTIAL_PROVIDERS = frozenset({"codex_proxy"})
_PROXY_LANE_LOCK = threading.Lock()


def _proxy_capacity_error(exc):
    """True only for the proxy's own capacity 429: an HTTP 429 whose body names turn_rate_limit_exceeded."""
    if getattr(exc, "status_code", None) != 429:
        return False
    body = getattr(exc, "body", None)
    code = body.get("code") if isinstance(body, dict) else None
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        code = code or body["error"].get("code")
    if isinstance(code, str):
        return code.strip() == PROXY_CAPACITY_CODE
    detail = " ".join(str(part) for part in (getattr(exc, "message", ""), body if isinstance(body, str) else "") if part)
    return PROXY_CAPACITY_CODE in detail


# Wall-clock budget of the current stage/candidate (a monotonic deadline). Once it has passed no further provider request is started
# and the failure is terminal, so a flaky provider cannot keep a run silent for tens of minutes.
_DEADLINE = ContextVar("faultseeker_deadline", default=None)


_ATTEMPT_STAGE = ContextVar("faultseeker_attempt_stage", default=None)


@contextmanager
def provider_stage(stage):
    """Scope FAULTSEEKER_<STAGE>_TIMEOUT_SECONDS to individual model attempts."""
    token = _ATTEMPT_STAGE.set(stage)
    try:
        yield
    finally:
        _ATTEMPT_STAGE.reset(token)


_CANDIDATE_SLOW_LIMIT = ContextVar("candidate_slow_limit", default=None)


def analysis_request_seconds():
    # The gateway answered after 451.1s and 518.6s. Allow 81.4s beyond the latter.
    try:
        limit = float(os.getenv("FAULTSEEKER_ANALYSIS_SLOW_SECONDS", "600"))
    except ValueError:
        limit = 600
    return limit if math.isfinite(limit) and limit > 0 else 600


@contextmanager
def candidate_requests(ceiling=None):
    """Candidate calls use their own timeout instead of the registry probe default."""
    receipt = _RECEIPT_REPORTED.set(False)
    token = _CANDIDATE_SLOW_LIMIT.set(analysis_request_seconds() if ceiling is None else ceiling)
    try:
        yield
    finally:
        _CANDIDATE_SLOW_LIMIT.reset(token)
        _RECEIPT_REPORTED.reset(receipt)


def _attempt_seconds(provider):
    ceiling = _CANDIDATE_SLOW_LIMIT.get()
    seconds = ceiling if ceiling is not None else float(getattr(provider, "timeout_seconds", 120))
    stage = _ATTEMPT_STAGE.get()
    if stage:
        # Allow large prompts while leaving room for failover in Stage 1.
        if stage == "classify":
            seconds = 300.0
        name = f"FAULTSEEKER_{stage.upper()}_TIMEOUT_SECONDS"
        try:
            override = float(os.environ.get(name, ""))
        except ValueError:
            override = 0
        if math.isfinite(override) and override > 0:
            seconds = override
    if ceiling is not None:
        seconds = min(seconds, ceiling)
    left = remaining_seconds()
    return seconds if left is None else min(seconds, left)


@contextmanager
def deadline(seconds):
    """Limits every provider request started inside the block to `seconds` of wall clock (nesting keeps the earlier deadline)."""
    when = monotonic() + float(seconds)
    current = _DEADLINE.get()
    token = _DEADLINE.set(when if current is None else min(current, when))
    try:
        yield
    finally:
        _DEADLINE.reset(token)


def remaining_seconds():
    """Seconds left of the current deadline, or None when there is none."""
    when = _DEADLINE.get()
    return None if when is None else when - monotonic()


@contextmanager
def stage_attempt(stage, model, operation, **metrics):
    """Record only bounded metadata in the worker stream, including on terminal failure."""
    start = monotonic()
    outcome = "failed"
    if stage == "classify":
        metrics.update(prompt_tokens=None, completion_tokens=None, _role_map=operation == "address_roles",
                       _victims=operation == "victims")
        token = _CLASSIFY_METRICS.set(metrics)
    try:
        yield metrics
        outcome = "ok"
    except ProviderFailure as exc:
        if isinstance(exc, ApplicationLimit):
            metrics["reason"] = exc.kind
            outcome = "limit"
            raise
        if exc.kind == "deadline":
            outcome = "timeout"
        if stage == "classify":
            reason = {"deadline": "timeout", "input_limit": "input_limit", "runaway_output": "disproportionate",
                      "truncated": "truncated"}.get(exc.kind, "provider_error")
            if exc.kind in ("verbosity", "oversized", "workers_busy", "call_budget", "pacing_deadline"):
                reason = exc.kind
            if exc.status:
                reason = f"http_{exc.status}"
            # Record a measured cap hit even when the runaway guard also vetoes a larger retry.
            count = metrics["completion_tokens"]
            if (exc.kind in ("output_limit", "runaway_output", "oversized") and count is not None
                    and count >= metrics["output_cap"]):
                outcome, reason = "output_limit", "cap_hit"
            elif exc.kind == "output_limit":
                reason = "truncated"
            metrics["reason"] = reason
        if isinstance(exc, ReasoningExhausted):
            outcome = exc.kind
            metrics.update(reason=exc.kind, reasoning_chars=exc.reasoning_chars)
        raise
    finally:
        if stage == "classify":
            metrics.setdefault("reason", None if outcome == "ok" else "provider_error")
            metrics.pop("_model_limit", None)
            metrics.pop("_role_map", None)
            metrics.pop("_victims", None)
            metrics.pop("_cutoff", None)
            metrics.pop("_visible_tokens", None)
            _CLASSIFY_METRICS.reset(token)
        if os.getenv("FAULTSEEKER_ISOLATED_RUN") == "1":
            from faultseeker.server.worker import emit
            emit(dict(event="stage_attempt", stage=stage, model=model, operation=operation,
                      outcome=outcome, latency_ms=round((monotonic() - start) * 1000, 2), **metrics))


def item_coverage(requested, received):
    """Count distinct requested identities only. Aliases must be resolved by the caller."""
    required = set(requested)
    matched = required.intersection(key for key in received if isinstance(key, str))
    return {"entries": len(matched), "candidates": len(required)}


def _structured_reply(text, expect):
    """Decode the first JSON document, retaining whole Python-literal compatibility."""
    metrics = _CLASSIFY_METRICS.get()
    roles = metrics and metrics.get("_role_map")

    def unique_ids(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ModelResponseError("duplicate role IDs")
        return result

    decoder = json.JSONDecoder(object_pairs_hook=unique_ids if roles else None)
    body = AbstractAgent._unfence(text)
    # Do not extract a nested JSON fragment from a valid legacy Python literal.
    if not roles and not (metrics and metrics.get("_victims")) and text.strip().startswith(("{", "[", "(", "```")):
        try:
            value = AbstractAgent._literal(body)
        except (ValueError, RecursionError):
            pass
        else:
            if isinstance(value, expect):
                return value
            raise ModelResponseError("the model reply has the wrong JSON type")

    for match in re.finditer(r"{" if roles else r"[{\[]", text):
        try:
            value, _ = decoder.raw_decode(text, match.start())
        except (json.JSONDecodeError, RecursionError):
            if metrics and metrics.get("_victims"):
                # A nested [] inside a broken wrapper is not an empty answer.
                break
            continue
        if not isinstance(value, expect):
            raise ModelResponseError("the model reply has the wrong JSON type")
        return value
    if roles and metrics.get("_cutoff"):
        raise ProviderFailure(metrics["_cutoff"], "No complete role object before the provider stopped")
    if metrics is not None and not (roles and body.startswith("[")):
        metrics["reason"] = "malformed_json"
    raise ModelResponseError(f"the model reply is not valid JSON ({len(text)} characters)")


def _runaway(content, prompt, completion, prompt_chars):
    if prompt is not None and completion is not None:
        return completion > 1024 and completion > 6 * prompt
    return isinstance(content, str) and len(content) > 6144 and len(content) > 6 * prompt_chars


def _truncated(finish):
    return str(finish).lower() in ("length", "max_tokens", "max_output_tokens", "max_completion_tokens")


def _answer_at_cutoff(reply, message):
    """Discard only a cut-off suffix. Never search inside an unfinished outer value."""
    usage = getattr(reply.response, "usage", None)
    count = getattr(usage, "completion_tokens", None)
    if reply.cap is not None and count is not None and count > reply.cap:
        return None
    if not (_truncated(reply.finish) or (reply.cap is not None and count == reply.cap)):
        return None
    text = reply.text
    if not isinstance(text, str):
        return None
    if message.startswith(ADEQUACY_FIRST):
        word = re.match(r"(?i)^(yes|no)\b", text)
        if word:
            # The adequacy validator bounds the leading clause, including qualifiers.
            return text
    if not message.startswith((OBJECT_FIRST, ARRAY_FIRST, ADEQUACY_FIRST)):
        return None
    # Role parsing has its own duplicate-ID check and legacy fenced-map recovery.
    if (_CLASSIFY_METRICS.get() or {}).get("_role_map"):
        return None
    try:
        value, end = json.JSONDecoder().raw_decode(text)
    except (ValueError, RecursionError):
        return None
    if isinstance(value, (dict, list)):
        return text[:end]  # the caller still applies its type and coverage checks
    return None


def _check_output(reply, prompt_chars):
    usage = getattr(reply.response, "usage", None)
    prompt = getattr(usage, "prompt_tokens", None)
    completion = getattr(usage, "completion_tokens", None)
    # Charge the entire completion. For the verbosity check alone use visible
    # tokens, or the existing text-size guard when the split is unmetered.
    hidden = getattr(getattr(usage, "completion_tokens_details", None), "reasoning_tokens", None)
    visible = completion
    if isinstance(hidden, int) and hidden > 0 and isinstance(completion, int) and hidden <= completion:
        visible = completion - hidden
    elif reply.reasoning_chars:
        visible = None
    metrics = _CLASSIFY_METRICS.get()
    if metrics is not None:
        metrics["_visible_tokens"] = visible
        return _check_classify_output(reply.text, reply.finish)
    if _truncated(reply.finish):
        raise ProviderFailure("truncated", "Provider stopped before finishing the reply")
    if reply.cap is not None and completion is not None and completion >= reply.cap:
        raise ProviderFailure("output_limit", "Provider reached the request output cap")
    if _runaway(reply.text, prompt, visible, prompt_chars):
        raise ProviderFailure("runaway_output", "Disproportionate provider reply")


def _check_classify_output(content, finish_reason):
    """Check replies without a recovered prefix, including legacy fenced role maps."""
    metrics = _CLASSIFY_METRICS.get()
    if metrics is None:
        return
    cap = metrics["output_cap"]
    prompt, completion = metrics["prompt_tokens"], metrics["completion_tokens"]
    truncated = _truncated(finish_reason)
    over_cap = completion is not None and completion >= cap
    disproportionate = _runaway(content, prompt, metrics.get("_visible_tokens", completion), metrics["prompt_chars"])
    # A cap or length stop can land in prose following a complete map.
    # Defer the decision to the role parser, preserving the over-cap guard.
    if metrics.get("_role_map") and (completion == cap or (truncated and not over_cap)):
        kind = "verbosity" if completion == cap else "truncated"
        if not isinstance(content, str) or not content.strip():
            raise ProviderFailure(kind, "No role object before the provider stopped")
        metrics["_cutoff"] = kind
        return
    if disproportionate:
        if prompt is None or completion is None:
            raise ProviderFailure("oversized", "Oversized unmetered classify reply")
        raise ProviderFailure("runaway_output", f"Disproportionate classify reply (cap {cap} tokens)")
    # A complete document exactly at a hard registry ceiling can still
    # pass the normal parser and operation-specific validation.
    if completion == cap and metrics.get("_model_limit") and not truncated:
        return
    if over_cap:
        raise ProviderFailure("output_limit", f"Classify reply reached the {cap}-token cap")
    if truncated:
        raise ProviderFailure("truncated", "Provider signalled a truncated classify reply")


def describe_provider_exception(exc: BaseException):
    """(label, status, transient) of an exception raised by a provider call. The label is the class name and, for an HTTP error, the
    status code; it never contains the response body or any secret. transient says whether sending the same request again can help."""
    name = type(exc).__name__
    status = getattr(exc, "status_code", None)
    if not isinstance(status, int):
        response = getattr(exc, "response", None)
        status = getattr(response, "status_code", None)
        status = status if isinstance(status, int) else None
    label = f"{name} HTTP {status}" if status else name
    if status is not None:
        return label, status, status in (408, 409, 425, 429) or 500 <= status <= 599
    lowered = name.lower()
    transient = any(w in lowered for w in ("timeout", "connect", "connection", "remoteprotocol", "readerror", "writeerror", "pooltimeout",
                                           "incompleteread", "brokenpipe", "eof"))
    return label, None, transient or isinstance(exc, (TimeoutError, ConnectionError))


def _retry_after_seconds(exc: BaseException):
    """The provider's own Retry-After, in seconds, when it sends a usable one."""
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if not headers:
        return None
    try:
        raw = headers.get("retry-after") or headers.get("Retry-After")
    except Exception:                                          # noqa: BLE001 - a header lookup never breaks a run
        return None
    if not raw:
        return None
    try:
        return max(0.0, float(str(raw).strip()))
    except ValueError:
        from email.utils import parsedate_to_datetime
        try:
            when = parsedate_to_datetime(str(raw))
            return max(0.0, (when - datetime.now(when.tzinfo)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return None


_RATE_LOCK = threading.Lock()
_RATE_SLOTS = {}


def _wait_for_slot(provider_id: str, per_minute: float) -> None:
    """Block until this provider has room for one more request in the current minute.

    A free tier's requests-per-minute cap is a hard ceiling: a candidate here costs about forty calls,
    so without pacing the run trips the cap and every later candidate dies on 429. Pacing is cheap and
    honest; retrying into the cap is neither.
    """
    if not per_minute or per_minute <= 0:
        return
    window = 60.0
    while True:
        with _RATE_LOCK:
            slots = _RATE_SLOTS.setdefault(provider_id, [])
            now = monotonic()
            slots[:] = [t for t in slots if now - t < window]
            if len(slots) < per_minute:
                slots.append(now)
                return
            wait = window - (now - slots[0]) + 0.05
        left = remaining_seconds()
        if left is not None and left <= wait:
            raise ProviderFailure("pacing_deadline", "Provider queue exceeds the enclosing deadline")
        print(f"         pacing: waiting {wait:.1f}s for the provider's {per_minute:g}/minute request limit", flush=True)
        sleep(min(wait, 30.0))


def _body_prefix(exc: BaseException, limit: int = 160) -> str:
    """The first characters of an HTTP error body, for the technical log only (the run's redactor scrubs known secrets)."""
    response = getattr(exc, "response", None)
    text = getattr(response, "text", None)
    if not isinstance(text, str):
        text = repr(getattr(exc, "body", "") or "")
    return " ".join(text.split())[:limit]

# Scoped to the current execution context: a strict single-request operation
# must not trigger nested content retries in any real provider agent.
_STRICT_SINGLE_PROVIDER_REQUEST = ContextVar(
    "faultseeker_strict_single_provider_request",
    default=False,
)


def pace(client):
    provider = getattr(getattr(client, "resolved", None), "provider", None)
    if provider:
        _wait_for_slot(provider.id, getattr(provider, "requests_per_minute", 0) or 0)


class AbstractAgent(abc.ABC):
    
    def __init__(
        self, 
        task: str,
        model_name: str,
    ):
        self.model = model_name
        self.memory = []
        self._init_resources(task)

    # Input budget of the model behind this agent (faultseeker.budget.InputBudget); None means "not enforced" (test doubles only:
    # agents built from the registry always have one).
    budget = None

    def _truncate_history(self, history, max_turns=1):
        """The messages actually retained for a request: the system message and the last `max_turns` exchanges."""
        return [history[0]] + history[1:][-(max_turns * 2):]

    @staticmethod
    def _drop_empty_system(messages):
        """An empty system message carries nothing, and some gateways reject the whole request for it.

        Provenance: FreeAI answers a request whose system message is "" with HTTP 400 request_rejected, which killed
        every Euler run at the first classification call - the trace analyzer builds its agent with an empty task.
        """
        return [m for m in messages
                if not (isinstance(m, dict) and m.get("role") == "system" and not str(m.get("content") or "").strip())]

    def _messages_for_request(self, user_message: str):
        """Exactly the messages a request with `user_message` would send (system + retained history + the new message)."""
        return self._truncate_history(self.memory + [{"role": "user", "content": user_message}])

    def input_room_bytes(self, *, structured=False) -> int:
        """UTF-8 bytes still available for the NEXT user message, given the budget and what else is sent with it."""
        if self.budget is None:
            return 1 << 62
        sent = self._messages_for_request("")[:-1]
        tokens = self.budget.input_limit_tokens - self.budget.message_tokens(sent) - self.budget.per_message_tokens
        if structured:
            tokens -= max(0, STRUCTURED_FLOOR - self.budget.output_reserve_tokens)
        return self.budget.bytes_for_tokens(tokens)

    def _enforce_budget(self, user_message: str) -> None:
        """Refuses (InputLimitExceeded, nothing sent) a request that does not fit the budget. Counts every message that is sent: the
        system message, the retained history and the new user message, plus the reserved output and the safety margin."""
        if self.budget is None:
            return
        messages = self._messages_for_request(user_message)
        needed = self.budget.message_tokens(messages)
        reserve = self.budget.output_reserve_tokens
        if _STRUCTURED.get():
            reserve = max(reserve, STRUCTURED_FLOOR)
        limit = self.budget.context_tokens - reserve - self.budget.margin_tokens
        if needed > limit:
            raise InputLimitExceeded(
                f"the request needs about {needed:,} estimated tokens across {len(messages)} messages, over this model's input budget of "
                f"{limit:,} ({self.budget.context_tokens:,} context - {reserve:,} reserved output - "
                f"{self.budget.margin_tokens:,} margin); it was not sent",
                detail={"needed_tokens": needed, "input_limit_tokens": limit, "budget": self.budget.describe()})

    def fit(self, parts):
        """Joins prompt `parts` (faultseeker.budget.Part) within this model's budget. Returns (text, reductions); the reductions list is
        empty when nothing was cut. Required parts are never cut: when they alone do not fit, InputLimitExceeded is raised."""
        if self.budget is None:
            return "".join(p.text for p in parts), []
        try:
            parts = list(parts)
            structured = any(p.text.startswith((OBJECT_FIRST, ARRAY_FIRST, ADEQUACY_FIRST)) for p in parts)
            fitted = fit_parts(parts, self.input_room_bytes(structured=structured))
        except BudgetExceeded as exc:
            d = exc.detail
            raise InputLimitExceeded(
                f"the required part of the request ({d['required_bytes']:,} bytes) does not fit this model's input budget "
                f"({d['room_bytes']:,} bytes available for this message even with all reducible evidence omitted)",
                detail=dict(d, budget=self.budget.describe())) from None
        return fitted.text, fitted.reductions

    def _init_resources(self, task):
        system_message = {
            "role": "system",
            "content": '\n'.join([
                task
            ])
        }
        self.memory.append(system_message)
    
    # to be implemented in the child class
    def _send_message(self, user_message: str, temperature = 0) -> str:
        pass

    @staticmethod
    def _require_text(content) -> str:
        """The provider's content as text, or ProviderFailure. Null, empty, non-text and the legacy error sentinel are
        failures, so None can never travel on as an answer (or into the conversation memory)."""
        if content is None:
            raise ProviderFailure("null_content", "the provider returned null content")
        if not isinstance(content, str):
            raise ProviderFailure("non_text_content", f"the provider returned non-text content ({type(content).__name__})")
        if not content.strip():
            raise ProviderFailure("empty_content", "the provider returned empty content")
        if content.strip() == PROVIDER_ERROR_TEXT:
            raise ProviderFailure("call_failed", "the provider call failed", content_failure=True)
        return content

    def _send_message_strict(self, user_message: str, temperature = 0) -> str:
        """Provider call that either returns usable text or raises ProviderFailure. Subclasses with a real provider
        override it (validation plus bounded re-asks); the default validates whatever _send_message returned."""
        self._enforce_budget(user_message)
        return self._require_text(self._send_message(user_message, temperature))

    @logical_call()
    def _chat_strict(self, user_message: str, call) -> str:
        """Shared strict provider call with bounded, optionally suppressed content retries.

        Ordinary calls retain the existing CONTENT_RETRY_DELAYS behavior.
        Structured single-request calls suppress nested retries without changing
        conversation-memory behavior or affecting concurrent execution contexts.
        """
        self.memory.append({"role": "user", "content": user_message})
        _record_transcript("prompt", user_message)
        failure = None

        single = _STRICT_SINGLE_PROVIDER_REQUEST.get()
        content_retries = 0 if single else len(CONTENT_RETRY_DELAYS)
        candidate = _CANDIDATE_SLOW_LIMIT.get() is not None
        transient_retries = 0 if single else len(TRANSIENT_RETRY_DELAYS)
        content_used = transient_used = 0

        def out_of_time(delay=0.0):
            left = remaining_seconds()
            return left is not None and left <= delay + (0 if _ATTEMPT_STAGE.get() == "classify" else 1.0)

        while True:
            if out_of_time():
                self.memory.append({"role": "assistant", "content": ''})
                raise ProviderFailure("deadline", "the wall-clock budget for this stage ended before the provider answered")
            try:
                provider = getattr(getattr(self, "resolved", None), "provider", None)
                if _CLASSIFY_METRICS.get() is None:
                    pace(self)
                if out_of_time():
                    raise ProviderFailure("pacing_deadline", "Enclosing deadline reached while pacing")
                budget = _CALL.get()
                budget.reserve(self)
                try:
                    seconds = _attempt_seconds(provider)
                    if candidate:
                        with deadline(seconds):
                            content = bounded_call(call, seconds)
                    else:
                        content = bounded_call(call, seconds)
                    if isinstance(content, _ChatReply):
                        _report_usage(content.response, getattr(self, "_usage_label", "") or "", content)
                except BaseException:
                    # No observed answer. Keep uncertainty separate from active reservations.
                    budget.unconfirmed += budget.last_reserved
                    raise
                finally:
                    if budget.last_reserved:
                        budget.settle(0)
                if isinstance(content, _ChatReply):
                    if (content.finish == "length" and content.reasoning_chars
                            and (content.text is None or isinstance(content.text, str) and not content.text.strip())):
                        raise ReasoningExhausted(content.reasoning_chars)
                    prefix = _answer_at_cutoff(content, user_message)
                    if prefix is None:
                        _check_output(content, len(user_message))
                        content = content.text
                    else:
                        content = prefix
            except ProviderFailure:
                self.memory.append({"role": "assistant", "content": ""})
                raise
            except ProviderBusy:
                self.memory.append({"role": "assistant", "content": ""})
                raise ProviderFailure("workers_busy", "Provider workers busy") from None
            except TimeoutError:
                self.memory.append({"role": "assistant", "content": ""})
                raise ProviderFailure("deadline", "provider request timed out") from None
            except Exception as exc:
                label, status, transient = describe_provider_exception(exc)
                if status:
                    _CALL.get().statuses.append(status)
                issue = describe_failure(exc, status)
                run_ledger = current_ledger("run")
                if issue and run_ledger is not None:
                    existing = run_ledger.last_provider_issue
                    if not (existing and existing.get("kind") == "usage_limit_reached"
                            and issue.get("kind") != "usage_limit_reached"):
                        run_ledger.last_provider_issue = issue
                if issue and issue.get("kind") == "usage_limit_reached" \
                        and not getattr(provider, 'switch_model_on_rate_limit', False):
                    # Terminal for this provider window, not a hiccup: never burn the
                    # retry ladder or further candidates against an exhausted quota.
                    import time as _time
                    reset = issue.get("resets_at")
                    self.memory.append({"role": "assistant", "content": ""})
                    raise ProviderFailure("usage_limit_reached",
                                          "provider usage limit reached for this window",
                                          status=429, provider_issue=issue,
                                          retry_after=max(0, reset - _time.time()) if reset else None) from None
                if _ATTEMPT_STAGE.get() == "classify":
                    self.memory.append({"role": "assistant", "content": ""})
                    kind = "deadline" if "timeout" in label.lower() or status == 408 else "call_failed"
                    if (status in (400, 422) and (_CLASSIFY_METRICS.get() or {}).get("_role_map")
                            and not getattr(self, "_role_text_only", False)
                            and "response_format" in _body_prefix(exc, 512).lower()
                            and isinstance(self, GPTAgent) and "response_format" in self._request_params(0)
                            and "response_format" not in self.resolved.extra_params):
                        self._role_text_only = True
                        kind = "unsupported_format"
                    raise ProviderFailure(kind, f"the provider call failed ({label})", status=status) from None
                traceback.print_exc()
                # Display metadata only. A later successful receipt clears stale errors.
                print(f"Provider call failed: {label}" + (f" body={_body_prefix(exc)!r}" if status else ""), flush=True)
                if candidate:
                    self.memory.append({"role": "assistant", "content": ""})
                    raise ProviderFailure("call_failed", f"the provider call failed ({label})", status=status,
                                          retry_after=_retry_after_seconds(exc)) from None
                if not single and status == 429 and getattr(provider, 'switch_model_on_rate_limit', False) \
                        and transient_used == 0 and self._switch_to_fallback_model(label):
                    # The cap is per model, so another model has its own capacity right now: switching beats waiting
                    # out a window on the throttled one. The switch is printed, so the log says which model answered.
                    continue
                if not single and status == 429 and transient_used >= len(RATE_LIMIT_RETRY_DELAYS):
                    switched = self._switch_to_fallback_model(label)
                    if switched:
                        transient_used = 0
                        continue
                ladder = RATE_LIMIT_RETRY_DELAYS if status == 429 else TRANSIENT_RETRY_DELAYS
                if not single and transient and transient_used < (len(ladder) if status == 429 else transient_retries):
                    delay = ladder[transient_used] if transient_used < len(ladder) else ladder[-1]
                    asked = _retry_after_seconds(exc)
                    if asked is not None:
                        delay = max(delay, min(asked, 120.0))
                    if not out_of_time(delay):
                        transient_used += 1
                        print(f"         retrying the provider request in {delay:g}s ({transient_used}/{len(ladder) if status == 429 else transient_retries})", flush=True)
                        sleep(delay)
                        continue
                self.memory.append({"role": "assistant", "content": ''})
                raise ProviderFailure("call_failed", f"the provider call failed ({label})", status=status) from None

            try:
                text = self._require_text(content)
            except ProviderFailure as exc:
                failure = exc
                if content_used < content_retries:
                    delay = CONTENT_RETRY_DELAYS[content_used]
                    if not out_of_time(delay):
                        content_used += 1
                        sleep(delay)
                        continue
                break

            self.memory.append({"role": "assistant", "content": text})
            _record_transcript("reply", text)
            return text

        self.memory.append({"role": "assistant", "content": ''})
        raise failure

    def query_text(self, user_message: str, temperature = 0) -> str:
        """STRICT text contract: non-empty text, or ProviderFailure. Use it wherever the reply is read as text (it is
        searched, concatenated or stored); legacy query(format='str') can hand back the error sentinel instead."""
        if user_message.startswith((OBJECT_FIRST, ARRAY_FIRST, ADEQUACY_FIRST)):
            with _structured_request():
                return self._send_message_strict(user_message, temperature)
        return self._send_message_strict(user_message, temperature)

    @staticmethod
    def _literal(text: str):
        """json, then a Python literal. Never executes anything; raises ValueError when `text` is neither."""
        try:
            return json.loads(text)
        except ValueError:
            pass
        try:
            return ast.literal_eval(text)
        except (ValueError, SyntaxError, MemoryError, RecursionError, TypeError):
            raise ValueError("not a data literal") from None

    def _process_json_response(self, response: str) -> Dict[str, Any]:
        """Legacy lenient parser (see query()): a data literal, else the old line-joining fallback, else the lines."""
        try:
            return self._literal(response)
        except ValueError:
            response = response.split("\n")
            if len(response) == 1:
                response = response[0].split('", "')
            output = []
            for res in response:
                temp = res.strip().strip('[').strip(']').strip('"').strip("'")
                if '```' in temp:
                    output.append(temp.replace('```', '').strip())
                    break
                if temp:
                    output.append(temp)
            try:
                return self._literal(''.join(output))
            except ValueError:
                return output

    def _process_dict_response(self, response: str) -> Dict[str, Any]:
        try:
            return self._literal(response)
        except ValueError:
            return [response]

    def _process_response(self, response: str, format: str) -> Union[List[str], Dict[str, Any]]:
        if '```json' in response:
            response = response.split('```json')[1]
            if '```' in response:
                response = response.split('```')[0]
        elif '```solidity' in response:
            response = response.split('```solidity')[1]
            if '```' in response:
                response = response.split('```')[0]
        elif '```python' in response:
            response = response.split('```python')[1]
            if '```' in response:
                response = response.split('```')[0]
        response = response.strip('```').strip('\n').strip()
        if format == 'json':
            return self._process_json_response(response)
        elif format == 'dict':
            return self._process_dict_response(response)


    @staticmethod
    def _unfence(text: str) -> str:
        for marker in ('```json', '```solidity', '```python'):
            if marker in text:
                text = text.split(marker)[1]
                if '```' in text:
                    text = text.split('```')[0]
                break
        return text.strip('```').strip('\n').strip()

    def _switch_to_fallback_model(self, why: str) -> bool:
        """Move to the provider's next free model after this one is rate-limited out.

        Every free tier here caps per model per day, and a chain meets the cap mid-run. The provider
        registry lists the models to try next; the switch is printed so the run log says which model
        produced which work, and it never invents a model the registry does not name.
        """
        provider = getattr(getattr(self, "resolved", None), "provider", None)
        if getattr(self, "_pin_analysis_model", False):
            return False
        candidates = list(getattr(provider, "fallback_models", []) or [])
        if not candidates:
            return False
        used = getattr(self, "_fallbacks_used", [])
        current = getattr(self, "model", "")
        for name in candidates:
            if name in used or name == current:
                continue
            self._fallbacks_used = used + [name]
            self.model = name
            print(f"         {why}: switching to the fallback model {name}", flush=True)
            return True
        return False

    @contextmanager
    def params_override(self, _label=None, **overrides):
        """Temporarily override request parameters for the calls made inside the block.

        A step that needs more effort than the rest of the run (ranking is one small call whose
        reply decides the report's order) raises it here instead of changing the whole run's
        setting. Keys the model does not already declare are ignored, so a model that has no
        reasoning_effort never receives one.
        """
        previous = dict(getattr(self, '_param_overrides', {}) or {})
        merged = dict(previous)
        for key, value in overrides.items():
            if value is not None:
                merged[key] = value
        previous_label = getattr(self, '_usage_label', '')
        self._param_overrides = merged
        if _label is not None:
            self._usage_label = _label
        try:
            yield self
        finally:
            self._param_overrides = previous
            self._usage_label = previous_label

    @logical_call()
    @_structured_request()
    def query_json(self, user_message: str, temperature=0, expect=(dict, list)):
        """STRICT JSON contract: returns a parsed value whose type is in `expect`, or raises ModelResponseError.

        Never returns raw text, never guesses a structure out of plain lines, never uses eval(). A JSON document is
        parsed with json.loads, then (models often answer with Python literals such as single quotes or tuples) with
        ast.literal_eval. A provider failure, an empty reply, unparsable text, or a value of another type is an error.
        Callers decide whether to retry, skip the optional piece or fail the candidate; none can mistake text for data.
        """
        expect = tuple(expect) if isinstance(expect, (tuple, list)) else (expect,)
        wanted = " or ".join(t.__name__ for t in expect)

        if _ATTEMPT_STAGE.get() == "classify":
            # Classification owns retries across models, including invalid replies.
            return self.query_json_once(user_message, temperature, expect)
        failure_message = None
        for attempt in range(len(CONTENT_RETRY_DELAYS) + 1):
            if attempt:
                delay = CONTENT_RETRY_DELAYS[attempt - 1]
                left = remaining_seconds()
                if left is not None and left <= delay:
                    raise ProviderFailure("deadline", "wall-clock budget ended before a JSON retry")
                sleep(delay)
                retry_message = (
                    user_message
                    + "\n\nYour previous reply did not satisfy the required JSON response "
                    + f"contract. Reply again with only valid JSON or a Python literal "
                    + f"whose top-level type is {wanted}. Do not include commentary "
                    + "or code fences. Preserve the requested task and do not invent "
                    + "missing information."
                )
            else:
                retry_message = user_message

            try:
                text = self._send_message_strict(retry_message, temperature)
                return _structured_reply(text, expect)
            except ProviderFailure as exc:
                # Task selection and ranking own their own single cutoff retries.
                if (not attempt and _ATTEMPT_STAGE.get() == "analyze"
                        and exc.kind in ("output_limit", "truncated")):
                    first = ARRAY_FIRST if user_message.startswith(ARRAY_FIRST) else OBJECT_FIRST
                    terse = first + f"Return only compact JSON ({wanted}). No prose.\n"
                    return self.query_json_once(terse + user_message.removeprefix(first), temperature, expect)
                raise
            except ModelResponseError as exc:
                failure_message = str(exc)

        raise ModelResponseError(
            "the model reply remained unusable after "
            f"{len(CONTENT_RETRY_DELAYS) + 1} attempts "
            f"(expected {wanted}; {failure_message or 'invalid structured reply'})"
        ) from None

    @logical_call()
    @_structured_request()
    def query_json_once(self, user_message: str, temperature=0, expect=(dict, list)):
        """Perform exactly one provider request and strictly parse its structured reply.

        No content retries, parsing retries, or type retries are performed here.
        The caller owns the aggregate retry budget.
        """
        expect = tuple(expect) if isinstance(expect, (tuple, list)) else (expect,)
        token = _STRICT_SINGLE_PROVIDER_REQUEST.set(True)
        try:
            text = self._send_message_strict(user_message, temperature)
        finally:
            _STRICT_SINGLE_PROVIDER_REQUEST.reset(token)

        return _structured_reply(text, expect)

    def query(self, user_message: str, temperature = 0, format='json') -> str:
        """Legacy, lenient: with format='json' the reply may come back as raw text or a list of lines when it cannot be
        parsed. Use query_json() wherever the result is consumed as a structure; keep this only for callers that
        check the type themselves."""
        if format == 'str':
            return self._send_message(user_message, temperature)
        with _structured_request():
            result = self._send_message(user_message, temperature)
        try:
            return self._process_response(result, format)
        except Exception:
            try:
                return self._process_response(result, format)
            except Exception:
                return result
    


class OllmaAgent(AbstractAgent):
    def __init__(self, task, model_name: str = "deepseek-r1:14b", host: str = None, budget: InputBudget = None):
        super().__init__(task, model_name)
        self._client = OllamaClient(host=host) if host else None
        self.budget = budget

    def _send_message_strict(self, user_message: str, temperature = 0.3) -> str:
        self._enforce_budget(user_message)

        def call():
            send = self._client.chat if self._client else chat
            options = {'temperature': temperature}
            messages = self.memory
            if self.budget is not None:
                # Ollama silently drops the front of a prompt that exceeds its context window, so the window is stated explicitly
                # (it is the one the budget was computed for) and only the retained history is sent, as for the other providers.
                options['num_ctx'] = self.budget.context_tokens
                messages = self._truncate_history(self.memory)
            metrics = _CLASSIFY_METRICS.get()
            if metrics is not None:
                options["num_predict"] = metrics["output_cap"]
            elif _SPENDING.get() or _STRUCTURED.get():
                options["num_predict"] = _output_allowance(self)
            extra = {"format": "json"} if metrics and metrics.get("_role_map") else {}
            response = send(model=self.model, messages=messages, options=options, **extra)
            content = response['message'].get('content')
            thinking = response['message'].get('thinking') or ""
            usage = SimpleNamespace(prompt_tokens=response.get("prompt_eval_count"),
                                    completion_tokens=response.get("eval_count"))
            if usage.prompt_tokens is None and usage.completion_tokens is None:
                usage = None
            return _ChatReply(SimpleNamespace(usage=usage), content, response.get("done_reason"),
                              options.get("num_predict"), len(thinking) if isinstance(thinking, str) and thinking.strip() else 0,
                              len(thinking.encode("utf-8")) if isinstance(thinking, str) else 0)
        return self._chat_strict(user_message, call)

    def _send_message(self, user_message: str, temperature = 0.3) -> str:
        try:
            return self._send_message_strict(user_message, temperature)
        except ProviderFailure:
            return PROVIDER_ERROR_TEXT
    


class GPTAgent(AbstractAgent):
    """Chat agent for any OpenAI-compatible endpoint described by the provider registry.

    The endpoint, the exact model ID, the API-key environment variable and the request parameters all come from the
    registry entry. Nothing is inferred from the model name. The OpenAI client's automatic retries are disabled
    so the logical budget sees every request. Parameters are sent exactly as configured (never silently dropped or
    changed after an error), so a provider that rejects a parameter fails visibly instead of being worked around.
    """

    def __init__(self, task, model):
        if not isinstance(model, ResolvedModel):
            model = load_registry().resolve(model)
        if model.provider.type != 'openai_compatible':
            raise ProviderConfigError(f"Provider '{model.provider.id}' is not OpenAI-compatible.")
        self.resolved = model
        self.budget = model.budget
        key_env = model.provider.api_key_env
        api_key = os.environ.get(key_env, '').strip() if key_env else ''
        if key_env and not api_key:
            raise ProviderConfigError(f"No API key for provider '{model.provider.id}': set {key_env} in the environment or in .env.")
        # A keyless provider serves anonymous calls and is strict about the auth header: OVHcloud answers the SDK's
        # placeholder "Bearer no-key-required" with 403 authentication failed and an empty header with 400, while a
        # bare "Authorization: Bearer" with no token is accepted as anonymous. Send exactly that for such providers.
        keyless = not api_key
        self._client = OpenAI(api_key=api_key or 'no-key-required', base_url=model.base_url,
                              max_retries=0, timeout=model.provider.timeout_seconds,
                              **({'default_headers': {'Authorization': 'Bearer'}} if keyless else {}))
        super().__init__(task, model_name=model.model_id)

    def _request_params(self, temperature):
        params = dict(self.resolved.extra_params)
        if _STRUCTURED.get() and "reasoning_effort" in params:
            params["reasoning_effort"] = "low"
        for key, value in (getattr(self, '_param_overrides', {}) or {}).items():
            if key in params:                      # never send a parameter the model does not declare
                params[key] = value
        metrics = _CLASSIFY_METRICS.get()
        if metrics is not None:
            if (metrics.get("_role_map") and not getattr(self, "_role_text_only", False)
                    and self.resolved.provider.id in ("nvidia", "google", "openai", "deepseek")):
                params.setdefault("response_format", {"type": "json_object"})
            key = "max_completion_tokens" if "max_completion_tokens" in params else "max_tokens"
            params[key] = metrics["output_cap"]
            if key == "max_completion_tokens":
                params.pop("max_tokens", None)
        elif _STRUCTURED.get():
            key = "max_completion_tokens" if "max_completion_tokens" in params else "max_tokens"
            params[key] = max(STRUCTURED_FLOOR, params.get(key, _output_allowance(self)))
            if key == "max_completion_tokens":
                params.pop("max_tokens", None)
        elif _SPENDING.get() and not ("max_completion_tokens" in params or "max_tokens" in params):
            params["max_tokens"] = _output_allowance(self)
        if self.resolved.temperature_mode == 'pass':
            params['temperature'] = temperature
        elif self.resolved.temperature_mode == 'fixed':
            params['temperature'] = self.resolved.temperature_value
        return params

    def _send_message_strict(self, user_message, temperature=0):
        self._enforce_budget(user_message)

        def call():
            provider = getattr(self.resolved, 'provider', None)
            extra = {}
            if remaining_seconds() is not None or _ATTEMPT_STAGE.get():
                # Pacing may have consumed part of the enclosing deadline.
                seconds = _attempt_seconds(provider)
                if seconds <= 0:
                    raise TimeoutError
                extra['timeout'] = seconds
            params = self._request_params(temperature)
            sequential = getattr(provider, "id", None) in PROXY_SEQUENTIAL_PROVIDERS
            if sequential:
                _PROXY_LANE_LOCK.acquire()
            try:
                for attempt in range(len(PROXY_CAPACITY_BACKOFF) + 1):
                    try:
                        completion = self._client.chat.completions.create(
                            messages=self._drop_empty_system(self._truncate_history(self.memory)),
                            model=self.model,
                            **params,
                            **extra
                        )
                        break
                    except Exception as exc:
                        delay = PROXY_CAPACITY_BACKOFF[attempt] if attempt < len(PROXY_CAPACITY_BACKOFF) else None
                        if delay is None or not _proxy_capacity_error(exc):
                            raise
                        left = remaining_seconds()
                        if left is not None and left <= delay:
                            raise
                        print(f"         provider at capacity ({PROXY_CAPACITY_CODE}); retrying in {delay:g}s "
                              f"({attempt + 1}/{len(PROXY_CAPACITY_BACKOFF)})", flush=True)
                        sleep(delay)
            finally:
                if sequential:
                    _PROXY_LANE_LOCK.release()
            choices = getattr(completion, 'choices', None)
            choice = choices[0] if choices else None
            message = choice.message if choice else None
            content = getattr(message, "content", None)
            reasoning = getattr(message, "reasoning_content", None) or getattr(message, "reasoning", None)
            cap = params.get("max_completion_tokens", params.get("max_tokens"))
            if cap is None and self.budget and self.budget.sources.get("output_reserve_tokens") == "registry limits.max_output_tokens":
                cap = self.budget.output_reserve_tokens
            return _ChatReply(completion, content, getattr(choice, "finish_reason", None), cap,
                              len(reasoning) if isinstance(reasoning, str) and reasoning.strip() else 0,
                              len(reasoning.encode("utf-8")) if isinstance(reasoning, str) else 0)
        return self._chat_strict(user_message, call)

    def _send_message(self, user_message, temperature=0):
        """Legacy contract (query() with format 'str'/'json'/'dict'): the error sentinel on any provider failure."""
        try:
            return self._send_message_strict(user_message, temperature)
        except ProviderFailure:
            return PROVIDER_ERROR_TEXT
