import abc
import math
from types import SimpleNamespace
from typing import NamedTuple
import ast
from contextlib import contextmanager
from contextvars import ContextVar
import json
from typing import Dict, List, Any, Union
import threading
import traceback
from ollama import Client as OllamaClient, chat
from openai import OpenAI
import os
from faultseeker.utils.provider_io import bounded_call
from faultseeker.budget import BudgetExceeded, InputBudget, Part, fit_parts
from faultseeker.providers import ProviderConfigError, ResolvedModel, load_registry
from time import monotonic, sleep
from datetime import datetime



PROVIDER_ERROR_TEXT = "An error occurred."      # what _send_message returns when the provider call itself failed


# Tokens charged by this process so far. The per-candidate persistence needs to know what one candidate cost, and the
# provider only tells us per call.
_TOKENS_SPENT = 0


def tokens_spent() -> int:
    """Total tokens every provider call in this process has been charged for."""
    return _TOKENS_SPENT


class ApplicationLimit(RuntimeError):
    """A local ceiling. Never enter the transport retry or provider-failure paths."""
    def __init__(self, kind, detail):
        self.kind = kind
        super().__init__(f"{kind}: {detail}")


_SPENDING = ContextVar("token_limits", default=())


class TokenLedger:
    def __init__(self, scope):
        self.scope = scope
        default = 400000 if scope == "candidate" else 12000000
        try:
            limit = int(os.getenv(f"FAULTSEEKER_{scope.upper()}_TOKENS", default))
        except ValueError:
            limit = default
        self.limit = limit if limit > 0 else default
        # An isolated worker owns exactly one transaction, including collection and ranking.
        self.start = 0 if scope == "run" and os.getenv("FAULTSEEKER_ISOLATED_RUN") == "1" else tokens_spent()
        self.reserved = 0
        self.bases = set()

    @property
    def basis(self):
        return "mixed" if len(self.bases) > 1 else next(iter(self.bases), "none")

    def check(self, cost=0):
        used = tokens_spent() - self.start + self.reserved
        if used >= self.limit or used + cost > self.limit:
            raise ApplicationLimit(self.scope + "_token_budget",
                                   f"{used} charged or reserved, {cost} requested, limit {self.limit}")


def current_ledger(scope):
    return next((l for l in _SPENDING.get() if l.scope == scope), None)


@contextmanager
def token_budget(scope="run"):
    existing = current_ledger(scope)
    if existing is not None:
        yield existing
        return
    ledger = TokenLedger(scope)
    token = _SPENDING.set((*_SPENDING.get(), ledger))
    try:
        yield ledger
    finally:
        _SPENDING.reset(token)


def check_token_limits(cost=0):
    for ledger in _SPENDING.get():
        ledger.check(cost)


class _Reply(NamedTuple):
    completion: object
    text: object
    messages: list
    reasoning: object = None


@contextmanager
def _reservation(client):
    ledgers = _SPENDING.get()
    if not ledgers:
        yield
        return
    messages = client.memory
    if client.budget or isinstance(client, GPTAgent):
        messages = client._truncate_history(messages)
    params = {}
    if isinstance(client, GPTAgent):
        messages = client._drop_empty_system(messages)
        params = client._request_params(0)
    output = (params.get("max_completion_tokens") or params.get("max_tokens")
              or getattr(client.budget, "output_reserve_tokens", 4096))
    cost = output + sum(len(m["content"].encode("utf-8")) + 16 for m in messages)
    check_token_limits(cost)
    for ledger in ledgers:
        ledger.reserved += cost
    try:
        yield
    finally:
        for ledger in ledgers:
            ledger.reserved -= cost


