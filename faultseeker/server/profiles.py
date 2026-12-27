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
        "FAULTSEEKER_ANALYSIS_SLOW_SECONDS": "360",
        "FAULTSEEKER_CANDIDATE_TOKENS": "250000",
        "FAULTSEEKER_CANDIDATE_SECONDS": "900",
        # The whole run, not one candidate. The proxy account allows roughly 370-400k tokens per five-hour window, so a
        # demo that reached for three candidates at 250k each would die on a 429 mid-run, which is worse than a clean
        # partial. 340k finishes inside one window and leaves the coverage line to say what the cap cost.
        "FAULTSEEKER_RUN_TOKENS": "340000",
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
