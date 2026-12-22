"""Share the classify lane order across victim identification and every role batch."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from faultseeker.forensics.contracts import ForensicsModelError
from faultseeker.providers import load_registry, ProviderConfigError
from faultseeker.utils.agent import (InputLimitExceeded, ProviderFailure, deadline,
                                     logical_call, pace, provider_stage, remaining_seconds, stage_attempt, _attempt_seconds)
from faultseeker.utils.utils import build_agent


class ClassifyProvidersDegraded(ProviderFailure):
    """Every eligible classify lane failed in this stage."""


@dataclass
class _LaneState:
    primary: str
    remaining: list
    clients: dict = field(default_factory=dict)

    def client(self, original, model, operation):
        if model == self.primary:
            return original
        # Reuse the transport across role batches, keeping victim and role histories separate.
        key = (model, operation)
        if key not in self.clients:
            self.clients[key] = build_agent("", model)
        client = self.clients[key]
        client._usage_label = getattr(original, "_usage_label", "stage1:classify")
        return client


_lanes = ContextVar("classify_lanes", default=None)


@contextmanager
def classification_lanes(primary):
    order = load_registry().analysis_lanes(primary)
    token = _lanes.set(_LaneState(order[0], order))
    try:
        yield
    finally:
        _lanes.reset(token)


class ResizeRoles(ProviderFailure):
    """No lane finished the whole batch after the terse retry."""


def _model_limit(client):
    budget = getattr(client, "budget", None)
    params = getattr(getattr(client, "resolved", None), "extra_params", {})
    limit = budget.output_reserve_tokens if budget else float("inf")
    configured = params.get("max_completion_tokens", params.get("max_tokens", limit))
    return min(limit, configured)


def _retry_cap(client, used):
    larger = min(used * 2, 8192, _model_limit(client))
    return larger if larger > used else None


@logical_call()
def classify_call(original, operation, prompt, output_cap, invoke, *, batch_size=1, retry_prompt=None):
    """Retry only the unfinished operation. Keep responsive lanes available for later batches."""
    state = _lanes.get()
    standalone = state is None
    if standalone:
        # Direct fund-flow and role callers have no enclosing AddressClassifier.run.
        primary = getattr(getattr(original, "resolved", None), "id", None)
        if primary:
            with provider_stage("classify"), classification_lanes(primary):
                return classify_call(original, operation, prompt, output_cap, invoke, batch_size=batch_size,
                                     retry_prompt=retry_prompt)
        # Unregistered agents still use the per-operation retry policy.
        model = getattr(original, "model", "")
        state = _LaneState(model, [model])
    lanes = state.remaining.copy()
    roles = operation == "address_roles"
    unfinished = False
    retry_cap = None
    while lanes:
        left = remaining_seconds()
        if left is not None and left <= 0:
            raise ProviderFailure("deadline", "Stage 1 deadline reached during classify")
        model = lanes[0]
        next_cap = None
        at_limit = False
        try:
            client = state.client(original, model, operation)
            pace(client)
            left = remaining_seconds()
            if left is not None and left <= 0:
                raise ProviderFailure("pacing_deadline", "Stage 1 deadline reached while pacing")
            # Leave each untried lane a share even after a long collect or trace.
            seconds = _attempt_seconds(None)
            if left is not None:
                # Even a single configured lane must not spend a whole short stage.
                shares = max(2, len(lanes)) if lanes[0] == state.primary else len(lanes)
                seconds = min(seconds, left / shares)
            text = retry_prompt if retry_cap is not None and retry_prompt is not None else prompt
            with (stage_attempt("classify", model, operation, prompt_chars=len(text),
                                output_cap=retry_cap or output_cap, batch_size=batch_size) as metrics, deadline(seconds)):
                # An earlier completion must not become input for the next independent batch.
                if getattr(client, "memory", None):
                    client.memory = client.memory[:1]
                limit = _model_limit(client)
                metrics["output_cap"] = min(metrics["output_cap"], limit)
                metrics["_model_limit"] = metrics["output_cap"] == limit
                if remaining_seconds() <= 0:
                    raise ProviderFailure("deadline", "provider setup timed out")
                try:
                    result = invoke(client, text) if retry_prompt is not None else invoke(client)
                except ForensicsModelError:
                    at_limit = metrics["_model_limit"] and metrics["completion_tokens"] == metrics["output_cap"]
                    metrics.setdefault("reason", "invalid_response")
                    raise
                except ProviderFailure as exc:
                    if exc.kind in ("output_limit", "truncated", "verbosity"):
                        if remaining_seconds() <= 0:
                            raise ProviderFailure("deadline", "provider request timed out") from None
                        at_limit = metrics["_model_limit"]
                        if retry_cap is None:
                            if roles:
                                if exc.kind in ("verbosity", "truncated"):
                                    next_cap = metrics["output_cap"]
                            else:
                                next_cap = _retry_cap(client, metrics["output_cap"])
                    raise  # let stage_attempt record the first failure before retrying
                return result
        except InputLimitExceeded:
            raise
        except (ProviderFailure, ForensicsModelError, ProviderConfigError) as exc:
            if getattr(exc, "kind", None) in ("call_budget", "workers_busy", "pacing_deadline"):
                raise
            if getattr(exc, "kind", None) == "unsupported_format":
                # The client disabled the optional format. Keep the same prompt
                # and cap, recording both requests against the shared budget.
                continue
            if next_cap is not None:
                retry_cap = next_cap
                continue  # recompute the time bound without retiring this model
            if roles and getattr(exc, "kind", None) in ("verbosity", "truncated") and retry_cap is not None:
                unfinished = True
            if standalone:
                if unfinished and batch_size > 1:
                    raise ResizeRoles("verbosity", "Retry a smaller role batch") from exc
                raise  # preserve the direct caller's typed model/provider failure
            retry_cap = None
            lanes.pop(0)
            # Content failures exhaust this batch, not the transport. Prefer
            # the next lane, keeping this one available for later batches.
            if roles and (isinstance(exc, ForensicsModelError)
                          or getattr(exc, "kind", None) in ("verbosity", "truncated", "output_limit")):
                state.remaining.remove(model)
                state.remaining.append(model)
            elif not at_limit:
                state.remaining.remove(model)
            elif not lanes:
                raise
            if not lanes:
                if unfinished and batch_size > 1 and state.remaining:
                    raise ResizeRoles("verbosity", "Retry a smaller role batch") from exc
                raise ClassifyProvidersDegraded(
                    "all_providers_degraded", f"All classify providers failed during {operation}. {str(exc)[:180]}"
                ) from None