def _report_usage(completion, label="", reply=None):
    """A receipt is authoritative even when partial. Only an actual unmetered reply is estimated."""
    usage = getattr(completion, "usage", None)
    basis = "provider"
    if usage is None:
        if reply is None:
            return
        basis = "estimated_utf8_4"
        prompt = sum(math.ceil(len(m["content"].encode("utf-8")) / 4) + 4 for m in reply.messages)
        size = sum(len(x.encode("utf-8")) for x in (reply.text, reply.reasoning) if isinstance(x, str))
        completion_tokens = math.ceil(size / 4)
        total = prompt + completion_tokens
    else:
        prompt = getattr(usage, "prompt_tokens", None)
        completion_tokens = getattr(usage, "completion_tokens", None)
        total = getattr(usage, "total_tokens", None)
        if total is None and prompt is None and completion_tokens is None:
            return
        if total is None:
            total = (prompt or 0) + (completion_tokens or 0)
    global _TOKENS_SPENT
    _TOKENS_SPENT += int(total)
    for ledger in _SPENDING.get():
        ledger.bases.add(basis)
    step = f"{label} " if label else ""
    suffix = "" if basis == "provider" else f", basis {basis}"
    print(f"      [tokens] {step}prompt {prompt or 0}, completion {completion_tokens or 0}, total {total}{suffix}", flush=True)


class ModelResponseError(ValueError):
    """The model's reply is unusable under the JSON contract (provider failure, not JSON, or the wrong JSON shape).

    The message describes the problem and never quotes the reply, so nothing the model echoed can leak through it."""


