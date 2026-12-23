# FaultSeeker rebase onto 68ff007

Started with the supplied bundle3.md snapshot on an isolated fix/recovery-68ff007 branch. Read the three contract files first and appended the state-machine inventory before source edits. The supplied revision removes the earlier ledgers and uses synchronous finalization. The previous suite results do not establish a pass on this revision.

## Working checks

Rebased the candidate, provider, history, supervisor, result and console changes. The old patch could not be applied wholesale. The six usage-line bodies and seven durability bodies passed directly with a temporary standard-library runner, along with the connection-streak check. The first cold-start exercise exposed a missing initial history record in the test setup. After seeding the owner's actual record, both cold-start bodies passed. Five focused assertions failed on a fresh export of the supplied baseline. Full pytest collection is blocked by missing pytest and incomplete imports. Final verification follows below.

## Changes and scope

The baseline is the 17 verbatim file sections in bundle3.md. It includes the rewritten pipeline and bounded provider I/O. It does not contain the Git object database, the entire dependency tree, or a separate patch section. I used the earlier attached change for comparison, the earlier DEFECTS.md for the original evidence and supplied earlier helpers for missing imports. The previous branch's nine-test result is historical only.

- Preserved the existing inventory, documented the 68ff007 state machines before editing source and recorded the revised transitions. No dependencies, existing tests, workers, pipeline.py or provider_io.py changed.
- Reintroduced scoped run and candidate accounting at the current strict provider boundary. Removed the possibility of a late SDK result charging another candidate. Full, partial and total-only receipts are authoritative. For received replies with no usage block, estimated_utf8_4 means rounded-up UTF-8 bytes divided by four per retained message plus four framing tokens each, plus rounded-up visible answer and returned reasoning bytes divided by four. Unreturned requests have unknown cost. A reservation is a conservative admission bound for one request. It is released on every exit.
- Used the previous defaults of 400,000 candidate and 12,000,000 run tokens via FAULTSEEKER_CANDIDATE_TOKENS and FAULTSEEKER_RUN_TOKENS. The run check covers review and final ranking and includes earlier process spend in an isolated worker. It does not preempt the separate collection stage. Kept the existing attempt and segment clocks. A reported gap uses the existing completed report transport with stop_reason, stopped_at and limit_stops. The console shows STOPPED. A true segment pause preserves its manual resume semantics.
- Restored history from the configured repository, including compact candidates, recent events, progress, spend and new normalized reports. Added conditional ownership, a shared timer and stdout throttle, a terminal write independent of the throttle, and acknowledged per-candidate uploads. The lease is the larger of 180 seconds and the configured flush interval plus 135 seconds. The timer checks at most 45 seconds apart. The server may be asleep until the next request. Repair requires a running manager and reachable, writable history. A live lease authorizes its owner until expiry. The system cannot distinguish a network partition from a lost process before expiry.
- Server-controlled runs can restart as deterministic child IDs after interruption. Child creation is conditional on the remote path being absent. The original remains interrupted. A missing user key, custom RPC, legacy ownerless record, disabled model, or unverifiable checkpoint cannot authorize unattended spending. No user key or custom RPC is archived for replay. Already settled candidates and the selection plan travel in JSONL. Collection, ranking and an unacknowledged candidate can run again. The process cannot reconstruct a legacy raw report, unarchived logs or work never uploaded. There is no recovery guarantee with history disabled. The change makes no external calls during offline testing.

## Seven regressions from the earlier tree

| Previously reported test | Contract preserved here |
| --- | --- |
| test_504_retries_same_candidate | Previously 47 instead of 40. A completion-only receipt contributes exactly 40. |
| test_total_only_usage_counts_toward_failure | Previously 147 instead of 140. A following total-only receipt of 100 brings the sum to 140. The removed failover file was neither restored nor imported. The new test_partial_then_total_receipt exercises the supplied GPTBoundary. |
| test_the_record_is_pushed_off_box_when_the_run_finishes | Synchronous _finish schedules the terminal push immediately. The supervisor can wait for it. The unclaimed path retains the two-argument push call. |
| test_a_long_run_flushes_off_box_at_most_once_per_interval | Timer and stdout reserve the same timestamp before queuing a write. A burst schedules a single push. |
| test_usage_line_reports_both_counts | Provider text ends at total 41261. Basis is separate metadata. |
| test_usage_line_survives_a_partial_report | Prompt-only usage prints the missing completion as zero. |
| test_usage_line_carries_the_step_label | The scoped label remains immediately before prompt. Only estimated output adds a suffix. |

