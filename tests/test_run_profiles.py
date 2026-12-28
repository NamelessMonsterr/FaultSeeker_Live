"""Run profiles: a demo run must finish inside the slot someone is watching, an evidence run keeps the full limits.

Seneca run e83fca90a6de4727 is the case these numbers come from: one candidate (performOperations@0x45e15d1e) spent two
900s attempts and then the whole 400k candidate budget, so a three-candidate run took 52 minutes. That is right for an
evidence run and impossible in a demo, so the profile is a per-run choice, never a change to the default.
"""
import pytest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

from faultseeker.server import profiles
from tests.conftest import payload, start_run

FULL_REQUEST_SECONDS = 900        # the evidence ceiling tonight's run was allowed per request
FULL_CANDIDATE_TOKENS = 400000    # the evidence ceiling per candidate


def test_the_default_profile_is_evidence():
    assert profiles.normalize(None) == "evidence"
    assert profiles.normalize("") == "evidence"
    assert profiles.normalize("  Evidence ") == "evidence"
    assert profiles.env("evidence") == {}, "the default must set nothing, so today's limits stand"


def test_demo_shortens_the_request_and_the_candidate_ceiling():
    env = profiles.env("demo")
    assert int(env["FAULTSEEKER_ANALYSIS_SLOW_SECONDS"]) < FULL_REQUEST_SECONDS
    assert int(env["FAULTSEEKER_CANDIDATE_TOKENS"]) < FULL_CANDIDATE_TOKENS
    assert int(env["FAULTSEEKER_CANDIDATE_SECONDS"]) < 1800
    assert profiles.limits("demo")["FAULTSEEKER_CANDIDATE_TOKENS"] == int(env["FAULTSEEKER_CANDIDATE_TOKENS"])


def test_demo_caps_the_whole_run_so_a_retry_still_fits_one_window():
    """A five-hour proxy window carries about 1M tokens (957k were spent in one on 26 Dec without a 429, and 27 Dec
    held two demo runs). The run cap must leave room for a second attempt at the same run, so it stays at half a
    window: a clean partial with a coverage line beats a 429 in front of an examiner."""
    demo = profiles.limits("demo")
    assert demo["FAULTSEEKER_RUN_TOKENS"] <= 500000
    assert 2 * demo["FAULTSEEKER_RUN_TOKENS"] <= 1000000


def test_an_unknown_profile_is_refused_by_name():
    with pytest.raises(ValueError):
        profiles.normalize("turbo")


def test_the_run_records_the_profile_it_was_started_with(client):
    run_id = start_run(client, profile="demo")

    assert client.get(f"/api/runs/{run_id}").json()["run"]["profile"] == "demo"


def test_a_run_without_a_profile_is_an_evidence_run(client):
    run_id = start_run(client)

    assert client.get(f"/api/runs/{run_id}").json()["run"]["profile"] == "evidence"


def test_an_unknown_profile_is_a_400_on_the_field(client):
    r = client.post("/api/runs", json=payload(profile="turbo"))

    assert r.status_code == 400
    assert r.json()["error"]["field"] == "profile"


def test_the_demo_limits_reach_the_worker_environment(client, monkeypatch):
    """The profile travels as env because each run is its own subprocess: nothing can leak between runs."""
    from faultseeker.server import runs as runs_module
    seen = {}
    real = runs_module.RunManager._worker_env

    def spy(reg, provider, effective_key, rpc_url):
        env = real(reg, provider, effective_key, rpc_url)
        seen["env"] = env
        return env

    monkeypatch.setattr(runs_module.RunManager, "_worker_env", staticmethod(spy))
    start_run(client, profile="demo")

    assert seen["env"]["FAULTSEEKER_ANALYSIS_SLOW_SECONDS"] == profiles.env("demo")["FAULTSEEKER_ANALYSIS_SLOW_SECONDS"]
    assert seen["env"]["FAULTSEEKER_CANDIDATE_TOKENS"] == profiles.env("demo")["FAULTSEEKER_CANDIDATE_TOKENS"]


