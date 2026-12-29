"""Normalizes raw pipeline output into the shape the frontend renders, flagging unusable output."""
import json
import re
from typing import Any, Dict, List, Optional

from faultseeker.utils.evidence import is_error_sentinel, normalize_evidence
from faultseeker.utils.usage_report import breakdown
from faultseeker.utils.coverage_audit import reconcile, omission_notice
from faultseeker.utils.report_state import state as report_state
from faultseeker.utils.identity import IdentityError, resolve_identity

from . import settings

ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
FUNCTION_KEY_RE = re.compile(r"^\S+_0x[0-9a-fA-F]{40}$")


def _split_key(key: str):
    name, sep, addr = str(key).rpartition("_")
    if sep and ADDRESS_RE.match(addr):
        return name or addr, addr.lower()
    return str(key), ""


def _as_evidence(value) -> List[str]:
    """Readable evidence text for a model-supplied value (see utils.evidence): never a JSON dump of an object."""
    return normalize_evidence(value)[0]


def _flatten_ranking(value) -> List[str]:
    if isinstance(value, str):
        return []  # e.g. "An error occurred." from a failed model call
    if isinstance(value, dict):
        value = list(value.keys())
    if not isinstance(value, (list, tuple)):
        return []
    out = []
    for item in value:
        if isinstance(item, str) and item.strip():
            out.append(item.strip())
        elif isinstance(item, dict):
            name = item.get("function") or item.get("name")
            if name:
                out.append(str(name))
    return out


def _shown(text: str, limit: int = 48) -> str:
    """A model-supplied name made safe and short enough to put in a warning."""
    text = "".join(c for c in str(text) if c.isprintable())[:limit]
    return text


def _short_identity(identity) -> str:
    """`function@0x1234567890...` -> `function@0x123456…7890` for a warning line (model-independent, bounded)."""
    name, _, address = str(identity).partition("@")
    name = _shown(name, 40)
    return f"{name}@{address[:8]}…{address[-4:]}" if len(address) > 14 else f"{name}@{_shown(address, 20)}"


def _undecorated(name: str) -> str:
    """A function name without the trace's brace decoration (`receive{value: 1}` -> `receive`)."""
    return str(name).split("{", 1)[0].strip()


def _match_ranked(entry: str, findings: Dict[str, Any], by_name: Dict[str, List[str]]):
    """Resolves one ranking entry to the key of an ACCEPTED finding. Returns (key, why): key is None when it cannot be
    resolved, and why says exactly why. The entry must name exactly one accepted finding: nothing is invented.

    Any spelling with an address (complete key, abbreviated `0x45e1…148b`, `swap@0xaddr`, `swap::0xaddr`, quoted, `Contract.swap_0x…`,
    `swap(address)_0x…`) goes through the shared identity rule: function-name case is preserved, only the address is
    case-insensitive, and ambiguity is rejected. A bare function name (no address; `swap`, `Contract.swap`, `swap(address,uint256)`)
    is accepted only when it identifies ONE accepted finding."""
    try:
        return resolve_identity(entry, list(findings)), ""
    except IdentityError as exc:
        if exc.kind == "ambiguous":
            return None, f"matches {exc.count} analyzed functions"
        if exc.kind in ("unknown", "too_short"):
            return None, "not an analyzed function"
    cleaned = entry.strip().strip("`'\"").strip()
    cleaned = re.sub(r"\s*\([^)]*\)\s*$", "", cleaned)             # swap(address,uint256) -> swap
    if "." in cleaned:
        cleaned = cleaned.rsplit(".", 1)[1]                              # Contract.swap -> swap
    matches = by_name.get(cleaned, [])
    if not matches:
        # `cast` renders a payable call as `receive{value: 123...}`: a bare `receive` names it when exactly one analyzed
        # function has that name before the brace decoration (run 21d3716a67e247c9 on celo was left unranked by this).
        matches = [key for name, keys in by_name.items() if _undecorated(name) == cleaned for key in keys]
    if len(matches) == 1:
        return matches[0], ""
    if len(matches) > 1:
        return None, f"matches {len(matches)} analyzed functions"
    return None, "not an analyzed function"


