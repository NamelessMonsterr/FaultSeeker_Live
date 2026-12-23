# Live recovery change for acbaea0

## Scope

Built from the 16 file sections in bundle4.md for diagnosis/transcript-and-invariant at acbaea0. The appended 68ff007 diff was reference material. I used the earlier live patch as a starting point after inventorying the state transitions. I kept the live PR #9 and #10 candidate wrapper, transcripts, invariant assessments, diagnosis selection, lane retries, deferred budget retries and asynchronous supervisor. No existing test or dependency changed. No remote repository operations, deployment, merge or tag.

The working branch is an isolated snapshot called fix/live-acbaea0. The bundle contains source files without Git ancestry. The unified diff is verified against those exact files. A Git fast-forward requires a descendant commit on the actual branch and cannot be certified from this snapshot.

## Fixes and observed evidence

The following are focused checks in tests/test_run_recovery.py. I ran the same bodies on the original live files and the proposed files with a temporary offline Python driver. These are direct checks, with limitations below.

| Defect | Checks | Original observation | Patched observation |
| --- | --- | --- | --- |
| A | test_refusal_reaches_finalization | The terminal record lacked the named limit map. | Zero analyzed, zero ordinary failures, foo identified, no provider exception name and a stopped headline. |
| B | test_estimate_reaches_both_records, test_fifteen_small_answers_do_not_consume_fifteen_output_ceilings | No positive matched spend and the first reservation remained active. | Run and candidate totals agree, named estimate, 15 answers settle individually and an oversized request is refused. |
| C | test_expired_record_repaired_off_box | Empty archive after process exit and deletion of local data. | List, local metadata and fetched remote record agree on interruption, owner_lease_expired, error and finish time. |
| D | test_paid_checkpoint_reconstructed_without_user_credentials, test_automatic_admission_after_disk_loss | Empty archive and no continuation. | Custom RPC remains manual. Server configuration admits one linked child that finishes via tests.fake_worker. The real review pass on the restored checkpoint attempts only bar, preserves the paid foo row and reports two analyzed. |

The restart checks fork an owner on Linux and force exit without finalization. The history adapter uses a file-backed fake at its HTTP boundary. The test removes the local directory and advances the persisted lease to expiry. The automatic child and the real review pass are separate checks within the same test. The end-to-end ASGI test using tests.segment_worker is written but unexecuted.

## Seven prior regressions

| Existing test | Repair and verification |
| --- | --- |
| test_analysis_failover.py / test_504_retries_same_candidate | The explicit 17 + 3 receipt is consumed once per attempt. The independent GPTBoundary retry check observed 40 total and 20 failed, avoiding the extra seven. |
| test_analysis_failover.py / test_total_only_usage_counts_toward_failure | A total-only receipt adds exactly 100. The same check observed 140 total and 120 failed. Both original fixture tests remain unexecuted. |
| test_run_durability.py / test_the_record_is_pushed_off_box_when_the_run_finishes | Await terminal publication even for a directly supervised run with no lease. A rejected initial claim cannot use this fallback. Passed directly. |
| test_run_durability.py / test_a_long_run_flushes_off_box_at_most_once_per_interval | Timer and stdout reserve the same interval before queueing. Finalization bypasses the throttle. Passed directly. |
| test_usage_line.py / test_usage_line_reports_both_counts | Provider output ends at total 41261. Basis is stored separately. Passed directly. |
| test_usage_line.py / test_usage_line_survives_a_partial_report | Count the supplied component and print zero for the missing one. Passed directly. |
| test_usage_line.py / test_usage_line_carries_the_step_label | Preserve the scoped label and exact provider line. Only estimates append a basis. Passed directly. |

## Decisions and limits

- ApplicationLimit preserves the exception base caught by test_candidate_limits.py. The typed outcome takes precedence over provider markers. A readable partial report retains the existing completed API state. The headline, history, coverage and affected functions name the stop. Execution gaps still participate in coverage counts. Summary failures exclude named limits. A candidate cap permits later items, while a run cap retains the cursor.
- Provider totals take priority, including zero. Separately reported usage in a candidate attempt suppresses estimation on its next dispatch only. Without a receipt, estimate retained input at four UTF-8 bytes per token rounded up per message plus four framing tokens per message, and visible plus returned reasoning bytes rounded up at the same rate. This is an estimate, not a billing receipt. Transport uncertainty is separate from reserved spend. The next request must still fit its own allowance.
- With history configured, claim before starting paid work and acknowledge each new checkpoint only after upload. Publication failures can stop work. The default 300-second flush interval gives a 435-second owner lease. Reconciliation checks every 45 seconds by default. A revision conflict leaves the newer record in charge. Legacy records without ownership proof close without spending. The console displays restored metadata, events and saved normalized reports. Historical raw results and logs absent from history cannot be reconstructed.
- A continuation gets a deterministic child ID, revalidates the server model and checkpoint, and inherits only the recorded selection. Missing user keys and custom RPC settings cannot be reconstructed safely. They require manual resume. No secrets are added to history. A normal segment pause keeps its existing manual semantics.
- Recovery needs an online manager and reachable, writable private history. Nothing can update GitHub while all instances are stopped. Expiry detects loss of ownership, not physical death. Work before the last successful checkpoint can repeat, including an in-flight candidate, collection or ranking. After an abrupt kill the last published spend and durable candidate totals give a lower bound. The design does not promise exactly-once provider billing.

## Verification boundary

I ran python -m pytest -q. It stopped before collection with No module named pytest. The supplied tree also omits tests/test_function_analysis_state.py, tests/test_provider_resilience.py, other suite modules, the live provider registry and the full pipeline. No full-suite or four-file pytest pass is claimed.

I ran python ../checklive.py from each isolated snapshot. The temporary diagnostic driver ran 22 existing test bodies successfully on both trees and 11 new checks that failed on the original and passed on the patched tree. Existing coverage was all nine durability, six usage-line, six history-resume and test_run_segments.py::test_connection_streak_within_candidate_is_not_fatal. The other five direct new checks cover partial and total receipts, one-dispatch receipt scope, retry costs with transcript preservation, late SDK completion and shared periodic throttling. The throttle check on the original stopped at a missing helper. The retry check on the original lacked token_basis. Eight new ASGI tests remain unexecuted.

The diagnostic driver supplied temporary directories, unittest.mock patches, a minimal client holder for the streak test and static model and chain configuration for admission. It omitted unavailable imports and pytest decorators, supplied inert prompt constants and a missing ProviderBusy exception type, and used the earlier bundled settings, budget, security, progress, worker, pipeline fakes, fake worker and provider_io bounded call. No real provider, RPC, GitHub or browser was tested. The driver is separate from the repository change. Full pytest fixtures, platform timing and live SDK behavior remain unverified.

I checked git diff --check, Python compilation and node --check web/assets/console.js. I also checked and applied the patch to a fresh extraction and compared the resulting files byte for byte, including the unchanged tests.

### Reproduction on the complete live checkout

For the baseline, copy only tests/test_run_recovery.py into a clean acbaea0 worktree and run the first command. On a separate clean branch based on acbaea0, apply the supplied patch and run all commands.

```sh
python -m pytest -q tests/test_run_recovery.py
python -m pytest -q tests/test_run_durability.py tests/test_usage_line.py tests/test_run_segments.py tests/test_analysis_failover.py
python -m pytest -q tests/test_candidate_limits.py tests/test_candidate_exit.py tests/test_history_resume.py
python -m pytest -q
```