class ProviderFailure(ModelResponseError):
    """The provider call failed, or answered without usable text (null, empty or non-text content). This is a provider
    failure, never a model answer: it can not be read as "yes", "not adequate" or any other reply.

    kind: call_failed | null_content | empty_content | non_text_content | deadline. The message never quotes the provider's reply."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind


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

# Wall-clock budget of the current stage/candidate (a monotonic deadline). Once it has passed no further provider request is started
# and the failure is terminal, so a flaky provider cannot keep a run silent for tens of minutes.
_DEADLINE = ContextVar("faultseeker_deadline", default=None)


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
        if left is not None and left <= wait + 1.0:
            return                                             # the stage is nearly over; let the call decide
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

    def input_room_bytes(self) -> int:
        """UTF-8 bytes still available for the NEXT user message, given the budget and what else is sent with it."""
        if self.budget is None:
            return 1 << 62
        sent = self._messages_for_request("")[:-1]
        tokens = self.budget.input_limit_tokens - self.budget.message_tokens(sent) - self.budget.per_message_tokens
        return self.budget.bytes_for_tokens(tokens)

    def _enforce_budget(self, user_message: str) -> None:
        """Refuses (InputLimitExceeded, nothing sent) a request that does not fit the budget. Counts every message that is sent: the
        system message, the retained history and the new user message, plus the reserved output and the safety margin."""
        if self.budget is None:
            return
        messages = self._messages_for_request(user_message)
        needed = self.budget.message_tokens(messages)
        limit = self.budget.input_limit_tokens
        if needed > limit:
            raise InputLimitExceeded(
                f"the request needs about {needed:,} estimated tokens across {len(messages)} messages, over this model's input budget of "
                f"{limit:,} ({self.budget.context_tokens:,} context - {self.budget.output_reserve_tokens:,} reserved output - "
                f"{self.budget.margin_tokens:,} margin); it was not sent",
                detail={"needed_tokens": needed, "input_limit_tokens": limit, "budget": self.budget.describe()})

    def fit(self, parts):
        """Joins prompt `parts` (faultseeker.budget.Part) within this model's budget. Returns (text, reductions); the reductions list is
        empty when nothing was cut. Required parts are never cut: when they alone do not fit, InputLimitExceeded is raised."""
        if self.budget is None:
            return "".join(p.text for p in parts), []
        try:
            fitted = fit_parts(parts, self.input_room_bytes())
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
            raise ProviderFailure("call_failed", "the provider call failed")
        return content

    def _send_message_strict(self, user_message: str, temperature = 0) -> str:
        """Provider call that either returns usable text or raises ProviderFailure. Subclasses with a real provider
        override it (validation plus bounded re-asks); the default validates whatever _send_message returned."""
        self._enforce_budget(user_message)
        return self._require_text(self._send_message(user_message, temperature))

    def _chat_strict(self, user_message: str, call) -> str:
        """Shared strict provider call with bounded, optionally suppressed content retries.

        Ordinary calls retain the existing CONTENT_RETRY_DELAYS behavior.
        Structured single-request calls suppress nested retries without changing
        conversation-memory behavior or affecting concurrent execution contexts.
        """
        self.memory.append({"role": "user", "content": user_message})
        failure = None

        single = _STRICT_SINGLE_PROVIDER_REQUEST.get()
        content_retries = 0 if single else len(CONTENT_RETRY_DELAYS)
        transient_retries = 0 if single else len(TRANSIENT_RETRY_DELAYS)
        content_used = transient_used = 0

        def out_of_time(delay=0.0):
            left = remaining_seconds()
            return left is not None and left <= delay + 1.0

        while True:
            if out_of_time():
                self.memory.append({"role": "assistant", "content": ''})
                if current_ledger("candidate"):
                    raise ApplicationLimit("candidate_time_budget", "no time left for another request")
                raise ProviderFailure("deadline", "the wall-clock budget for this stage ended before the provider answered")
            try:
                provider = getattr(getattr(self, "resolved", None), "provider", None)
                timeout = float(getattr(provider, "timeout_seconds", 120))
                left = remaining_seconds()
                with _reservation(self):
                    content = bounded_call(call, timeout if left is None else min(timeout, left))
                    # Settle on the waiting side. A late SDK thread cannot charge the next candidate.
                    if isinstance(content, _Reply):
                        _report_usage(content.completion, getattr(self, "_usage_label", "") or "", content)
                        content = content.text
            except ApplicationLimit:
                self.memory.append({"role": "assistant", "content": ""})
                raise
            except TimeoutError:
                self.memory.append({"role": "assistant", "content": ""})
                raise ProviderFailure("deadline", "provider request timed out") from None
            except Exception as exc:
                traceback.print_exc()
                label, status, transient = describe_provider_exception(exc)
                print(f"Provider call failed: {label}" + (f" body={_body_prefix(exc)!r}" if status else ""), flush=True)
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
                raise ProviderFailure("call_failed", f"the provider call failed ({label})") from None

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
            return text

        self.memory.append({"role": "assistant", "content": ''})
        raise failure

    def query_text(self, user_message: str, temperature = 0) -> str:
        """STRICT text contract: non-empty text, or ProviderFailure. Use it wherever the reply is read as text (it is
        searched, concatenated or stored); legacy query(format='str') can hand back the error sentinel instead."""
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

    def query_json(self, user_message: str, temperature=0, expect=(dict, list)):
        """STRICT JSON contract: returns a parsed value whose type is in `expect`, or raises ModelResponseError.

        Never returns raw text, never guesses a structure out of plain lines, never uses eval(). A JSON document is
        parsed with json.loads, then (models often answer with Python literals such as single quotes or tuples) with
        ast.literal_eval. A provider failure, an empty reply, unparsable text, or a value of another type is an error.
        Callers decide whether to retry, skip the optional piece or fail the candidate; none can mistake text for data.
        """
        expect = tuple(expect) if isinstance(expect, (tuple, list)) else (expect,)
        wanted = " or ".join(t.__name__ for t in expect)

        failure_message = None
        for attempt in range(len(CONTENT_RETRY_DELAYS) + 1):
            if attempt:
                sleep(CONTENT_RETRY_DELAYS[attempt - 1])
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

            # Keep ProviderFailure behavior unchanged; only structured parsing/type
            # failures below are eligible for these re-asks.
            text = self._send_message_strict(retry_message, temperature)
            body = self._unfence(text)

            try:
                value = json.loads(body)
            except ValueError:
                try:
                    value = ast.literal_eval(body)
                except (ValueError, SyntaxError, MemoryError, RecursionError, TypeError):
                    failure_message = (
                        f"the model reply is not valid JSON "
                        f"(expected {wanted}, {len(text)} characters)"
                    )
                    continue

            if not isinstance(value, expect):
                failure_message = (
                    f"the model reply has the wrong JSON type: expected {wanted}, "
                    f"got {type(value).__name__}"
                )
                continue

            return value

        raise ModelResponseError(
            "the model reply remained unusable after "
            f"{len(CONTENT_RETRY_DELAYS) + 1} attempts "
            f"(expected {wanted}; {failure_message or 'invalid structured reply'})"
        ) from None

    def query_json_once(self, user_message: str, temperature=0, expect=(dict, list)):
        """Perform exactly one provider request and strictly parse its structured reply.

        No content retries, parsing retries, or type retries are performed here.
        The caller owns the aggregate retry budget.
        """
        expect = tuple(expect) if isinstance(expect, (tuple, list)) else (expect,)
        wanted = " or ".join(t.__name__ for t in expect)

        token = _STRICT_SINGLE_PROVIDER_REQUEST.set(True)
        try:
            text = self._send_message_strict(user_message, temperature)
        finally:
            _STRICT_SINGLE_PROVIDER_REQUEST.reset(token)

        body = self._unfence(text)

        try:
            try:
                value = json.loads(body)
            except ValueError:
                value = ast.literal_eval(body)
        except (ValueError, SyntaxError, MemoryError, RecursionError, TypeError):
            raise ModelResponseError(
                f"the model reply is not valid structured data "
                f"(expected {wanted}, {len(text)} characters)"
            ) from None

        if not isinstance(value, expect):
            raise ModelResponseError(
                f"the model reply has the wrong JSON type: expected {wanted}, "
                f"got {type(value).__name__}"
            )

        return value

    def query(self, user_message: str, temperature = 0, format='json') -> str:
        """Legacy, lenient: with format='json' the reply may come back as raw text or a list of lines when it cannot be
        parsed. Use query_json() wherever the result is consumed as a structure; keep this only for callers that
        check the type themselves."""
        result = self._send_message(user_message, temperature)
        if format == 'str':
            return result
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
            response = send(model=self.model, messages=messages, options=options)
            prompt, output = response.get("prompt_eval_count"), response.get("eval_count")
            usage = (None if prompt is None and output is None else
                     SimpleNamespace(prompt_tokens=prompt, completion_tokens=output))
            return _Reply(SimpleNamespace(usage=usage), response['message']['content'], messages,
                          response['message'].get("thinking"))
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
    unless the provider says otherwise, and parameters are sent exactly as configured (never silently dropped or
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
                              max_retries=model.provider.max_retries, timeout=model.provider.timeout_seconds,
                              **({'default_headers': {'Authorization': 'Bearer'}} if keyless else {}))
        super().__init__(task, model_name=model.model_id)

    def _request_params(self, temperature):
        params = dict(self.resolved.extra_params)
        for key, value in (getattr(self, '_param_overrides', {}) or {}).items():
            if key in params:                      # never send a parameter the model does not declare
                params[key] = value
        if self.resolved.temperature_mode == 'pass':
            params['temperature'] = temperature
        elif self.resolved.temperature_mode == 'fixed':
            params['temperature'] = self.resolved.temperature_value
        return params

    def _send_message_strict(self, user_message, temperature=0):
        self._enforce_budget(user_message)

        def call():
            provider = getattr(self.resolved, 'provider', None)
            if provider:
                _wait_for_slot(provider.id, getattr(provider, 'requests_per_minute', 0) or 0)
            extra = {}
            left = remaining_seconds()
            if left is not None:                       # never wait longer than the stage has left
                extra['timeout'] = max(0.001, min(float(getattr(getattr(self.resolved, 'provider', None), 'timeout_seconds', 120.0)), left))
            messages = self._drop_empty_system(self._truncate_history(self.memory))
            completion = self._client.chat.completions.create(
                messages=messages,
                model=self.model,
                **self._request_params(temperature),
                **extra
            )
            choices = getattr(completion, 'choices', None)
            message = choices[0].message if choices else None
            return _Reply(completion, getattr(message, "content", None), messages,
                          getattr(message, "reasoning_content", None) or getattr(message, "reasoning", None))
        return self._chat_strict(user_message, call)

    def _send_message(self, user_message, temperature=0):
        """Legacy contract (query() with format 'str'/'json'/'dict'): the error sentinel on any provider failure."""
        try:
            return self._send_message_strict(user_message, temperature)
        except ProviderFailure:
            return PROVIDER_ERROR_TEXT
