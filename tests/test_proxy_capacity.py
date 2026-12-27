"""The Codex proxy's capacity 429 is retried with a bounded backoff, its calls never overlap, and no other 4xx is retried."""
import threading
import time
from types import SimpleNamespace

import httpx
import pytest
from openai import APIStatusError

from faultseeker.utils import agent
from tests.test_reply_contracts import completion, transport


def capacity_error(code="turn_rate_limit_exceeded", status=429, message="Codex is at capacity, please try again later"):
    request = httpx.Request("POST", "https://proxy.example/v1/chat/completions")
    body = {"code": code, "message": message}
    response = httpx.Response(status, request=request, json=body)
    return APIStatusError(message, response=response, body=body)


@pytest.fixture
def sleeps(monkeypatch):
    seen = []
    monkeypatch.setattr(agent, "sleep", seen.append)
    return seen


def scripted(client, sent, *answers):
    """Answer with each queued item; an exception instance is raised instead of returned."""
    queue = list(answers)

    def request(**kwargs):
        sent.append(kwargs)
        item = queue[min(len(queue), len(sent)) - 1]
        if isinstance(item, Exception):
            raise item
        return item

    client._client.chat.completions.create = request


def test_capacity_429_is_retried_then_answered(monkeypatch, sleeps):
    client, sent = transport(monkeypatch, completion('{"ok":true}', count=40))
    scripted(client, sent, capacity_error(), completion('{"ok":true}', count=40))
    assert client.query_json_once("ask") == {"ok": True}
    assert len(sent) == 2
    assert sleeps == [agent.PROXY_CAPACITY_BACKOFF[0]]


def test_capacity_429_retries_are_bounded(monkeypatch, sleeps):
    client, sent = transport(monkeypatch, completion('{"ok":true}', count=40))
    scripted(client, sent, capacity_error())
    with pytest.raises(agent.ProviderFailure) as err:
        client.query_json_once("ask")
    assert err.value.status == 429
    assert len(sent) == len(agent.PROXY_CAPACITY_BACKOFF) + 1
    assert sleeps == list(agent.PROXY_CAPACITY_BACKOFF)


def test_a_different_429_code_is_not_retried_here(monkeypatch, sleeps):
    client, sent = transport(monkeypatch, completion('{"ok":true}', count=40))
    scripted(client, sent, capacity_error(code="rate_limit_exceeded"))
    with pytest.raises(agent.ProviderFailure):
        client.query_json_once("ask")
    assert len(sent) == 1
    assert sleeps == []


def test_a_capacity_body_on_another_4xx_is_not_retried(monkeypatch, sleeps):
    client, sent = transport(monkeypatch, completion('{"ok":true}', count=40))
    scripted(client, sent, capacity_error(status=400))
    with pytest.raises(agent.ProviderFailure):
        client.query_json_once("ask")
    assert len(sent) == 1
    assert sleeps == []


def test_the_backoff_never_outlasts_the_deadline(monkeypatch, sleeps):
    client, sent = transport(monkeypatch, completion('{"ok":true}', count=40))
    scripted(client, sent, capacity_error())
    with pytest.raises(agent.ProviderFailure):
        with agent.deadline(1.5):
            client.query_json_once("ask")
    assert len(sent) == 1
    assert sleeps == []


CODEX_ENV = {"CODEX_PROXY_BASE_URL": "https://codex.example.invalid/v1", "CODEX_PROXY_API_KEY": "k" * 20}


def test_the_sol_entry_resolves_to_its_own_model_id():
    from faultseeker.providers import load_registry
    resolved = load_registry().resolve("codex-proxy-sol", CODEX_ENV)
    assert (resolved.provider.id, resolved.model_id) == ("codex_proxy", "gpt-6.1-sol-low")


def test_the_sol_entry_can_serve_as_the_analysis_fallback():
    from faultseeker.providers import load_registry
    env = dict(CODEX_ENV, CODEX_PROXY_MODEL="codex-exact",
               FAULTSEEKER_ENABLED_MODELS="codex-proxy,codex-proxy-sol",
               FAULTSEEKER_ANALYSIS_FALLBACK_MODELS="codex-proxy-sol")
    assert load_registry().analysis_lanes("codex-proxy", env) == ["codex-proxy", "codex-proxy-sol"]


def test_codex_proxy_calls_are_strictly_sequential(monkeypatch, sleeps):
    client, sent = transport(monkeypatch, completion('{"ok":true}', count=40))
    client.resolved.provider = SimpleNamespace(id="codex_proxy")
    guard = threading.Lock()
    live = {"now": 0, "most": 0}

    def request(**kwargs):
        with guard:
            live["now"] += 1
            live["most"] = max(live["most"], live["now"])
        time.sleep(0.05)
        with guard:
            live["now"] -= 1
        sent.append(kwargs)
        return completion('{"ok":true}', count=40)

    client._client.chat.completions.create = request
    threads = [threading.Thread(target=client.query_json_once, args=("ask",)) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert live["most"] == 1, "two calls to the proxy overlapped"
    assert len(sent) == 2


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
def test_no_other_client_error_is_retried(monkeypatch, sleeps, status):
    client, sent = transport(monkeypatch, completion('{"ok":true}', count=40))
    scripted(client, sent, capacity_error(status=status))
    with pytest.raises(agent.ProviderFailure):
        client.query_json_once("ask")
    assert len(sent) == 1
    assert sleeps == []


def test_the_sol_62_entry_resolves_to_the_proxys_own_6_2_id():
    """The proxy's /v1/models lists gpt-6.2-sol-low; the lane must carry that exact string, not a guess."""
    from faultseeker.providers import load_registry
    resolved = load_registry().resolve("codex-proxy-sol62", CODEX_ENV)
    assert (resolved.provider.id, resolved.model_id) == ("codex_proxy", "gpt-6.2-sol-low")


def test_the_sol_62_lane_declares_a_context_window_big_enough_to_analyse():
    """Without a limits block the budget falls back to 8,192 and every candidate dies InputLimitExceeded (demo run
    7f07bfa8, 27 Dec: three candidates failed in under 30s each with 504 bytes of request refused)."""
    from faultseeker.providers import load_registry
    spec = load_registry().find("codex-proxy-sol62")
    assert spec is not None and spec.limits and spec.limits.get("context_tokens", 0) >= 100000
