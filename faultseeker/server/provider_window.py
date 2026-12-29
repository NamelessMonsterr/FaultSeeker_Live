"""Provider quota-window awareness.

The server-held Codex proxy key draws on a rolling quota window (history:
~370k tokens / 5h; one test records ~957k spent in a window without a 429, so
the size is operator configuration, never a hard-coded truth). Two layers:

- reactive (agent/analyzer): a usage_limit_reached 429 pauses the run with the
  provider reset time instead of burning candidates;
- proactive (here): estimate window spend from local run metas, shrink the
  run cap to the estimated remainder, and refuse admission only when the
  provider itself reported a future reset or nothing usable remains.

Config: FAULTSEEKER_PROVIDER_WINDOW_TOKENS (default 370000 for the server-held
codex_proxy key; 0 disables), FAULTSEEKER_PROVIDER_WINDOW_SECONDS (18000),
FAULTSEEKER_PROVIDER_WINDOW_PROVIDER (codex_proxy).
"""
import os
import time


class WindowExhaustedError(Exception):
    def __init__(self, resets_at=None):
        super().__init__("Provider usage window exhausted")
        self.resets_at = resets_at


def _int_env(name, default):
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


def window_config():
    return {
        "window_tokens": _int_env("FAULTSEEKER_PROVIDER_WINDOW_TOKENS", 370000),
        "window_seconds": _int_env("FAULTSEEKER_PROVIDER_WINDOW_SECONDS", 18000),
        "provider": os.environ.get("FAULTSEEKER_PROVIDER_WINDOW_PROVIDER", "codex_proxy"),
    }


def estimate_window(metas, *, now=None, window_tokens, window_seconds, provider="codex_proxy"):
    """Estimated remaining window tokens from local run metas (server key only)."""
    now = time.time() if now is None else now
    spent = 0
    resets_at = None
    for meta in metas or []:
        if not isinstance(meta, dict):
            continue
        summary = meta.get("summary") if isinstance(meta.get("summary"), dict) else {}
        issue = summary.get("provider_issue") if isinstance(summary, dict) else None
        if isinstance(issue, dict) and issue.get("kind") == "usage_limit_reached":
            reset = issue.get("resets_at")
            if type(reset) is int and reset > now:
                resets_at = max(resets_at or 0, reset)
        if meta.get("provider") != provider or meta.get("key_source") != "server":
            continue
        created = meta.get("created_at")
        if not isinstance(created, (int, float)) or created < now - window_seconds:
            continue
        tokens = meta.get("tokens_total")
        if type(tokens) is int and tokens > 0:
            spent += tokens
        unconfirmed = summary.get("run_unconfirmed_reserve") if isinstance(summary, dict) else None
        if type(unconfirmed) is int and unconfirmed > 0:
            spent += unconfirmed
    return {
        "window_tokens": window_tokens,
        "window_seconds": window_seconds,
        "spent_tokens": spent,
        "remaining_tokens": max(0, window_tokens - spent),
        "resets_at": resets_at,
        "estimated": True,
    }
