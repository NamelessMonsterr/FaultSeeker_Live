"""Run profiles: a named set of limits for ONE run.

An evidence run needs the full limits, because a slow candidate is still a candidate that can reach a verdict: Seneca's
performOperations@0x45e15d1e used two 900s attempts before it ran out of budget. A demo run needs the opposite - three
candidates inside a slot someone is watching - so it trades depth for finishing.

The profile is chosen per run and travels to the worker as environment, which is how every other limit already reaches
it: each run is its own subprocess, so one run's profile can never leak into another's.
"""

DEFAULT = "evidence"

PROFILES = {
    # 240s per request instead of the 600-900s evidence ceiling, a 150k candidate ceiling instead of 400k, and a 600s
    # candidate wall clock instead of 1800s. Three candidates that each stall cost ~12 minutes here, not ~50.
    "demo": {
        "FAULTSEEKER_ANALYSIS_SLOW_SECONDS": "240",
        "FAULTSEEKER_CANDIDATE_TOKENS": "150000",
        "FAULTSEEKER_CANDIDATE_SECONDS": "600",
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
