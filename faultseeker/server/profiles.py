"""Run profiles: a named set of limits for ONE run.

An evidence run needs the full limits, because a slow candidate is still a candidate that can reach a verdict: Seneca's
performOperations@0x45e15d1e used two 900s attempts before it ran out of budget. A demo run needs the opposite - three
candidates inside a slot someone is watching - so it trades depth for finishing.

The profile is chosen per run and travels to the worker as environment, which is how every other limit already reaches
it: each run is its own subprocess, so one run's profile can never leak into another's.
"""

DEFAULT = "evidence"

PROFILES = {
    # Sized from two measured runs, not from a guess. The first cut (240s / 150k / 600s) cut every candidate of run
    # fb49ac04a1bd4905 at 150k while it was still working: 105k charged, ~50k more requested, three times over.
    # 360s sits above the 277s a real candidate took on the evidence run; 250k sits above the ~150-160k a candidate
    # actually needs; 900s bounds the candidate without bounding the run. One or two candidates finishing inside
    # ~20 minutes is what a demo slot needs, and the coverage line still says what was not analysed.
    "demo": {
        # 600s is the agent's own default request ceiling, and 360s is what broke the 6.1 lane: run 00d140c01cd04138
        # (Bybit, codex-proxy-sol, demo) spent both 450s attempts of its first candidate without a verdict - 88,843
        # tokens in one and 91,469 in the other - because requests that run past 360s are cut and re-sent whole. On
        # 6.2 the same candidate finished in 241s and 47,178 tokens, which is why 360s looked right when only 6.2
        # had been measured. A lane that needs longer per request must be allowed it, or the retries cost the run.
        "FAULTSEEKER_ANALYSIS_SLOW_SECONDS": "600",
        # ONE attempt per candidate. Two attempts meant a candidate that overran its wall was cut and then re-sent its
        # whole prompt, paying twice and failing twice: run 7b8a2af7220848b2 spent 150,135 tokens in attempt 1 and
        # 89,223 in attempt 2 on the same candidate, and run acb5fbe31eee468e spent 231,628 the same way. One attempt
        # with a wall long enough to finish is the shape that works.
        "FAULTSEEKER_CANDIDATE_ATTEMPTS": "1",
        # The wall of that single attempt. A candidate that took 601s (26 Dec) and one that took 895s (28 Dec) both
        # finish inside 1,200s; the retry after a wall cut is what used to make those two runs cost double.
        "FAULTSEEKER_CANDIDATE_SECONDS": "1200",
        "FAULTSEEKER_CANDIDATE_TOKENS": "250000",
        # The whole run, not one candidate. 500k is sized so two candidates can be ATTEMPTED after Stage 1 (about 110k)
        # even when the first spends its full 250k ceiling: at 340k the second candidate was started with 50k and the
        # third with nothing, which is how a demo reported 0 of 3 with two candidates never really tried.
        "FAULTSEEKER_RUN_TOKENS": "500000",
        # 50k of that cap belongs to the ranking stage and nothing else. Without it a run that spends the cap on
        # candidates stops during ranking and the report reads "Stopped at run_token_budget" with unranked findings;
        # with it the candidate phase ends early, the ranking completes, and the coverage line names what it cost.
        "FAULTSEEKER_RUN_RESERVE_TOKENS": "50000",
        # One lane only. The fallback lane (gemini-3.8-flash) answered 503 "high demand" on every attempt in runs
        # 44390043a1 and c664b521, and those retries cost 151k and 168k tokens out of a candidate's own budget, which
        # starved the candidates that came after. A candidate that times out here stops and reports instead of paying
        # for a lane that is already failing.
        "FAULTSEEKER_ANALYSIS_FALLBACK_MODELS": "",
    },
    # Named explicitly so a caller can say it out loud; it sets nothing, so the defaults stand.
    "evidence": {},
}


def normalize(value):
    """The profile name for a request: the default when absent, or one of PROFILES. Raises ValueError otherwise."""
    name = str(value or "").strip().lower()
    if not name:
        return DEFAULT
    if name not in PROFILES:
        raise ValueError(name)
    return name


def env(name):
    """The environment overrides that implement this profile (empty for the default)."""
    return dict(PROFILES.get(name) or {})


def limits(name):
    """The same overrides as numbers, for a report that has to state what the run was allowed."""
    out = {}
    for key, value in env(name).items():
        try:
            out[key] = int(value)
        except (TypeError, ValueError):
            out[key] = value
    return out
