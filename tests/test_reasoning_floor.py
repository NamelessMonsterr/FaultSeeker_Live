"""Offline provider responses through the real request adapter and run reload."""
import pytest

from faultseeker.providers import load_registry
from tests.test_classify_failover import setup, addr, four_roles, role_reply
from tests.test_reply_contracts import completion, transport


@pytest.mark.parametrize("size", [1, 4])
def test_nemotron_short_answer(setup, monkeypatch, size):
    lane = "nemotron-3-ultra-nim"
    monkeypatch.setenv("FAULTSEEKER_ENABLED_MODELS", lane)
    monkeypatch.setenv("FAULTSEEKER_ANALYSIS_FALLBACK_MODELS", "")
    model = load_registry().resolve(lane)
    setup.c.model = lane
    client = setup.c.agent
    client.resolved, client.model, client.budget = model, model.model_id, model.budget
    if size == 4:
        four_roles(setup)
    setup.primary = lambda: role_reply(40, size=size)
    result = setup.c.run("offline", "eth")
    request, = setup.requests
    assert request["reasoning_effort"] == "low"
    assert request["max_tokens"] == 4096
    assert all(result["inspected_address"][addr(i)]["role"] == ["lending"] for i in range(1, size + 1))
    row, = setup.record()["stage_attempts"]["classify"]
    assert (row["model"], row["outcome"], row["completion_tokens"], row["output_cap"]) == (lane, "ok", 40, 4096)


@pytest.mark.parametrize("content,field", [(None, "reasoning_content"), ("  ", "reasoning")])
def test_reasoning_exhausted_survives_reload(setup, content, field):
    empty = completion(content, "length", 4096, 494)
    setattr(empty.choices[0].message, field, "x" * 3189)
    setup.primary = lambda: empty if len(setup.calls) == 1 else role_reply(40, size=1)
    setup.c.run("offline", "eth")
    first, second = setup.record()["stage_attempts"]["classify"]
    assert first["outcome"] == first["reason"] == "reasoning_exhausted"
    assert first["reasoning_chars"] == 3189
    assert first["completion_tokens"] == first["output_cap"] == 4096
    assert second["outcome"] == "ok" and setup.limits == [4096, 4096]


@pytest.mark.parametrize("method", ["query_json", "query_json_once"])
@pytest.mark.parametrize("key,limit", [("max_tokens", 256), ("max_completion_tokens", 8192)])
def test_structured_request_floor(monkeypatch, method, key, limit):
    client, sent = transport(monkeypatch, completion('{"ok":true}', count=40))
    client.resolved.extra_params = {key: limit}
    assert getattr(client, method)("ask") == {"ok": True}
    request, = sent
    assert request[key] == max(4096, limit)
    assert "reasoning_effort" not in request


def test_hidden_reasoning_is_not_visible_runaway_output(setup):
    reply = role_reply(3900, prompt=494)
    reply.choices[0].message.reasoning_content = "x" * 14000
    setup.primary = lambda: reply
    four_roles(setup)
    setup.c.run("offline", "eth")
    row, = setup.record()["stage_attempts"]["classify"]
    assert row["outcome"] == "ok" and row["completion_tokens"] == 3900


def test_role_sizing_above_floor(setup):
    batch = [addr(i) for i in range(1, 25)]
    for address in batch:
        setup.c.address_to_be_inspected[address] = {"function_calls": {}, "label": ""}
    setup.primary = lambda: role_reply(240, size=24)
    assert len(setup.c._ask_roles_batch(batch)) == 24
    assert setup.limits == [192 * 24]


@pytest.mark.parametrize("stage", ["rank", "analyze"])
def test_reasoning_failure_outside_classify(setup, monkeypatch, stage):
    from faultseeker.utils.agent import stage_attempt, ReasoningExhausted
    empty = completion(None, "length", 4096)
    empty.choices[0].message.reasoning_content = "hidden"
    client, sent = transport(monkeypatch, empty)
    with pytest.raises(ReasoningExhausted), stage_attempt(stage, "offline", "test"):
        client.query_json_once("ask")
    row, = setup.record()["stage_attempts"][stage]
    assert row["outcome"] == row["reason"] == "reasoning_exhausted"
    assert row["reasoning_chars"] == 6
    assert sent[0]["max_tokens"] == 4096


def test_declared_effort_lowered_only_for_structured_requests(monkeypatch):
    client, sent = transport(monkeypatch, completion('{"ok":true}'))
    client.resolved.extra_params["reasoning_effort"] = "high"
    client.query_json("ask")
    client.query_text("free text")
    assert [r["reasoning_effort"] for r in sent] == ["low", "high"]
