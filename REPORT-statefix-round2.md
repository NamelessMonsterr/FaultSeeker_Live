# FaultSeeker statefix round 2 — REPORT

Date: 29 Dec 2026. Exam showing 11:00 IST; deploy + test before that.
No live site touched, no run started. Local test suite only.

## Base and deliverables

- GitHub base: `NamelessMonsterr/FaultSeeker_Live`, branch
  `diagnosis/transcript-and-invariant`, head `a9666d83b074e1594fd214bcbb51fa3b83247234`.
- Working tree: reaudit zip tree (= pristine 41bc4b7 + Sonnet 9 state fixes
  [= a9666d8 content] + reaudit 6 fixes), verified 322/334 files byte-identical
  to a9666d8 file list; the 12 differing files are the reaudit fixes plus
  MANIFEST/REPORTING_CHANGES/index asset-version. PR diff against a9666d8
  therefore includes the reaudit fixes. `web/index.html` in this tree is the
  pristine/reaudit copy; check the console asset-version line on review.
- Defensive patch (`FaultSeeker-41bc4b7-defensive-fixes.zip`): NOT applied.
  It is a separate auth/defensive set on a third base tree; applying it to
  pristine would silently drop state fixes, and two deploy regressions must
  be decided first (FORWARDED_ALLOW_IPS on Render or the per-IP login limit
  becomes a global 5-failures/15-min lockout; origin scheme check 403s all
  POSTs on local Docker http). Ship later as one patched tree with those
  settings right.
- Evidence the filtered demo path works on the current build: run dd95f1f3,
  6m23s, 58,874 tokens, 1/53 analysed, same donateToReserves finding.
  The 7200s replay timeout is a real code defect but was NOT the cause of
  anything that morning; the 6:58 run completed at 7:05.

## Acceptance evidence

New tests: `tests/test_statefix_round2.py` (8 tests). Run against the
unfixed reaudit base tree: **8 failed**. Run against this tree: **8 passed**.
Baseline suite (reaudit tree): **1582 passed, 5 skipped**.
Final suite: see Progress log.

## Fixes

1. **Pre-scope LIMITED forever** — coverage now carries two axes:
   `report_status` stays honest LIMITED for 1-of-53 (no manufactured
   COMPLETE badge), plus `scope_status`/`requested_complete`
   (`requested_complete` when the requested scope finished).
   `faultseeker/function_analysis/function_analyzer.py` `_compute_coverage`,
   `faultseeker/utils/report_state.py` `state()`,
   `faultseeker/server/results.py` normalize preserves both.
2. **Ranking reserve never returned** — effective reserve scales with the
   selected scope: `min(configured, 5000 + 1000 x selected)` (observed
   ranking cost ~0.7-1k tokens for one finding; 50k held for a 1-candidate
   scope starved candidates). Candidate ceiling in
   `faultseeker/utils/agent.py` honours `ledger.reserve_cap`.
   `function_analyzer.py` `_run_candidate`.
3. **only_candidates after narrowing / checksum** — parsed, address-normalized
   (`_identity`) and applied BEFORE narrowing on both API and env paths;
   narrowing is skipped entirely when a request scope is named, so a named
   candidate can never be narrowed away. `function_analyzer.py`
   `_review_function_calls`.
4. **Console filter field not resetting** — candidate fields are scoped to
   one transaction (`state.candidateTxn`, `resetCandidateFields()`): cleared
   on transaction change (typed or preset) and after a successful submit.
   Also the stale "analysis running" banner now clears when the run finishes
   while sitting on setup (15s refresh + hide when no active run).
   `web/assets/console.js`. Until deployed: reload the page or clear the
   box before each run.
5. **Reconciler resurrection after restart** — `_reconcile` loads persisted
   local meta (`_load`) when nothing is in memory; a persisted terminal
   state (or persisted `cancel_requested`, now stored in meta) is published
   as-is instead of interrupted/continued. `faultseeker/server/runs.py`.
   Limit: container replacement with no local disk still cannot distinguish;
   that needs a history tombstone (not done).