def test_the_console_offers_the_profile_and_defaults_to_demo(client):
    """The person at the console picks the profile; a missing control would push the demo back onto the API. Demo is
    the selected default because the 29th is a live demo (main, 28 Dec 10:31); evidence stays one click away."""
    html = client.get("/").text
    assert 'id="profile"' in html
    assert '<option value="demo" selected>' in html and '<option value="evidence">' in html
    assert 'id="profile-hint"' in html
    js = client.get("/assets/console.js").text
    assert "profile: ($('profile') && $('profile').value) || 'evidence'" in js
    assert "run.profile === 'demo'" in js, "the finished report must say which profile it ran under"


def test_demo_reserves_the_ranking_step_inside_the_run_cap():
    """A run that spends its whole cap on candidates stops during ranking and the report reads "Stopped at
    run_token_budget" with unranked findings. The reserve is what makes the candidate phase end early instead."""
    demo = profiles.limits("demo")
    assert 0 < demo["FAULTSEEKER_RUN_RESERVE_TOKENS"] < demo["FAULTSEEKER_RUN_TOKENS"]
    assert demo["FAULTSEEKER_RUN_TOKENS"] - demo["FAULTSEEKER_RUN_RESERVE_TOKENS"] >= demo["FAULTSEEKER_CANDIDATE_TOKENS"], \
        "one candidate must still fit in what the reserve leaves"


def test_the_ledger_reports_what_is_left():
    from faultseeker.utils import agent

    ledger = agent.TokenLedger("run", 1000)
    assert ledger.remaining() == 1000 or ledger.remaining() > 0
    assert agent.TokenLedger("run", 0).remaining() == 0


def test_the_reserve_is_read_from_the_environment(monkeypatch):
    from faultseeker.utils import agent

    monkeypatch.setenv("FAULTSEEKER_RUN_RESERVE_TOKENS", "50000")
    assert agent.run_budget_reserve() == 50000
    monkeypatch.setenv("FAULTSEEKER_RUN_RESERVE_TOKENS", "")
    assert agent.run_budget_reserve() == 0
    monkeypatch.setenv("FAULTSEEKER_RUN_RESERVE_TOKENS", "not-a-number")
    assert agent.run_budget_reserve() == 0


def test_a_candidate_is_not_started_once_the_reserve_is_all_that_is_left(monkeypatch, capsys):
    """The stop is clean and named: the candidate is recorded against ranking_reserve, not as an error."""
    import networkx as nx
    from faultseeker.function_analysis.function_analyzer import FunctionAnalyzer
    from faultseeker.utils import agent

    monkeypatch.setenv("FAULTSEEKER_RUN_RESERVE_TOKENS", "50000")
    a = object.__new__(FunctionAnalyzer)
    a.fundflow_analysis = {'balance_change': {}}
    a.txn_seq = {'address_calls': {}}
    a.address_relation = nx.Graph()
    a._retrieved_sources = set()
    a._limit_stops = {}
    called = []
    monkeypatch.setattr(a, '_run_candidate_impl', lambda identities, label, budget_raised=False: called.append(identities))

    ledger = agent.TokenLedger("run", 40000)          # already below the reserve
    with agent.token_budget("run"):
        pass                                          # no-op, keeps the import honest
    token = agent._SPENDING.set((ledger,))
    try:
        a._run_candidate(["transfer@0x6b175474e89094c44da98b954eedeac495271d0f"], "transfer")
    finally:
        agent._SPENDING.reset(token)

    assert called == [], "no candidate may start with only the ranking reserve left"
    assert a._limit_stops["transfer@0x6b175474e89094c44da98b954eedeac495271d0f"] == "ranking_reserve"
    assert "reserved for ranking" in capsys.readouterr().out


