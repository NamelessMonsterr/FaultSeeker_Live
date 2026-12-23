# FaultSeeker state machines

This inventory describes the supplied d4a9a19 source before the changes below. Arrows denote transitions, including those encoded only by flags, file presence, counters or control flow.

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

## Updated transitions

- A probe or key check acquires a bounded provider thread or fails fast. The caller stops waiting at the wall deadline even if the SDK ignores its socket timeout. A blocked thread holds its slot until it returns. There are eight slots per process. The probe limit is the smaller of 30 seconds and the configured provider timeout. The key check defaults to eight seconds. Model attempts use the provider limit or 120 seconds by default, shortened by any enclosing deadline.
- The supervisor passes a monotonic deadline to its worker. The configured `FAULTSEEKER_RUN_TIMEOUT` still controls the hard stop. The worker reserves the smaller of 60 seconds and 10% of that window for publication. Time spent before review counts against the window. The Linux worker also arms a timer while attempting a candidate. An interrupted attempt rolls back and stays pending.
- Each finished item appends a durable JSON line to `runs/<id>/candidates.jsonl` under the server data directory. The first row includes the selection plan. A resume restores earlier outcomes, evidence, reductions and findings, copies valid rows into the new checkpoint and skips settled identities. The next segment only needs its immediate predecessor. History uploads remain best effort.
- A published segment has run state `completed`. A partial segment reports `summary.paused = true`, `summary.resume_at` and `summary.resume_from`. Submit another `POST /api/runs` with the same transaction hash and chain and the returned `resume_from` ID. The request revalidates the model and RPC options. A known short or missing record returns HTTP 503. Collection and ranking can run again. Only the final segment requests the findings ranking.
- During review the analyzer owns candidate errors, including provider failures. A failed item records its bounded reason and later items proceed. Pending, failed and omitted items have separate dispositions. A local error on the only item yields limited coverage. Total model failure with no usable analysis retains the existing failed-run contract and records the individual reasons in the summary.

## Rebase inventory at 68ff007, before editing source

The earlier tables document the history of this tree. These are the additional edges and stuck states at the supplied revision.

| Machine | Current transitions | Failure or stuck state |
| --- | --- | --- |
| Provider and token accounting | Fit → deadline → bounded thread → pace → transport → receipt line → validate or retry. The worker accumulates usage and the supervisor sums tagged lines. | No TokenLedger or call reservation exists here. A total-only receipt is discarded. A missing receipt charges nothing. A late provider thread can still report after its caller stopped waiting (B). |
| Candidate | Pending → prepare → snapshot → attempt → commit or rollback. Attempt timeouts can retry. Segment expiry leaves the identity pending. A settled failure is carried as a gap. | There is no token-cap transition. A local attempt deadline can be recorded as a provider deadline, and all failures without examined items can abort review (A). |
| Report and run | Accepted → active → pump → drain → synchronous finish → release → terminal upload. Success and paused segments both use completed. | Only a resume cursor diverts the success headline. An ordinary returned limit gap would still say Report ready (A). |
| Off-box record | Line-driven flush when due → in-flight marker → clear. Terminal publication is unconditional when enabled. JSONL uploads proceed independently. | Silent workers do not renew. Writes can race. Only local records are interrupted. The off-box copy can remain running indefinitely (C). |
| Restart and console | Startup scans disk → list and poll local records → manual fallback by known ID → verify count, chain and transaction → new worker. Inherited rows are copied atomically and announced before new work. | Cold disk hides the archive. No automatic continuation exists. A missing or lagging checkpoint can cause repeated work. An inherited marker and a new-row marker need distinct handling (D). |

## Transitions after the rebase

| Machine | Transitions and exit conditions | Remaining boundary |
| --- | --- | --- |
| Call and accounting (B) | The caller checks run and candidate headroom before reserving one outgoing request. A receipt settles the stated total or the available components. A reply without usage settles a labelled estimate. Validation may request another answer. Success, timeout, exception and cancellation release the reservation. A refused request spends nothing. Only the waiting caller settles returned replies. | The SDK thread may outlive a timeout. A reply the caller never receives has unknown provider cost. The estimate cannot measure hidden reasoning. |
| Candidate and report (A) | A local token or time stop rolls back attempt state and retains the identity, spend and typed reason. A candidate stop leaves later identities eligible. A run stop sets the cursor and a fresh segment can retry the unfinished identity. Segment expiry continues to leave work pending. Completed, omitted and ordinary failed rows retain their previous semantics. Reports with stops retain a downloadable result and show a stopped headline. | The final ranking can itself hit the run cap. A candidate limit is a named coverage gap carried forward on resume. A genuine total provider outage still fails. |
| Run and publication (C) | When enabled, create a unique ownership claim before spawning. Progress or a timer reserves the same flush interval. A successful renewal extends the lease. Imminent expiry without renewal stops the worker. Finalization releases admission synchronously, serializes the terminal write behind earlier writes and clears the lease. Cancellation suppresses continuation. | No process can repair a record while the service is asleep. A new manager scans again even if a lease was valid on its first scan. A legacy record has no owner proof. |
| History and ownership (C) | Inventory → compare file revisions → restore a live or terminal record, or close a stranded one. An expired owner becomes interrupted with a timestamp, error and reason. A competing renewal or finish invalidates the stale revision. A failed conditional write is reconsidered on a later scan. | Unavailable storage, malformed records or lost credentials prevent verified recovery. No local folder is needed to discover records. |
| Checkpoint and continuation (D) | Append and sync a row or atomically copy inherited rows → announce count → upload JSONL → confirm the same count → acknowledge on stdin. With history enabled a failed upload blocks further work. On restart, verify identities, transaction, chain, prior outcomes and counts. Trace back through parents if a child died before copying its input. Revalidate the model and server credentials. An available slot and a create-only deterministic child claim allow one continuation. | A valid recorded identity is skipped. Work between the last durable acknowledgement and a crash may need repeating. An invalid or known missing checkpoint blocks automatic admission. User keys and custom RPCs must be supplied again. |
| Console (A, C, D) | Loading history → poll during recovery → archived or active state. A recovering deep link retries while the inventory loads. Interrupted records show the error, children show the parent ID, and limit stops override the completion badge and report title. | A restored normalized report can be viewed without the original raw file. Historical records lacking a report cannot recreate it. |
