# FaultSeeker state machines

This inventory describes diagnosis/transcript-and-invariant at 22dca9f before the changes below. Arrows denote transitions, including those encoded only by flags, file presence, counters or control flow.

## Console and admission

| Owner | States and transitions |
| --- | --- |
| web/login/login.js, server/app.py, server/auth.py | Access disabled bypasses login. Otherwise anonymous → submitting → authenticated by session cookie → expired, revoked or evicted → anonymous. Failed attempts accumulate by IP and globally → throttled → eligible as the window slides. Success resets local failures. |
| server/app.py, server/security.py | Request → public or gated → origin, session and body checks → validated or rejected. RPC override → resolve and validate or reject. |
| providers.py, server/settings.py, server/keycheck.py | Registry entry → unavailable or selectable → resolved model and key source → unchecked, valid, invalid or unavailable. The latter two block admission. A probe independently goes from validated to waiting to reply or error. |
| web/assets/console.js | Config loading → ready or unavailable. Preset/manual input and model selection change required fields → validation → submitting → field error, busy with active ID, or run route. Route changes switch between input, live run, history and report/capture. |
| web/assets/console.js | Live view resets cursors → polling → connected or retrying → terminal or navigated away. Log and event offsets advance independently. Cancel requests await server settlement. Completed runs lead to result loading → report or error. |

## Run ownership and durability

| Owner | States and transitions |
| --- | --- |
| server/runs.py | Idle → single active slot or busy rejection → spawning → pumping stdout → draining → finalized → slot released. Cancel/shutdown can arrive before, during or after spawn. Stop request → terminate → kill if needed. Shutdown wins over cancellation, timeout, fatal output and exit status. |
| server/worker.py, server/runs.py | Start marker → raw temporary file → atomic rename → result marker or error. Zero exit plus marker → read → normalize → publish → completed. Missing output, worker or publication error → failed. Other terminal states are cancelled and interrupted. |
| server/progress.py, server/runs.py | Pending → active → done through collect → trace → classify → rank → analyze → report. Parsed lines advance stages. Terminal failure, interruption or cancellation settles active stages. Connection error streak → reset on token line or fatal at threshold. Fatal pattern → kill. Model errors also count toward warnings. |
| server/runs.py, server/history.py | In-memory run → periodic metadata snapshots → terminal snapshot → reload or prune. Startup converts orphaned running records to interrupted. Optional history and candidate uploads move independently through disabled, pending, in flight, success or failure. Remote records can restore missing local input. |
| server/keepalive.py, server/app.py | Lifespan startup → disabled or periodic ping → sleep and retry → shutdown and stop. |

## Pipeline and per-item state

Paths in these tables are relative to faultseeker/ unless rooted at web/.

| Owner | States and transitions |
| --- | --- |
| core/pipeline.py, forensics/orchestrator.py | Input parsed → agents initialized → transaction evidence → ranked selection → function review → final ranking and report. Missing stage output aborts. CLI save and server publication are separate exits. |
| data_collection/rpc_client.py, rpc_collector.py, txn_replayer.py, trace_parser.py | Chain preflight → transaction and receipt available or rejected → collect transfers and graph → cached or fresh replay → parse nested calls or fail. Token metadata lookup → cached value or raw amount fallback. |
| data_collection/source_fetcher.py, contract_downloader.py, signature_lookup.py, utils/selectors.py | Address or selector → cached hit or lookup → source/name resolved, ambiguous or missing. Source providers fall back and proxy links can lead to implementation lookup. Missing evidence propagates separately from execution failure. |
| forensics/, function_analysis/function_ranker.py | Trace → grouped patterns and flows → address roles and suspect calls → ranked, narrowed or retained for review. Selection omissions remain coverage gaps. |
| budget.py, utils/agent.py | Prompt → fits, reduced or rejected → paced request → validated text or failure. Transient failures may back off and retry until attempt/deadline exhaustion. Strict requests suppress retries. Usage accumulates on answers. |
| function_analysis/function_analyzer.py | Repeated pattern → implementation → created-contract parameter → ranked passes share function@address identities. Pending → prepare → attempt → examined or rollback and bounded retry → unresolved. Preparation can throw outside the attempt boundary. |
| function_analysis/function_analyzer.py | Task initialization → select → perform → update understanding, tree and findings → adequacy check → loop, explicit completion or incomplete. Verdict validation accepts evidence or records a rejection. Failed attempts restore scratch state. |
| function_analysis/function_analyzer.py, server/app.py | Cold or explicit same-chain and hash resume → load valid JSONL rows → restore findings and terminal failures → skip recorded identities → append new outcomes. Missing records allow cold start. The supervisor timeout can interrupt the loop without a planned stopping point. |
| function_analysis/function_analyzer.py, server/results.py | No candidates, complete or limited coverage is independent of source/evidence gaps. Unresolved failures with no examined functions can raise. Findings → processed → ranked or ranking problem → normalized report with warnings. |
| function_analysis/function_analyzer.py | Diagnosis restricts review to ONLY_CANDIDATES. The wrapper counts items and logs memory around the attempt. Each attempt starts a bounded transcript and captures the invariant assessment. Scores below the collection threshold yield no finding. |
| function_analysis/function_analyzer.py | A provider failure stays eligible on resume. An exhausted candidate budget defers the identity until the end of the next run. One attempt with a raised budget can complete it or freeze a second budget failure. |