_COVERAGE_STATUS = ("no_candidates", "complete", "limited")


def _count(value) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


LIMITS = ("candidate_token_budget", "run_token_budget", "candidate_time_budget", "ranking_reserve")


def _coverage(raw_cov) -> Any:
    """The coverage block the UI shows, or None when absent/malformed. Lists are reduced to counts."""
    if not isinstance(raw_cov, dict) or raw_cov.get("status") not in _COVERAGE_STATUS:
        return None
    if not isinstance(raw_cov.get("candidates"), int) or isinstance(raw_cov.get("candidates"), bool):
        return None
    omitted = raw_cov.get("omitted")
    failed = raw_cov.get("failed")
    resume_at = raw_cov.get("resume_at")
    stop = {}
    if raw_cov.get("stop_reason") in ("provider_outage", *LIMITS):
        stop = dict(stop_reason=raw_cov["stop_reason"], stopped_at=_shown(raw_cov.get("stopped_at", ""), 256),
                      remaining_candidates=_count(raw_cov.get("remaining_candidates")))
    limits = raw_cov.get("limit_stops")
    if isinstance(limits, dict):
        stop["limit_stops"] = {_shown(i, 256): kind for i, kind in limits.items()
                               if isinstance(i, str) and kind in LIMITS}
    if raw_cov.get("limit_scope") == "individual" and stop.get("limit_stops"):
        stop["limit_scope"] = "individual"
        first = raw_cov.get("first_limit_identity")
        if isinstance(first, str) and first in stop["limit_stops"]:
            stop["first_limit_identity"] = first
    pending = raw_cov.get("pending")
    if isinstance(pending, list):
        stop["pending_count"] = len(pending)
    return {**stop, **({"resume_at": _shown(resume_at, 256), "pending_count": stop.get("pending_count", stop.get("remaining_candidates", 0))}
               if isinstance(resume_at, str) and resume_at else {}),
            "status": raw_cov["status"], "limited": raw_cov.get("limited") is True, "candidates": _count(raw_cov.get("candidates")),
            "selected": _count(raw_cov.get("selected")), "analyzed": _count(raw_cov.get("analyzed")),
            "omitted_count": len(omitted) if isinstance(omitted, list) else 0,
            "failed_count": len(failed) if isinstance(failed, list) else 0,
            "evidence_limited": raw_cov["evidence_limited"] if isinstance(raw_cov.get("evidence_limited"), bool) else None,
            "reduced_count": _count(raw_cov.get("reduced_count")), "source_missing_count": _count(raw_cov.get("source_missing_count")),
            "selection_rejected": _count(raw_cov.get("selection_rejected")),
            "selection_replies_ignored": _count(raw_cov.get("selection_replies_ignored"))}


_EXECUTION = ("completed", "failed", "omitted", "pending")
_EVIDENCE = ("complete", "reduced", "source_missing", "reduced_source_missing", "not_analyzed")


def _is_reduction(reason) -> bool:
    return "input budget" in str(reason) or "model input limit" in str(reason)


def _short_addr(address: str) -> str:
    return f"{address[:8]}…{address[-4:]}" if ADDRESS_RE.match(address) else _shown(address, 14)


