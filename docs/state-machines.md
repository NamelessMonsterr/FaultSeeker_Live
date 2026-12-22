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