6. **Pending rows wrong cause** — pending records carry their own
   `stop_reason`; pipeline and results no longer overwrite a per-candidate
   cause with the global pause cause. `function_analyzer.py`
   `function_results`, `faultseeker/core/pipeline.py`,
   `faultseeker/server/results.py`.
7. **Provider window** — reactive: `usage_limit_reached` 429 is terminal for
   the window (no retry ladder, no further candidates burned); the candidate
   stays pending, the run pauses (`provider_outage` + reset time surfaced).
   `faultseeker/utils/agent.py`, `function_analyzer.py`. Proactive:
   `faultseeker/server/provider_window.py` estimates window spend from local
   run metas (server-held codex_proxy key only), shrinks the run cap to the
   estimated remainder at admission, refuses (409
   `provider_window_exhausted` + `resets_at`) only on a provider-reported
   future reset or when nothing usable remains. Config:
   `FAULTSEEKER_PROVIDER_WINDOW_TOKENS` (default 370000, 0 disables),
   `FAULTSEEKER_PROVIDER_WINDOW_SECONDS` (18000),
   `FAULTSEEKER_PROVIDER_WINDOW_PROVIDER` (codex_proxy). Note the conflict:
   history says ~370k/5h, one test records ~957k spent in a window without
   a 429 — hence operator config, and the estimate only shrinks/refuses at
   the margin; set the env to the real window size once known.
8. **Replay subprocess 7200s** — timeout now bounded shorter than the run
   timeout (`FAULTSEEKER_REPLAY_TIMEOUT_SECONDS`, default 900, capped below
   `FAULTSEEKER_RUN_TIMEOUT`), output streamed with heartbeat lines
   (`[replay] cast still running ...`), process group killed on timeout.
   `faultseeker/data_collection/txn_replayer.py`.

## Protected features (verified present)

- "Only these candidates" filter end-to-end: `web/index.html` field ->
  `console.js` -> `app.py` -> `runs.py` -> `FAULTSEEKER_ONLY_CANDIDATES` ->
  analyzer (now normalized + pre-narrowing).
- Etherscan NOTOK surfacing: `faultseeker/data_collection/source_fetcher.py:97`
  unchanged.

## Deliberately not fixed (and why)

- Full 53-candidate chain completion: capacity, not a bug (3-6.4M tokens vs
  500k run cap / ~370k window; 9-18 windows). Clean = requested scope
  completes, stated honestly.
- Defensive auth patch: separate tree + two deploy decisions (above).
- Remaining audit findings beyond the six + window + replay: recorded in the
  audit/addendum; not touched to protect the 11:00 showing. Notable still
  open: cold-start keycheck retry, stale-tree guard in repo, late provider
  replies settling newer reservations, completed-without-report path
  (1990c39f) unproven, BSC source fallback unproven live.
- Engine/discovery/scheduling/retry/token limits unchanged except the
  documented state defects above (reserve scaling, window cap shrink).

## Progress log

- Baseline reaudit tree: 1582 passed, 5 skipped (358s).
- New round-2 tests: 8 failed on base, 8 passed on fixed tree.
- Targeted (round2 + profiles + failover + report_state + transitions):
  64 passed.
- Full suite on fixed tree: 1590 passed, 5 skipped (308s). First full run had 6 replay-mock failures; _run_cast now keeps the subprocess.run seam with heartbeat thread + bounded timeout, reran green.
- Zip: `FaultSeeker_Live-statefix-round2.zip` (complete tree, top folder
  `FaultSeeker_Live-41bc4b7`, no logs/caches/keys).
- PR: branch `statefix/round2-implicit-machines` from a9666d8, base
  `diagnosis/transcript-and-invariant`, open for review, no merge/auto-merge.
  (Link filled at delivery; if GitHub writes are blocked, zip is the
  deployable deliverable and PR follows.)
