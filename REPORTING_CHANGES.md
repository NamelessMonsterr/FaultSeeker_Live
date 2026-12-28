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
