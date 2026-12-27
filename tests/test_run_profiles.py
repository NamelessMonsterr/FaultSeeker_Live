"""Run profiles: a demo run must finish inside the slot someone is watching, an evidence run keeps the full limits.

Seneca run e83fca90a6de4727 is the case these numbers come from: one candidate (performOperations@0x45e15d1e) spent two
900s attempts and then the whole 400k candidate budget, so a three-candidate run took 52 minutes. That is right for an
evidence run and impossible in a demo, so the profile is a per-run choice, never a change to the default.
"""
import pytest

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


def test_demo_caps_the_whole_run_inside_one_proxy_window():
    """Three candidates at 250k each would reach for 750k against a window of roughly 370-400k, so the run cap is what
    keeps a demo from dying on a 429 mid-run. A clean partial with a coverage line is the better outcome."""
    demo = profiles.limits("demo")
    assert demo["FAULTSEEKER_RUN_TOKENS"] <= 350000
    assert demo["FAULTSEEKER_RUN_TOKENS"] < 3 * demo["FAULTSEEKER_CANDIDATE_TOKENS"]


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


def test_the_console_offers_the_profile_and_defaults_to_evidence(client):
    """The person at the console picks the profile; a missing control would push the demo back onto the API."""
    html = client.get("/").text
    assert 'id="profile"' in html
    assert '<option value="evidence" selected>' in html and '<option value="demo">' in html
    assert 'id="profile-hint"' in html
    js = client.get("/assets/console.js").text
    assert "profile: ($('profile') && $('profile').value) || 'evidence'" in js
    assert "run.profile === 'demo'" in js, "the finished report must say which profile it ran under"