def _functions(raw_list) -> List[Dict[str, Any]]:
    """Per-function results for the report: execution outcome and evidence adequacy kept apart, reductions as readable counts."""
    out: List[Dict[str, Any]] = []
    if not isinstance(raw_list, list):
        return out
    for item in raw_list:
        if not isinstance(item, dict) or item.get("execution") not in _EXECUTION or item.get("evidence") not in _EVIDENCE:
            continue
        function, address = item.get("function"), item.get("address")
        if not (isinstance(function, str) and function and isinstance(address, str)):
            continue
        record = {"function": _shown(function, 80), "address": address.lower() if ADDRESS_RE.match(address) else "",
                  "execution": item["execution"], "evidence": item["evidence"], "reductions": []}
        if isinstance(item.get("reason"), str) and item["reason"].strip():
            record["reason"] = _shown(item["reason"], 200)
        for r in (item.get("reductions") or [])[:12] if isinstance(item.get("reductions"), list) else []:
            if isinstance(r, dict) and isinstance(r.get("section"), str) and isinstance(r.get("step"), str):
                record["reductions"].append({"step": _shown(r["step"], 40), "section": _shown(r["section"], 80),
                                             "tier": _shown(str(r.get("tier", "")), 20), "action": "omitted" if r.get("action") == "omitted" else "shortened",
                                             "original_bytes": _count(r.get("original_bytes")), "kept_bytes": _count(r.get("kept_bytes"))})
        if item["execution"] == "failed" and isinstance(item.get("failure"), str):
            record["failure"] = _shown(item["failure"], 240)
        if item.get("stop_reason") in LIMITS:
            record["stop_reason"] = item["stop_reason"]
        out.append(record)
    return out


def _accounting(function_results, coverage):
    """Every candidate accounted for individually: analyzed, failed or omitted, each with its own reason, so the counts add up
    to the candidate total and nothing disappears behind a "limited" label."""
    items = []
    for item in (function_results if isinstance(function_results, list) else []):
        if not isinstance(item, dict):
            continue
        identity = item.get("identity")
        if not isinstance(identity, str):
            continue
        disposition = item.get("execution") if item.get("execution") in _EXECUTION else "omitted"
        reason = item.get("reason") if isinstance(item.get("reason"), str) else None
        if disposition == "failed" and isinstance(item.get("failure"), str):
            reason = item["failure"]
        if disposition == "completed" and isinstance(item.get("evidence"), str) and item["evidence"] != "complete":
            reason = f"analyzed; evidence {item['evidence']}"
        stop = (coverage or {}).get("limit_stops", {}).get(_shown(identity, 256))
        items.append({"identity": _short_identity(identity), "disposition": disposition,
                      **({"stop_reason": stop} if stop else {}),
                      "reason": _shown(reason, 160) if reason else ("analyzed" if disposition == "completed" else "not analyzed")})
    if not coverage:
        return None
    return {"candidates": coverage["candidates"], "analyzed": coverage["analyzed"], "failed": coverage["failed_count"],
            "omitted": coverage["omitted_count"], "items": items}


def _plural(n: int, one: str, many: str) -> str:
    return one if n == 1 else many


def _candidate_order(value) -> Optional[Dict[str, Any]]:
    """What the run was told to attempt first, and the order of the groups it used. Nothing is invented here."""
    if not isinstance(value, dict):
        return None
    first = [str(i) for i in (value.get("first") or []) if isinstance(i, str) and i.strip()]
    groups = [str(g) for g in (value.get("groups") or []) if g in ("pattern", "implementation", "selected")]
    if not first and not groups:
        return None
    return {"first": first, "groups": groups}


def _resource_summary(raw):
    """Keep missing counters unknown for saved reports from earlier versions."""
    keys = ("run_token_limit", "run_tokens_used", "run_unconfirmed_reserve",
            "ranking_reserve_tokens", "ranking_phase_tokens", "analysis_jobs_started")
    values = {k: raw[k] for k in keys if type(raw.get(k)) is int and raw[k] >= 0}
    values.update(breakdown(raw.get("usage_report"), values.get("run_tokens_used")))
    if all(k in values for k in keys[:3]):
        remaining = max(0, values["run_token_limit"] - values["run_tokens_used"]
                        - values["run_unconfirmed_reserve"])
        values["remaining"] = remaining
        if all(k in values for k in keys[3:5]):
            protected = min(remaining, max(0, values["ranking_reserve_tokens"] - values["ranking_phase_tokens"]))
            values.update(unused_ranking_reserve=protected, unallocated=remaining - protected)
    return values


