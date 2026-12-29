# Statefix round 2 (29 Dec 2026)

Six implicit-state-machine fixes + provider-window awareness + replay timeout bound. See REPORT-statefix-round2.md for file:line, red/green test evidence, and deliberately-not-fixed list.

# Reporting update for 9a23ab9

This archive contains the full project with reporting changes. The budget allocation policy, request scheduling, provider calls, and vulnerability analysis behavior are unchanged. Limited coverage can still occur. A completed run means a report was produced.

## What changed

- The report and history identify limited coverage independently of the run lifecycle. Counts separate failed identities, resource blocks, pending items, and analysis jobs. Blocked identities are included in the raw failed total.
- Progress describes jobs and the original plan. A grouped job can represent multiple identities, and duplicate identities can be skipped. The initial inspection list is labeled separately.
- Source warnings distinguish failed attempts from completed trace-only assessments. Pending rows are visible.
- Individual limits retain recording order. The first unresolved limit is not a claim that the entire run stopped there. An older export without order metadata does not establish chronology.
- New exports include the run limit, measured or estimated usage, unconfirmed reservations, configured ranking reserve, ranking-phase usage and jobs started. The report splits remaining capacity into unused ranking reserve and remaining allowance outside that reserve. Request estimates are separate from charges.
- New code does not rewrite previously stored reports. Missing counters in old exports remain unknown.

## Verification

From the project root, run the offline checks with Python 3 and Node.js.

```sh
python -m unittest tests.test_report_integrity -v
node --check web/assets/console.js
node tests/report_ui_check.cjs
```

The reporting checks use synthetic records. Normalizing the provided historical export separately confirmed 53 identities, 3 completed, 49 blocked by limits and 1 other failure. No transaction logs or private run exports are added to this archive.

The full dependency-based suite and live provider integration were not run.

## Usage accounting update

New run exports contain a usage_report section. Counts apply to the current run. Grouped jobs count once. A successful job includes any retries within that job. A failed job can have zero usage. Calls without a receipt or estimate are excluded from the usage-record count. The token split and job split describe the same consumption and should never be added together. These are token counts, not currency charges.

The dashboard suppresses missing or inconsistent splits. A total without a reliable input/output breakdown is shown separately. The accounting module stores counters only. It does not change spending limits, pacing, or provider requests.

For a historical run, use a complete, continuous log with one run and all token and job records. The parser summarizes the records present and cannot detect every truncated log. Verify the reported total against the original run.

```sh
python -m faultseeker.utils.usage_report "saved-run.log"
python -m unittest tests.test_report_integrity tests.test_usage_report
node tests/report_ui_check.cjs
```

## Report state update

The worker lifecycle, coverage, provider diagnostic, and final ranking are separate. The supervisor still uses completed for a worker that produced a report. Consumers should use report_status in the normalized report or run summary for the outcome.

| Report status | Meaning |
| --- | --- |
| paused | A resume point exists. Final ranking was skipped. |
| stopped | A run limit interrupted final ranking. |
| limited | Coverage, evidence or ranking has a limitation. |
| no_candidates | No candidate functions were identified. |
| complete | The recorded coverage and evidence checks passed. This is not a safety guarantee. |
| unknown | Coverage metadata is absent. |

The early preparation stage keeps the legacy rank ID. The final ranking_status distinguishes ranked, skipped, stopped, partial, unavailable and not_required. Unranked entries have a null rank and do not contribute to top_function or ranked_count. The historical findings count remains available.

A provider_outage stop reason is retained for compatibility. When the last reported failure provides a structured HTTP 429, the optional provider_issue field distinguishes rate_limited from usage_limit_reached. An explicit reset timestamp is shown in the browser's local time zone. This is a provider prediction at the time of failure. The report does not infer account status from an old timestamp. The diagnostic excludes free text, credentials and plan metadata. Earlier reports are not rewritten.

For a paused run, remaining_candidates counts pending identities. remaining_groups tracks grouped work separately when recorded. For legacy exports with conflicting counts, normalization preserves the earlier value in reported_remaining_legacy. Failed jobs and pending identities are distinct.

This update does not change scheduling, retries, quotas, model requests, checkpoint selection, or discovery behavior. Tests run offline without contacting a provider.

```sh
python -m unittest tests.test_report_state tests.test_report_integrity tests.test_usage_report
node --check web/assets/console.js
node tests/report_ui_check.cjs
node tests/report_views.cjs
```

The Node view checks exercise the real render functions with a simulated document. They do not check browser layout. The full pytest suite requires the project's development dependencies.

## Scope and coverage audit

This revision is based on the 9a23ab9 source plus the subsequent reporting updates. The single-candidate run was supplied as report text. Its exact deployed version and original identity inventory are unknown.

### Causes