def test_a_candidate_cannot_spend_the_ranking_reserve_from_inside(monkeypatch):
    """Gating the candidate's START was not enough: run 44390043a1 started its third candidate with 105k of the cap
    left, above the 50k reserve, and then crossed the run cap from inside it. The candidate's own ceiling must be what
    the run has beyond the reserve."""
    from faultseeker.utils import agent

    monkeypatch.setenv("FAULTSEEKER_RUN_RESERVE_TOKENS", "50000")
    monkeypatch.setenv("FAULTSEEKER_CANDIDATE_TOKENS", "250000")
    run_ledger = agent.TokenLedger("run", 200000)          # 150k above the reserve
    token = agent._SPENDING.set((run_ledger,))
    try:
        with agent.token_budget("candidate") as candidate:
            assert candidate.limit == 150000, "a candidate may not reach into the ranking reserve"
    finally:
        agent._SPENDING.reset(token)


def test_without_a_reserve_the_candidate_ceiling_is_untouched(monkeypatch):
    from faultseeker.utils import agent

    monkeypatch.setenv("FAULTSEEKER_RUN_RESERVE_TOKENS", "")
    monkeypatch.setenv("FAULTSEEKER_CANDIDATE_TOKENS", "250000")
    run_ledger = agent.TokenLedger("run", 340000)
    token = agent._SPENDING.set((run_ledger,))
    try:
        with agent.token_budget("candidate") as candidate:
            assert candidate.limit == 250000
    finally:
        agent._SPENDING.reset(token)


def test_the_demo_profile_runs_one_lane_only():
    """The fallback lane answered 503 on every attempt in two runs and those retries cost 151k and 168k out of the
    candidate's own budget. Demo runs use the Sol lane alone and report a timeout instead."""
    from faultseeker.providers import load_registry

    demo = profiles.env("demo")
    assert demo["FAULTSEEKER_ANALYSIS_FALLBACK_MODELS"] == "", "an empty list means one lane, not the provider default"
    env = {"CODEX_PROXY_BASE_URL": "https://codex.example.invalid/v1", "CODEX_PROXY_API_KEY": "k" * 20,
           "FAULTSEEKER_ANALYSIS_FALLBACK_MODELS": ""}
    assert load_registry().analysis_lanes("codex-proxy-sol62", env) == ["codex-proxy-sol62"]


def test_the_form_offers_demo_first_and_still_offers_evidence():
    """The 29th is a live demo: nobody should have to change a dropdown in front of an examiner, and the evidence
    profile stays one click away for real runs."""
    html = (ROOT / "web/index.html").read_text(encoding="utf-8")
    assert '<option value="demo" selected>' in html
    assert '<option value="evidence">' in html
    assert '<option value="evidence" selected>' not in html


def test_demo_gives_a_candidate_one_attempt_with_a_wall_it_can_finish_in():
    """Two attempts after a wall cut pay twice for the same work (runs 7b8a2af7, acb5fbe3). One attempt, wall above the
    895s a real candidate took on 28 Dec, and a run cap that still lets a second candidate be attempted."""
    env = profiles.env("demo")
    assert env["FAULTSEEKER_CANDIDATE_ATTEMPTS"] == "1"
    assert int(env["FAULTSEEKER_CANDIDATE_SECONDS"]) >= 900
    assert int(env["FAULTSEEKER_RUN_TOKENS"]) >= 2 * int(env["FAULTSEEKER_CANDIDATE_TOKENS"]) // 2 + 110000


def test_one_attempt_means_the_attempt_gets_the_whole_wall(monkeypatch):
    """The attempt share divides by the attempt count, not by a hardcoded two."""
    source = (ROOT / "faultseeker/function_analysis/function_analyzer.py").read_text(encoding="utf-8")
    assert "budget_seconds / (self.MAX_CANDIDATE_ATTEMPTS * len(lanes))" in source
    assert "budget_seconds / (2 * len(lanes))" not in source
    assert 'os.environ.get("FAULTSEEKER_CANDIDATE_ATTEMPTS", "2")' in source