def _waiting(status) -> str:
    cause = status["pause_reason"]
    if cause == "Repeated provider failures":
        cause += " (provider outage)"
    return cause + ". Awaiting resume."


def normalize(raw: Dict[str, Any], *, model_errors: int = 0, requested=()) -> Dict[str, Any]:
    warnings: List[str] = []
    potential = raw.get("potentially_vulnerable_functions") or {}
    if not isinstance(potential, dict):
        potential = {}

    # Accept findings: a valid identity and readable evidence. Junk is counted and surfaced, never promoted.
    findings: Dict[str, List[str]] = {}
    canonical: Dict[tuple, str] = {}
    bad_identity = no_evidence = dropped_items = 0
    for key, value in potential.items():
        if not (isinstance(key, str) and FUNCTION_KEY_RE.match(key)):
            bad_identity += 1
            continue
        texts, dropped = normalize_evidence(value)
        dropped_items += dropped
        if not texts:
            no_evidence += 1
            continue
        name, addr = _split_key(key)
        if (name, addr) in canonical:
            findings[canonical[(name, addr)]].extend(texts)
        else:
            canonical[(name, addr)] = key
            findings[key] = list(texts)
    by_name: Dict[str, List[str]] = {}
    for key in findings:
        by_name.setdefault(_split_key(key)[0], []).append(key)

    ranked_keys = _flatten_ranking(raw.get("ranked_suspicious_functions"))
    ranking, used, dropped = [], set(), []
    provider_error_leftovers = 0
    for key in ranked_keys:
        real, why = _match_ranked(key, findings, by_name)
        if not real:
            if not key.strip() or is_error_sentinel(key):
                provider_error_leftovers += 1
            else:
                dropped.append((key, why))
            continue
        if real in used:
            continue
        used.add(real)
        name, addr = _split_key(real)
        ranking.append({"rank": len(ranking) + 1, "function": name, "address": addr, "evidence": findings[real]})

    candidates = []
    for key, ev in findings.items():
        if key in used:
            continue
        name, addr = _split_key(key)
        candidates.append({"function": name, "address": addr, "evidence": ev})

    # Collapse verbatim repeats only. Preserve different wording and all original raw records.
    for finding in ranking + candidates:
        texts = finding["evidence"]
        unique = list(dict.fromkeys(texts))
        if len(unique) != len(texts):
            finding["duplicate_notes"] = len(texts) - len(unique)
            finding["evidence"] = unique

    # Join accepted scores by exact identity without changing the model's ordering.
    functions = raw.get("function_results")
    if isinstance(functions, list):
        scores = {item.get("identity"): item["confidence_scores"] for item in functions
                  if isinstance(item, dict) and isinstance(item.get("identity"), str)
                  and item.get("execution") == "completed" and isinstance(item.get("confidence_scores"), list)}
        for finding in ranking + candidates:
            values = scores.get(f"{finding['function']}@{finding['address']}", [])
            if values and all(type(v) in (int, float) and 0 < v <= 1 for v in values):
                if len(values) == 1:
                    finding["confidence_score"] = values[0]
                else:
                    finding["confidence_scores"] = values

    problem = raw.get("ranking_problem")
    problem = _shown(problem, 200) if isinstance(problem, str) and problem.strip() else ""
    if dropped or provider_error_leftovers:
        total_dropped = len(dropped) + provider_error_leftovers
        shown = "; ".join(f"'{_shown(k)}' ({why})" for k, why in dropped[:3])
        remaining = total_dropped - min(len(dropped), 3)
        more = f"; and {remaining} more" if remaining > 0 else ""
        detail = f": {shown}{more}" if shown else ""
        warnings.append(f"{total_dropped} ranking entr{'y was' if total_dropped == 1 else 'ies were'} "
                        f"not valid function names and were left out{detail}.")
    # Coverage: what was analyzed, and what a missing finding can and cannot mean.
    coverage = _coverage(raw.get("coverage"))
    rows = raw.get("function_results")
    rows = [r for r in rows if isinstance(r, dict) and isinstance(r.get("identity"), str)
            and r.get("execution") in _EXECUTION] if isinstance(rows, list) else []
    if coverage:
        order = raw.get("candidate_order")
        explicit = order.get("only") if isinstance(order, dict) else None
        explicit = explicit if isinstance(explicit, list) else requested
        identities = {i.strip() for i in (explicit or ()) if isinstance(i, str) and i.strip()}
        if identities:
            rows = [dict(r, omission_cause="request_scope", reason="Outside the requested scope.")
                    if r["execution"] == "omitted" and r["identity"] not in identities else r for r in rows]
        warnings.extend(reconcile(coverage, raw["coverage"], rows, identities))
        coverage["blocked_count"] = len(coverage.get("limit_stops", {}))
        raw_cov = raw["coverage"]
        if "pre_scope_only_count" in raw_cov and coverage.get("request_scope"):
            coverage["pre_scope_only_count"] = _count(raw_cov["pre_scope_only_count"])
        if "remaining_groups" in raw_cov:
            coverage["remaining_groups"] = _count(raw_cov["remaining_groups"])
        if coverage.get("resume_at"):
            pending = coverage["pending_count"]
            if "remaining_groups" not in coverage and coverage.get("remaining_candidates", pending) != pending:
                coverage["reported_remaining_legacy"] = coverage["remaining_candidates"]
            coverage["remaining_candidates"] = pending
    status = report_state(coverage, ranked=bool(ranking), unranked=bool(candidates),
                          ranking_problem=bool(problem), rank_stop=raw.get("run_stop_reason") == "run_token_budget",
                          diagnostic=raw.get("provider_issue"))
    if coverage:
        coverage["report_status"] = status["report_status"]
        coverage["scope_status"] = status.get("scope_status")
        coverage["requested_complete"] = status.get("requested_complete")
    skipped = status["ranking_status"] == "skipped"
    if status["ranking_status"] == "stopped":
        warnings.append("Final ranking stopped at the run token limit. Observations are unranked.")
        ranking = [dict(c, rank=None, unranked=True) for c in ranking + candidates]
        candidates = []
    elif skipped:
        warnings.append("Final ranking was skipped because analysis paused." +
                        (" Observations are unranked." if candidates or ranking else ""))
        ranking = [dict(c, rank=None, unranked=True) for c in ranking + candidates]
        candidates = []
    elif not ranking and candidates:
        if problem:
            reason = f" Reason: {problem.rstrip('.')}."
        elif not ranked_keys:
            reason = " Reason: the ranking reply was empty or not a list of function names."
        else:
            reason = f" Reason: none of its {len(ranked_keys)} entries matched an analyzed function."
        warnings.append("The model did not return a usable ranking, so candidates are shown unranked." + reason)
        ranking = [dict(c, rank=None, unranked=True) for c in candidates]
        candidates = []
    elif problem:
        warnings.append(f"The ranking request could not be used: {str(problem).strip().rstrip('.')}.")

    # Findings that were not accepted (identity or evidence), and evidence that could not be shown.
    if bad_identity:
        warnings.append(f"{bad_identity} model finding{_plural(bad_identity, '', 's')} had an identifier that is not "
                        f"<function>_<address> and {_plural(bad_identity, 'was', 'were')} not shown.")
    if no_evidence:
        warnings.append(f"{no_evidence} model finding{_plural(no_evidence, '', 's')} had no usable evidence and "
                        f"{_plural(no_evidence, 'was', 'were')} not shown as {_plural(no_evidence, 'a finding', 'findings')}.")
    if dropped_items:
        warnings.append(f"{dropped_items} evidence item{_plural(dropped_items, '', 's')} could not be shown "
                        "(unsupported structure, empty text or a model error message) and "
                        f"{_plural(dropped_items, 'was', 'were')} left out.")
    rejections = raw.get("verdict_rejections")
    if isinstance(rejections, dict):
        counts = {str(k): v for k, v in rejections.items() if isinstance(v, int) and not isinstance(v, bool) and v > 0}
        total = sum(counts.values())
        if total:
            reasons = "; ".join(f"{_shown(k, 60)}: {v}" for k, v in sorted(counts.items(), key=lambda kv: -kv[1])[:4])
            warnings.append(f"{total} model verdict {_plural(total, 'entry was', 'entries were')} rejected ({reasons}) "
                            "and not shown as findings.")

    if status["ranking_status"] not in ("skipped", "stopped") and not ranking and not candidates:
        if coverage and coverage["status"] == "no_candidates":
            warnings.append("No candidate functions were found in this transaction, so no function was analyzed.")
        elif coverage and coverage["limited"] and not coverage["analyzed"]:
            warnings.append("No candidate analysis completed. The report cannot establish safety.")
        elif coverage and coverage["limited"]:
            n = coverage["analyzed"]
            warnings.append(f"No potentially vulnerable functions were identified among the {n} analyzed "
                            f"function{_plural(n, '', 's')}; this is not a clean result because other candidates were not analyzed.")
        elif coverage and coverage["evidence_limited"]:
            warnings.append("No potentially vulnerable functions were identified, but the evidence the model saw was limited "
                            f"(reduced for {coverage['reduced_count']}, source missing for {coverage['source_missing_count']} analyzed "
                            "function(s)); this is not a clean result.")
        else:
            warnings.append("No potentially vulnerable functions were identified for this transaction.")
    if coverage and coverage.get("stop_reason") in LIMITS:
        if coverage["blocked_count"] and not coverage.get("resume_at"):
            blocked = coverage["blocked_count"]
            warnings.append(f"Resource limits affected {blocked} candidate{_plural(blocked, '', 's')}. "
                            "See the individual outcomes for each reason.")
            if coverage.get("first_limit_identity"):
                warnings.append("First recorded unresolved limit affected " + coverage["first_limit_identity"] + ".")
        else:
            warnings.append(f"Stopped at {coverage['stop_reason']}. Unanalysed candidate: {coverage['stopped_at']}.")
    if coverage and coverage.get("resume_at"):
        cause = status["pause_reason"]
        count = coverage["pending_count"]
        warnings.append(f"{cause}. {count} {_plural(count, 'candidate awaits', 'candidates await')} resume.")
    if coverage and coverage["limited"]:
        if rows and len(rows) == coverage["candidates"] and len({r["identity"] for r in rows}) == len(rows):
            warnings.append("Coverage is limited. See the individual outcomes for details.")
        else:
            warnings.append("Coverage is limited. A complete list of individual outcomes is unavailable.")
        omitted, total_c, failed = coverage["omitted_count"], coverage["candidates"], coverage["failed_count"]
        if omitted:
            warnings.append(omission_notice(coverage, rows))
            if coverage.get("pre_scope_only_count"):
                warnings.append(f"The overall total includes {coverage['pre_scope_only_count']} identities "
                                "recorded before the request filter removed them from the working list.")
        if failed:
            warnings.append(f"{failed} candidate function{_plural(failed, '', 's')} could not be analyzed; the absence of a finding "
                            f"for {_plural(failed, 'it', 'them')} is not evidence of safety.")

    resumed = raw.get("resumed_from")
    if isinstance(resumed, dict) and resumed.get("candidates"):
        warnings.append(
            f"{resumed['candidates']} candidate function{_plural(resumed['candidates'], '', 's')} were analysed in an earlier "
            f"run ({resumed.get('run') or 'an earlier run'}); this run re-fetched the transaction and re-ranked its functions "
            "cold, and carried those analyses forward instead of repeating them.")

    gaps = raw.get("evidence_gaps")
    if isinstance(gaps, dict) and gaps:
        if rows:
            completed = {r["identity"] for r in rows if r["execution"] == "completed"}
            missing_failed = [r for r in rows if r["execution"] == "failed"
                              and "source_unavailable" in str(r.get("failure", ""))]
            if missing_failed:
                count = len(missing_failed)
                warnings.append(f"{count} candidate{_plural(count, '', 's')} failed because source was unavailable "
                                "and the trace was insufficient. No verdict was reached for "
                                f"{_plural(count, 'this candidate', 'these candidates')}.")
            gaps = {k: v for k, v in gaps.items() if k in completed}
        shortened = [k for k, v in gaps.items() if isinstance(v, list) and any(_is_reduction(x) for x in v)]
        no_source = [k for k, v in gaps.items() if isinstance(v, list) and "no function source code" in v]
        unconfirmed = [k for k, v in gaps.items() if isinstance(v, list) and "adequacy not confirmed" in v]
        if unconfirmed:
            shown = ", ".join(_short_identity(k) for k in unconfirmed[:3])
            warnings.append(f"Findings retained for {len(unconfirmed)} analyzed function(s) without "
                            f"adequacy confirmation ({shown}).")
        if no_source:
            shown = ", ".join(_short_identity(k) for k in no_source[:3])
            more = f", and {len(no_source) - 3} more" if len(no_source) > 3 else ""
            warnings.append(f"No source code was available for {len(no_source)} analyzed function{'' if len(no_source) == 1 else 's'} "
                            f"({shown}{more}); their verdicts rest on the call trace alone, so \"no finding\" for them is not evidence "
                            "that they are safe.")
        if shortened:
            shown = ", ".join(_short_identity(k) for k in shortened[:3])
            more = f", and {len(shortened) - 3} more" if len(shortened) > 3 else ""
            warnings.append(f"Evidence was reduced to fit the model input budget for {len(shortened)} analyzed function"
                            f"{'' if len(shortened) == 1 else 's'} ({shown}{more}), so the model did not see all of it; "
                            "\"no finding\" for them is not evidence that they are safe.")
    prov = raw.get("source_provenance")
    used = prov.get("sources_used") if isinstance(prov, dict) else None
    if isinstance(used, int) and not isinstance(used, bool) and used > 0 and not (isinstance(prov, dict) and prov.get("pinned_to_transaction_block") is True):
        warnings.append(f"Contract source for {used} contract{_plural(used, '', 's')} is the latest verified version, not pinned to the transaction "
                        "block. For upgradeable or since-redeployed contracts it may differ from the code that actually ran; the call trace is the "
                        "ground truth.")
    lookups = raw.get("source_lookups")
    if isinstance(lookups, dict) and lookups:
        items = [(a, v) for a, v in lookups.items() if isinstance(a, str) and ADDRESS_RE.match(a) and isinstance(v, dict)
                 and isinstance(v.get("summary"), str)]
        for address, info in items[:3]:
            chain = _shown(str(info.get("chain", "")), 16)
            warnings.append(f"Contract source lookup for {_short_addr(address)}{f' [{chain}]' if chain else ''}: {_shown(info['summary'], 420)}")
        if len(items) > 3:
            warnings.append(f"Source was also unavailable for {len(items) - 3} more contract{_plural(len(items) - 3, '', 's')}.")
    if model_errors:
        warnings.append(f"{model_errors} model request(s) failed during this run, so the report may be incomplete.")

    display_rows = rows if rows and isinstance(raw.get("function_results"), list) and len(rows) == len(raw["function_results"]) else raw.get("function_results")
    displayed = _functions(display_rows)
    if skipped:
        for item in displayed:
            if item["execution"] == "pending" and not item.get("stop_reason"):
                # A row with its own recorded cause keeps it; the global pause cause
                # must not overwrite a per-candidate reason decided earlier.
                if not item.get("reason") or item["reason"] in ("not started", "run budget reached, awaiting resume"):
                    item["reason"] = _waiting(status)
    accounting = _accounting(display_rows, coverage)
    if accounting and skipped:
        for item in accounting["items"]:
            if item["disposition"] == "pending" and not item.get("stop_reason"):
                if not item.get("reason") or item["reason"] in ("not started", "run budget reached, awaiting resume"):
                    item["reason"] = _waiting(status)
    debug = raw.get("_debug") or {}
    return {
        "kind": "live",
        "transaction_hash": raw.get("transaction_hash", ""),
        "chain": raw.get("chain", ""),
        "timestamp": raw.get("timestamp", ""),
        "duration": raw.get("duration"),
        "understanding": raw.get("transaction_understanding") if isinstance(raw.get("transaction_understanding"), str) else "",
        "ranking": ranking,
        "comparison_count": sum(not row.get("unranked") for row in ranking),
        "ranking_coverage": raw.get("ranking_coverage"),
        "candidates": candidates,
        "coverage": coverage,
        # The order the candidates were attempted in, when a run named candidates to go first. Stated in the report
        # because the run cap, not the clock, decides which candidates get a verdict.
        "candidate_order": _candidate_order(raw.get("candidate_order")),
        "candidate_accounting": accounting,
        **status,
        "functions": displayed,
        "resources": _resource_summary(raw),
        "stats": {"functions_to_inspect": debug.get("functions_to_inspect_count"),
                  "forensics_seconds": debug.get("forensics_duration"),
                  "analysis_seconds": debug.get("analysis_duration")},
        "warnings": warnings,
    }


