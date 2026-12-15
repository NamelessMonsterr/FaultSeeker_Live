"""The self ping that keeps a free Render instance awake (OFFLINE; the HTTP client is a fake transport).

A spin-down kills a long analysis with the container, so the instance asks its own public health path for a request on
a timer. These tests pin the switch, the interval floor, the failure path and that the ping actually goes to /api/health.
"""
import asyncio

import httpx
import pytest

try:
    from faultseeker.server import keepalive
except ImportError as exc:
    pytest.skip(f"full requirements not installed: {exc}", allow_module_level=True)


def test_the_ping_is_off_without_a_public_url(monkeypatch):
    monkeypatch.delenv("FAULTSEEKER_SELF_PING_URL", raising=False)
    monkeypatch.delenv("RENDER_EXTERNAL_URL", raising=False)
    monkeypatch.delenv("FAULTSEEKER_SELF_PING", raising=False)
    assert keepalive.config() == (None, 0)


def test_the_ping_can_be_switched_off(monkeypatch):
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://example.test")
    for value in ("off", "0", "FALSE", "no"):
        monkeypatch.setenv("FAULTSEEKER_SELF_PING", value)
        assert keepalive.config() == (None, 0), value


def test_the_interval_has_a_floor_and_the_url_is_normalised(monkeypatch):
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://example.test/")
    monkeypatch.setenv("FAULTSEEKER_SELF_PING_SECONDS", "5")
    assert keepalive.config() == ("https://example.test", 60)
    monkeypatch.setenv("FAULTSEEKER_SELF_PING_SECONDS", "nonsense")
    assert keepalive.config() == ("https://example.test", keepalive.DEFAULT_INTERVAL_SECONDS)
    # The single-E spelling is a trap that cost a night of timeouts: it must not be read.
    monkeypatch.setenv("FAULTSEKER_SELF_PING_SECONDS", "120")
    assert keepalive.config() == ("https://example.test", keepalive.DEFAULT_INTERVAL_SECONDS), "single-E spelling is not read"


def test_it_requests_the_public_health_path_and_survives_a_failure(monkeypatch):
    seen = []

    def handler(request):
        seen.append(str(request.url))
        if len(seen) == 1:
            raise httpx.ConnectError("boom", request=request)
        return httpx.Response(200, json={"status": "ok"})

    async def go():
        task = asyncio.create_task(keepalive._ping_forever("https://example.test", 0, transport=httpx.MockTransport(handler)))
        for _ in range(500):
            if len(seen) >= 2:
                break
            await asyncio.sleep(0.01)
        await keepalive.stop(task)

    asyncio.run(go())
    assert seen[:2] == ["https://example.test/api/health"] * 2