## Updated transitions

- A probe or key check acquires a bounded provider thread or fails fast. The caller stops waiting at the wall deadline even if the SDK ignores its socket timeout. A blocked thread holds its slot until it returns. There are eight slots per process. The probe limit is the smaller of 30 seconds and the configured provider timeout. The key check defaults to eight seconds. Model attempts use the provider limit or 120 seconds by default, shortened by any enclosing deadline.
- The supervisor passes a monotonic deadline to its worker. The configured `FAULTSEEKER_RUN_TIMEOUT` still controls the hard stop. The worker reserves the smaller of 60 seconds and 10% of that window for publication. Time spent before review counts against the window. The Linux worker also arms a timer while attempting a candidate. An interrupted attempt rolls back and stays pending.
- Each finished item appends a durable JSON line to `runs/<id>/candidates.jsonl` under the server data directory. The first row includes the selection plan. A resume restores earlier outcomes, evidence, reductions and findings, copies valid rows into the new checkpoint and skips settled identities. The next segment only needs its immediate predecessor. History uploads remain best effort.
- A published segment has run state `completed`. A partial segment reports `summary.paused = true`, `summary.resume_at` and `summary.resume_from`. Submit another `POST /api/runs` with the same transaction hash and chain and the returned `resume_from` ID. The request revalidates the model and RPC options. A known short or missing record returns HTTP 503. Collection and ranking can run again. Only the final segment requests the findings ranking.
- During review the analyzer owns candidate errors, including provider failures. A failed item records its bounded reason and later items proceed. Pending, failed and omitted items have separate dispositions. A local error on the only item yields limited coverage. Total model failure with no usable analysis retains the existing failed-run contract and records the individual reasons in the summary.

## FaultSeeker state machines at acbaea0

Inventory made before source changes. The worker and supervisor are different processes. A printed marker, a local write and a GitHub commit are three separate transitions.