## Evidence and limits

The command `python -m pytest -q` stopped before collection with `No module named pytest`. The 1,355-test suite is unverified. No network installation or replacement test suite was used. The attachment also lacks modules including faultseeker.providers, faultseeker.chains, faultseeker.utils.evidence, tests.test_function_analysis_state and tests.test_selection_completion. The earlier supplied settings, security, progress, worker, budget, pipeline fakes and fake worker were used where needed. Their exact equivalence to unsupplied files on the current branch is unknown.

I ran specific test bodies directly with temporary standard-library drivers. These loaded supplied source with unavailable imports and pytest decorators omitted and used temporary directories, environment patches and unittest assertions. The connection-streak body received the real manager through a minimal client namespace. For automatic admission only, the driver supplied static model and chain configuration for the unavailable registry. The manager, history adapter, bounded provider I/O, candidate transitions, receipt processing and normalization under test were real. The HTTP boundary of history used the test's offline file-backed GitHub fake. This does not exercise pytest collection, the real registry, FastAPI routing or the browser.

| Defect | New test in tests/test_run_recovery.py | Before on the supplied snapshot | After, direct execution |
| --- | --- | --- | --- |
| A | test_refusal_reaches_finalization | The tiny cap allowed the candidate to be analyzed. | Passed. The candidate was unanalysed, the provider failure count was zero and the headline named the limit. |
| B | test_estimate_reaches_both_records, test_partial_then_total_receipt | Missing usage left zero spend. Total-only usage was ignored after 40. | Both passed. Run and candidate showed 6 estimated tokens for one small reply, reserve zero. Receipts gave 40 and 140 cumulatively. |
| C | test_expired_record_repaired_off_box | Empty archive after the owner exited and the disk was removed. | Passed. Fresh list, local file and off-box record agreed on interruption, error and finish time. |
| D | test_paid_checkpoint_reconstructed_without_user_credentials, test_automatic_admission_after_disk_loss | The same cold-start sequence left the archive empty. | Both passed. The paid identity was no longer pending, the next remained eligible, and a server-controlled record started one supplied fake worker and published its terminal state. The fake worker itself does not consume checkpoints. The separate real segment-worker API test is still unexecuted. |

Direct execution passed 14 existing bodies from bundle3, six earlier history bodies, and nine of the 17 newly written bodies. The remaining eight new FastAPI bodies were written and not executed here. No pass is claimed for test_api.py, test_providers.py, the other segment tests, the complete pipeline, a live provider or GitHub, or a hosted restart.

- `python /tmp/check3.py` ran all six tests in tests/test_usage_line.py, all seven in tests/test_run_durability.py, tests/test_run_segments.py::test_connection_streak_within_candidate_is_not_fatal, plus the new fifteen-answer, late-timeout and shared-flush tests.
- `python /tmp/reg3.py` ran the first five new bodies named in the table. `python /tmp/lifecycle3.py` ran the automatic admission body and all six tests from the earlier tests/test_history_resume.py.
- Running `python /tmp/allred3.py` and `python /tmp/lifecycle3.py` from the clean baseline showed the six behavioral failures above. Three supplemental checks failed on absent new interfaces. They are not counted as behavioral reproductions.
- `python /tmp/edges3.py` also checked a valid lease, duplicate claim, competing renewal, legacy closure, stale-owner rejection and normalized report restoration after disk loss. Both scenarios passed. These temporary drivers are diagnostic commands for this workspace only.

Commands for the complete checkout with project requirements installed are below.

```sh
git apply --check faultseeker-68ff007.patch
git apply faultseeker-68ff007.patch
python -m pytest -q tests/test_run_recovery.py
python -m pytest -q tests/test_run_durability.py tests/test_usage_line.py tests/test_run_segments.py tests/test_api.py tests/test_providers.py
python -m pytest -q
```

To repeat the baseline comparison in a separate clean 68ff007 worktree, apply only the new test file with `git apply --include=tests/test_run_recovery.py faultseeker-68ff007.patch` and run `python -m pytest -q tests/test_run_recovery.py`.

## Packaging checks

Python compilation, Node syntax checking, git diff --check, clean git apply --check, application and byte comparison against the output files are the packaging gates. The diff uses repository paths relative to the supplied 68ff007 snapshot. No main checkout, merge, push, tag or deployment was performed.