1. The candidate accounting code previously assembled the overall list after some request filters had already discarded identities. The report now keeps an inventory of identities already seen before that filtering and unions it with the final working list. A repeated identity counts once. This does not add analysis jobs or fetch additional data.
2. The report formatter previously gave every omission the same model-selection explanation. Request exclusions, documented model narrowing and unknown exclusions now have distinct labels. Ordering alone never establishes a scope restriction.
3. The report view treated the first entry as a comparative leader even when the ranked list contained one result. Single results no longer receive a numbered position or a comparative badge in the view. The original ranking remains in the raw export.
4. A count of notes is not a count of independent sources. Identical normalized texts collapse in the report. Distinct notes and caveats remain visible. No similarity model is used.

### Reading new reports

- Requested completion uses the unique explicitly requested identities, including unmatched requests. It is omitted if scope cannot be established. Overall coverage uses the known candidate set for that run. A request can finish with 100% requested completion and limited overall coverage.
- The initial inspection count, work groups and unique function identities have separate meanings. The total can change between runs. No historical total is hardcoded.
- The pre_scope_only_count is a subset of the overall list. Do not add it again. A missing value in a legacy report is unknown.
- A complete set of distinct outcome rows takes precedence over conflicting summary counts. The report flags contradictions. Duplicate or partial rows do not establish requested completion.
- The raw worker export retains its original evidence text. Previously archived reports are not rewritten. A synthetic 53-identity input exercised a collapse to 28 under the old counting logic. This does not prove the exact original inventory of the pasted run.

### Verification

Run the following offline checks from the extracted project root.

```sh
python -m unittest tests.test_coverage_audit tests.test_report_integrity tests.test_report_state tests.test_usage_report
node --check web/assets/console.js
node tests/report_ui_check.cjs
node tests/report_views.cjs
```

These checks cover the reporting lifecycle, including a matrix of 256 candidate outcome combinations, pause precedence, scoped completion, missing identities, omissions, contradictory totals and evidence labels. The render checks use a simulated DOM. These changes do not alter model selection, discovery, execution, quota, retry or scheduling policy. No provider or live blockchain calls are needed for these tests.

## State transition fixes (on 41bc4b73)

| # | Cause | Change |
| --- | --- | --- |
| 1 | Pruning unlinked a run folder's `scratch/` directory as a file. Once over the stored-run limit, admission could raise on every start. | Remove the folder tree. |
| 2 | A failed history write waited a full flush interval (default 300 s) to retry, longer than the remaining lease, so one transient failure stopped the run. | Retry a missed renewal on the next heartbeat. |
| 3 | A lost lease reused the shutdown flag and was reported as a server restart. | Separate `owner_lease_expired` cause and message. |
| 4 | Startup rewrote `meta.json` in place. | Write a temporary file and rename it. |
| 5 | A run still marked running with a live lease could be resumed, paying for the same candidates twice. | HTTP 409 `still_running`. |
| 6 | A carried provider or run-budget gap that was not retried before a pause was counted as failed and dropped from the new record, so the next resume could be refused as incomplete. | It stays pending and its row is carried forward. |
| 7 | A candidate skipped for the ranking reserve returned the success value and was given an `analysis_result`. | Return `ranking_reserve`. |
| 8 | A rejected cancel request left the button on "Cancelling…". | Restore the button. |
| 9 | A late report or capture reply could move a user who had already left the view. | Ignore stale replies. |

Item 2 changes the history lease retry timing. Model request scheduling, retry policies, token limits and discovery are unchanged. The candidate filter and Etherscan NOTOK handling are unchanged.

### Verification and known gaps

`python -m pytest`: 1577 passed, 3 failed, 5 skipped. The same 3 failed on the untouched archive:
`test_one_gap_in_53_candidates` (expects a "partial chain" warning no code emits),
`test_provider_outage_only_after_three_consecutive_gaps` (expects "outage" in a reason now replaced by the pause reason),
`test_every_candidate_is_accounted_for_individually` (counts a failed item as omitted).

Items 1, 2, 3 and 6 have tests in `tests/test_state_transitions.py`. Items 4, 5, 7, 8 and 9 have no dedicated test.
No live provider, chain, history repository or real browser was exercised.

Still open: candidates skipped for the ranking reserve are reported as pending, but the `ranking_reserve` reason and a resume point are not published. Fixing this changes resume behavior.
The review was not line-by-line across every module (forensics, data collection, budget and provider request code, login and keepalive were not audited in depth).

## Re-audit fixes

Lower-cased addresses in `only_candidates`; scratch cleared before each source download; the reconciler republishes a local terminal state instead of interrupting it; pending rows state their own cause, and provider outages are named; the running banner is removed on navigation; one log line relabelled. Two tests updated (retired warning wording; failed items are not counted as omitted). Limits, scheduling, retries and discovery are unchanged. 1582 passed, 5 skipped. No live or browser verification.