def reference_capture() -> Dict[str, Any]:
    """A saved capture. Uses captures/capture.json when present; otherwise builds a clearly-labelled
    reference from the benchmark ground truth (the known vulnerable location, not model output)."""
    if settings.CAPTURE_FILE.exists():
        try:
            data = json.loads(settings.CAPTURE_FILE.read_text(encoding="utf-8"))
            data["kind"] = "capture"
            data.setdefault("warnings", [])
            return data
        except (OSError, ValueError):
            pass
    from .presets import ground_truth_by_hash
    entry = ground_truth_by_hash(settings.DEFAULT_CAPTURE_TX)
    if not entry:
        return {}
    ranking = []
    for loc_key, parts in (entry.get("location") or {}).items():
        addr = loc_key.split("#", 1)[0]
        fn = ""
        for p in parts:
            segs = p.split("#")
            if len(segs) >= 3 and not re.match(r"^\d+:\d+$", segs[-1]):
                fn = segs[-1]
        ranking.append({"rank": len(ranking) + 1, "function": fn or "(see location)", "address": addr.lower(),
                        "evidence": [f"Benchmark ground truth: {entry.get('cause', 'unknown cause')}",
                                     f"Annotated location: {loc_key}"]})
    lost = f" Reported loss: {entry['lost']}." if entry.get("lost") else ""
    return {
        "kind": "capture",
        "transaction_hash": entry["tx"], "chain": entry["chain"], "timestamp": entry.get("time", ""),
        "duration": None,
        "understanding": (f"{entry.get('name', 'Exploit')} — cause: {entry.get('cause', 'unknown')}.{lost} "
                          "This is the annotated ground truth from the FaultSeeker benchmark, shown as a "
                          "reference for what a correct report points at. It is not output from a live run."),
        "ranking": ranking, "candidates": [], "stats": {},
        "warnings": ["Reference capture built from the benchmark ground truth. No model was run."],
    }
