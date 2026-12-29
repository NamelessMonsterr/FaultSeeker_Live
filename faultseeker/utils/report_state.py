"""Presentation-only lifecycle. No scheduling, retries, credentials or provider calls."""
import json
from datetime import datetime, timezone


def public_issue(value):
    """Keep only an allowlisted category and a validated Unix timestamp."""
    if not isinstance(value, dict) or value.get("status") != 429:
        return None
    issue = {"status": 429, "kind": "rate_limited"}
    if value.get("kind") == "usage_limit_reached":
        issue["kind"] = "usage_limit_reached"
        reset = value.get("resets_at")
        if type(reset) is int and 946684800 <= reset < 4102444800:
            issue["resets_at"] = reset
            issue["reset_utc"] = datetime.fromtimestamp(reset, timezone.utc).isoformat()
    return issue


def describe_failure(exc, status):
    """Reporting must never change the exception path or copy provider text."""
    if status != 429:
        return None
    fallback = {"status": 429, "kind": "rate_limited"}
    for source in ("body", "response"):
        try:
            data = exc.body if source == "body" else exc.response.text
            if isinstance(data, (bytes, str)) and len(data) <= 65536:
                data = json.loads(data)
            if not isinstance(data, dict):
                continue
            detail = data.get("error", data)
            if isinstance(detail, dict) and "usage_limit_reached" in (detail.get("type"), detail.get("code")):
                issue = public_issue(dict(status=429, kind="usage_limit_reached",
                                          resets_at=detail.get("resets_at", data.get("resets_at"))))
                if "resets_at" in issue:
                    return issue
                fallback = issue
        except Exception:
            continue
    return fallback


def pause_reason(coverage, issue):
    code = coverage.get("stop_reason")
    if code == "provider_outage":
        if issue and issue["kind"] == "usage_limit_reached":
            return "Provider usage limit reached"
        if issue:
            return "Provider rate limit reached"
        return "Repeated provider failures"
    return {"candidate_time_budget": "Candidate time limit reached",
            "candidate_token_budget": "Candidate token limit reached",
            "run_token_budget": "Run token limit reached",
            "ranking_reserve": "Ranking reserve reached"}.get(code, "Analysis paused")


def state(coverage, *, ranked, unranked, ranking_problem, rank_stop, diagnostic):
    """Derive one outcome for summary, stepper and report. Process state stays independent."""
    cov = coverage or {}
    paused = bool(cov.get("resume_at"))
    issue = public_issue(diagnostic) if (cov.get("stop_reason") == "provider_outage" or paused or cov.get("limited")) else None
    if paused:
        ranking = "skipped"
    elif rank_stop:
        ranking = "stopped"
    elif ranked:
        ranking = "partial" if ranking_problem else "ranked"
    elif cov.get("status") == "no_candidates":
        ranking = "not_required"
    elif unranked or ranking_problem:
        ranking = "unavailable"
    else:
        ranking = "not_required"
    if paused:
        outcome = "paused"
    elif rank_stop:
        outcome = "stopped"
    elif cov.get("status") == "no_candidates":
        outcome = "no_candidates"
    elif (cov.get("limited") or cov.get("evidence_limited") or cov.get("blocked_count")
          or cov.get("pending_count") or cov.get("failed_count") or cov.get("omitted_count")
          or cov.get("status") == "limited" or ranking in ("partial", "unavailable")
          or cov.get("analyzed", 0) < cov.get("candidates", 0)):
        outcome = "limited"
    else:
        outcome = "complete" if coverage else "unknown"
    # Two axes, never conflated: overall coverage (report_status, honest LIMITED for
    # 1-of-53) and requested-scope completion (scope_status). A filtered run whose
    # requested scope completed is clean on its own axis without a COMPLETE badge.
    scope = cov.get("request_scope") if isinstance(cov.get("request_scope"), dict) else None
    requested_complete = bool(scope and scope.get("requested")
                              and scope.get("completed") == scope.get("requested")
                              and not cov.get("pending_count") and not cov.get("failed_count"))
    result = {"report_status": outcome, "ranking_status": ranking,
              "requested_complete": requested_complete if scope else None,
              "scope_status": ("requested_complete" if requested_complete else
                               "requested_incomplete" if scope else "unscoped")}
    if paused:
        result["pause_reason"] = pause_reason(cov, issue)
    if issue:
        result["provider_issue"] = issue
    return result
