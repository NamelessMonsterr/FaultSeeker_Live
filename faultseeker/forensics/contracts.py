"""Typed reply contracts for the Stage 1 forensics model calls.

Each contract turns one model reply into a validated value or raises. A provider failure (ProviderFailure) and an unusable
reply (ForensicsModelError) are never converted into an empty victim list or a clean address classification. The agents'
structured-reply budget (query_json) is used exactly once per operation: there is no retry loop around it here.
"""
from typing import Dict, List

from faultseeker.utils.agent import ModelResponseError

ZERO_ADDRESS = "0x" + "0" * 40


class ForensicsModelError(RuntimeError):
    """A Stage 1 model reply stayed unusable after the agent's own structured-reply attempts.

    The message names the operation and the problem, never the reply itself (nothing the model echoed can leak)."""

    def __init__(self, operation: str, problem: str):
        super().__init__(f"Stage 1 {operation}: the model reply was unusable ({problem})")
        self.operation = operation


def _as_list(reply, operation: str) -> list:
    """The reply as a list. A model that wraps the list in an object (`{"roles": [...]}`) is understood when the object
    carries exactly one list; an object with no single list of results is still unusable, never silently empty."""
    if isinstance(reply, (list, tuple)):
        return list(reply)
    if isinstance(reply, dict):
        lists = [value for value in reply.values() if isinstance(value, (list, tuple))]
        if len(lists) == 1:
            return list(lists[0])
        raise ForensicsModelError(operation, "the reply was an object without one list of results")
    raise ForensicsModelError(operation, f"the reply was a {type(reply).__name__}, not a list")


def ask_list(agent, prompt: str, operation: str) -> list:
    """The reply as a JSON/Python-literal LIST. ProviderFailure passes through; anything else unusable is a ForensicsModelError.

    A single model reply that wraps the list in an object used to end a whole run (address role classification returned
    `{"roles": [...]}` and the run died after four attempts); the wrapper is unwrapped here instead."""
    try:
        reply = agent.query_json(prompt, expect=(list, tuple, dict))
    except ModelResponseError as exc:
        from faultseeker.utils.agent import ProviderFailure
        if isinstance(exc, ProviderFailure):
            raise
        raise ForensicsModelError(operation, str(exc)[:160]) from None
    return _as_list(reply, operation)


def parse_victims(reply: list | dict, balance_change: Dict[str, dict]) -> List[str]:
    """Addresses of the reply that are in the balance-change summary (matched case-insensitively, returned as keyed there),
    excluding the zero address and duplicates. Every entry must be a known address string; an explicit [] is a valid answer."""
    if isinstance(reply, dict):
        arrays = [value for value in reply.values() if isinstance(value, list)]
        if len(arrays) != 1:
            raise ForensicsModelError("victim identification", "expected exactly one results array")
        reply = arrays[0]
    if not isinstance(reply, list):
        raise ForensicsModelError("victim identification", "expected a JSON array")
    by_lower = {str(k).lower(): k for k in balance_change}
    out: List[str] = []
    for item in reply:
        if not isinstance(item, str) or item.lower() not in by_lower:
            raise ForensicsModelError("victim identification", "entry is not a balance-change address")
        key = by_lower[item.lower()]
        if key and key.lower() != ZERO_ADDRESS and key not in out:
            out.append(key)
    return out


def parse_roles(reply: list, operation: str = "address role classification") -> List[str]:
    """The role strings of the reply. A non-empty list without any usable text entry is unusable, not 'no roles'."""
    roles = [item.strip() for item in reply if isinstance(item, str) and item.strip()]
    if reply and not roles:
        raise ForensicsModelError(operation, "the list holds no role text")
    return roles


def is_flagged(roles: List[str]) -> bool:
    """True when the reply says the address is unknown or potentially vulnerable (case-insensitive: 'Vulnerable' counts)."""
    lowered = {r.casefold() for r in roles}
    return "unknown" in lowered or "vulnerable" in lowered
