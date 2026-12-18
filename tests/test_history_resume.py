"""The off-box record must be readable back under the name the deployment actually sets.

fetch_candidates read "FAULTSEKER_HISTORY_TOKEN" (one E), a name nothing sets, so the candidate record could
never be read back and every resume after a container restart started cold - the one case the record exists for.
"""
import base64
import json

import pytest

from faultseeker.server import history


def test_the_token_is_read_from_the_name_the_deployment_sets(monkeypatch):
    monkeypatch.delenv("FAULTSEKER_HISTORY_TOKEN", raising=False)
    monkeypatch.setenv("FAULTSEEKER_HISTORY_TOKEN", "tok-correct")
    assert history._token() == "tok-correct"


def test_the_old_misspelled_name_still_works_when_it_is_the_only_one(monkeypatch):
    monkeypatch.delenv("FAULTSEEKER_HISTORY_TOKEN", raising=False)
    monkeypatch.setenv("FAULTSEKER_HISTORY_TOKEN", "tok-old")
    assert history._token() == "tok-old"


def test_the_candidate_record_is_fetched_with_the_correct_token(monkeypatch):
    monkeypatch.delenv("FAULTSEKER_HISTORY_TOKEN", raising=False)
    monkeypatch.setenv("FAULTSEEKER_HISTORY_TOKEN", "tok-correct")
    seen = {}

    def fake_request(url, token, method, payload=None):
        seen["url"], seen["token"] = url, token
        return {"content": base64.b64encode(b'{"identities": ["mint@0xabc"], "ok": true}\n').decode()}

    monkeypatch.setattr(history, "_request", fake_request)
    text = history.fetch_candidates("run123")
    assert seen["token"] == "tok-correct", "the record must be read with the token the deployment sets"
    assert json.loads(text.splitlines()[0])["identities"] == ["mint@0xabc"]


def test_a_missing_record_is_none_not_an_error(monkeypatch):
    monkeypatch.setenv("FAULTSEEKER_HISTORY_TOKEN", "tok-correct")

    def fake_request(url, token, method, payload=None):
        import urllib.error
        raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

    monkeypatch.setattr(history, "_request", fake_request)
    assert history.fetch_candidates("run123") is None
    assert history.fetch_record("run123") is None


def test_the_run_record_comes_back_parsed(monkeypatch):
    monkeypatch.setenv("FAULTSEEKER_HISTORY_TOKEN", "tok-correct")
    document = {"id": "run123", "txn_hash": "0xabc", "chain": "eth", "state": "cancelled"}

    def fake_request(url, token, method, payload=None):
        return {"content": base64.b64encode(json.dumps(document).encode()).decode()}

    monkeypatch.setattr(history, "_request", fake_request)
    assert history.fetch_record("run123") == document


def test_no_token_means_no_fetch(monkeypatch):
    monkeypatch.delenv("FAULTSEEKER_HISTORY_TOKEN", raising=False)
    monkeypatch.delenv("FAULTSEKER_HISTORY_TOKEN", raising=False)
    assert history.fetch_candidates("run123") is None
    assert history.fetch_record("run123") is None