| Machine | States and transitions | Stuck or incorrect transitions |
| --- | --- | --- |
| Admission and worker | Absent → accepted in runs and active → scheduled → spawning → reading stdout → drained → deciding → persisted and slot released. Setup exceptions release the slot. Stop requests before or during spawn prevent or kill work. Timeout, fatal output, shutdown and cancellation also kill the process group. | Process death bypasses finally and erases admission and disk. No remote owner check (C,D). |
| Result and run | Result marker plus zero exit → read raw → normalize → atomically write result → completed. Missing result, partial ranking, worker errors or finalization errors → failed. Shutdown → interrupted. User stop → cancelled. A resume cursor means completed with a partial report and paused summary. | A terminal candidate cap without a cursor also takes the success edge (A). A local interruption rewrite cannot reach remote running state (C). |
| Stage and console | Pending → active → done or terminal stage. Progress lines and markers update current, attempts, events and log cursors. Browser polls running → terminal badge, failure view or completed redirect. History enumerates local metadata. | Blanket done and redirect hide limited coverage (A). No lines means no timed push. Missing disk yields empty list or 404 (C,D). |
| Selection and coverage | Universe → omitted or selected → pending → attempted → examined or unresolved. Evidence independently goes to complete, reduced, source missing or inadequate. Coverage aggregates no candidates, limited or complete. | Failed is a general execution bucket. A class name inside a reason can turn a budget gap into a provider outage (A). |
| Candidate and lane | Capture baseline → restore → deadline and ledger checks → adequacy, retrieval and verdict → commit or rollback. Retry formatting, wait for cooldown or change lanes within bounds. Exhausted lanes advance the outage streak. Three trigger review stop. Source, adequacy and local limits can close one item. A run limit stops review. Segment expiry leaves work pending. | Typed limit detail becomes provider text. Candidate-only limits must allow later items to run while preserving the gap (A). |
| Logical request and token ledgers | Enter run then candidate scopes. A logical call shares attempt and token bounds across retries. Pace → check prompt plus output ceiling → reserve in each scope → transport → receipt → charge and release → validate reply or retry. Scope exit restores outer context. | Missing usage returns before settlement. Partial receipts can retain a full reserve. A transport with no response is uncertain. Sticky blocked ledgers reject later calls. Totals flow through stdout and candidate deltas (A,B). |
| Candidate record and carry | Finished → append and fsync JSONL → print count → collect compact rows → push full snapshot. In-flight push coalesces newer rows. Final flush retries. Resume verifies transaction, chain and identity count, loads plan, verdicts and gaps, skips successes, copies settled rows forward, retries provider/run gaps and defers eligible wall-clock gaps once. | Local-only tail disappears. A missing or malformed carry can go cold. Copies can lag metadata or vice versa. Manual resume needs a known ID and another admission (D). |
| Remote run record | Disabled or absent → line-triggered snapshot → periodic replacement → best-effort terminal push. Manual GET by ID. | No durable initial admission, heartbeat, expiry or scan. Failed or late writes can leave running forever. A silent live worker and a dead process look identical. Candidate and run files advance independently (C,D). |

## Changes to the transitions

- **A** — Ledger denial and candidate wall limits now lead to an explicit limit outcome. Rollback precedes the gap record. Candidate limits permit the next candidate. A run limit retains its cursor. The report can be read while its header identifies the stop. Provider exhaustion remains a separate branch.
- **B** — Answered → receipt or named estimate → charge once → release the current reservation → validate. Earlier attempts with no answer remain uncertain. A scope can report no spend, provider receipts, estimates or a mixture.
- **C** — Admission → create-only owner claim → periodic lease renewal, even with no stdout → guarded final write. A new manager lists record revisions and restores current records. Expiry → conditional interruption at the observed revision → retry on conflict. An old record without a lease goes to legacy ownership unknown. No remote transition can occur while every reader and writer is offline.
- **D** — Candidate fsync → GitHub snapshot → supervisor acknowledgement → next candidate. Missing acknowledgement prevents further analysis. Interrupted → eligible or manual-only → verify the snapshot and previous successes → wait for admission → deterministic child claim → load carry → skip paid identities. An existing child blocks duplicate automatic admission. Unavailable credentials, an inconsistent snapshot or failed storage can hold recovery pending. Normal segment pauses, cancellations, failures and finished reports do not enter this path.

The FastAPI lifespan owns the manager. It starts reconciliation before serving the first request and cancels the loop on shutdown. During the initial scan an unknown ID is temporarily unavailable. The archive refreshes while recovery or a run is active. Manual resume still validates the transaction, chain and candidate record. Automatic admission reuses only server configuration and the persisted selection.

### Live compatibility details

A retry starts a fresh attempt scope. A receipt delivered separately in that scope belongs to the next dispatch only. Provider totals win over component counts. A partial receipt contributes its available counts. Only an answer without a receipt earns a byte-based estimate. An exception releases the active reservation and records uncertain exposure separately. Late SDK completion cannot post a charge to another candidate.

The timer and stdout share one periodic publication slot. Initial admission, cancellation and terminal publication are separate transitions. The owner must renew before the safety window or stop the worker. A terminal write waits behind an earlier snapshot. Conditional writes protect a competing renewal and prevent an old owner from replacing a terminal record. If the process dies between child admission and copying its checkpoint, recovery follows the parent link. The live transcript, invariant assessment and selection plan travel with the full candidate rows.
