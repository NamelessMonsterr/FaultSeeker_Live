"""Read-only coverage projections. These functions never enqueue analysis work."""


def scope_counts(requested, universe, selected, completed):
    """An explicit request can include unknown or unselected identities."""
    requested = set(requested)
    if not requested:
        return {}
    return {
        "requested": len(requested),
        "matched": len(requested & universe),
        "selected": len(requested & selected),
        "completed": len(requested & set(completed)),
    }


def checked_scope(value):
    keys = ("requested", "matched", "selected", "completed")
    if not isinstance(value, dict) or any(type(value.get(k)) is not int for k in keys):
        return None
    a, b, c, d = (value[k] for k in keys)
    if a > 0 and a >= b >= c >= d >= 0:
        return {k: value[k] for k in keys}
    return None


def reconcile(coverage, raw, rows, requested=()):
    """Prefer complete identity records. Preserve a warning when totals disagree."""
    by_id = {r["identity"]: r["execution"] for r in rows}
    complete = bool(rows) and len(by_id) == len(rows) == coverage["candidates"]
    scope = checked_scope(raw.get("request_scope"))
    issues = []
    if raw.get("request_scope") and not scope:
        issues.append("Invalid request totals were ignored.")
    if rows and not complete:
        issues.append("Detailed rows are incomplete or duplicated. Summary counts could not be verified.")
    if complete:
        completed = {k for k, v in by_id.items() if v == "completed"}
        selected = {k for k, v in by_id.items() if v != "omitted"}
        actual = dict(analyzed=len(completed), selected=len(selected),
                      pending_count=sum(v == "pending" for v in by_id.values()),
                      failed_count=sum(v == "failed" for v in by_id.values()),
                      omitted_count=len(rows) - len(selected))
        if any(k in coverage and coverage[k] != v for k, v in actual.items()
               if k in raw or k.removesuffix("_count") in raw):
            issues.append("Summary counts disagreed with the individual outcomes. The report uses the individual outcomes.")
        coverage.update(actual)
        if any(r["execution"] == "completed" and r.get("evidence") in
               ("source_missing", "reduced", "reduced_source_missing", "not_analyzed") for r in rows):
            coverage["evidence_limited"] = True
            coverage["source_missing_count"] = sum(r["execution"] == "completed" and
                r.get("evidence") in ("source_missing", "reduced_source_missing") for r in rows)
            coverage["reduced_count"] = sum(r["execution"] == "completed" and
                r.get("evidence") in ("reduced", "reduced_source_missing") for r in rows)
        if requested:
            derived = scope_counts(requested, set(by_id), selected, completed)
            if scope and derived != scope:
                issues.append("Saved request counts disagreed with the supplied scope.")
            scope = derived
    if scope:
        if scope["completed"] > coverage["analyzed"] or scope["matched"] > coverage["candidates"]:
            issues.append("Requested coverage cannot be reconciled with overall coverage.")
        else:
            coverage["request_scope"] = scope
            if scope["matched"] < scope["requested"]:
                missing = scope["requested"] - scope["matched"]
                subject = "identity was" if missing == 1 else "identities were"
                issues.append(f"{missing} requested {subject} absent from the candidate list.")
            if scope["completed"] < scope["requested"]:
                coverage["limited"] = True
    if issues or coverage["analyzed"] < coverage["candidates"]:
        coverage["limited"] = True
    if coverage["limited"] and coverage["status"] == "complete":
        coverage["status"] = "limited"
    return issues


def omission_notice(coverage, rows):
    """Attribute omissions only to documented causes, including mixed and legacy runs."""
    count = coverage["omitted_count"]
    omitted = [r for r in rows if r["execution"] == "omitted"]
    verified = len(omitted) == count == len({r["identity"] for r in omitted})
    outside = sum(r.get("omission_cause") == "request_scope" for r in omitted) if verified else 0
    narrowed = sum(r.get("omission_cause") == "model_selection" or
                   (not r.get("omission_cause") and str(r.get("reason", "")).startswith("narrowing round "))
                   for r in omitted) if verified else 0
    scope = coverage.get("request_scope")
    if scope and scope["matched"] == scope["selected"] == coverage["selected"] and not narrowed:
        outside = count
    details = []
    if outside:
        details.append(f"{outside} outside the requested scope")
    if narrowed:
        details.append(f"{narrowed} excluded by model selection")
    if count > outside + narrowed:
        details.append(f"{count - outside - narrowed} with no confirmed selection reason")
    return (f"{count} of {coverage['candidates']} candidate functions were not analyzed "
            f"({', '.join(details)}). Missing findings are not evidence of safety.")
