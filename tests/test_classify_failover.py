"""Offline classify through GPTAgent, the worker marker stream and the run record."""
import json
import threading
import time
from types import SimpleNamespace

import pytest

from faultseeker.server import history, runs
from faultseeker.utils import agent
from tests.test_stage_timeouts import classifier, addr
from tests.test_provider_resilience import status_error

PRIMARY = "qwen4-35b-nim"
BACKUP = "gemini-3.8-flash"


def answer(text='{"a1":["lending"]}'):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text))])


@pytest.fixture
def setup(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("FAULTSEEKER_ISOLATED_RUN", "1")
    monkeypatch.setenv("FAULTSEEKER_ENABLED_MODELS", f"{PRIMARY},{BACKUP}")
    monkeypatch.setenv("FAULTSEEKER_ANALYSIS_FALLBACK_MODELS", BACKUP)
    monkeypatch.setenv("FAULTSEEKER_CLASSIFY_TIMEOUT_SECONDS", ".2")
    monkeypatch.setenv("GEMINI_API_KEY", "offline")
    monkeypatch.setattr(agent, "_RATE_SLOTS", {})
    monkeypatch.setattr(runs.settings, "RUNS_DIR", tmp_path)
    state = SimpleNamespace(calls=[], limits=[], requests=[], release=threading.Event(), backup=answer, primary=answer)

    def request(lane, **kw):
        state.requests.append(kw)
        state.calls.append((lane, kw["timeout"]))
        state.limits.append(kw.get("max_tokens"))
        return (state.primary if lane == PRIMARY else state.backup)()

    def silent():
        state.release.wait(5)
        return answer()

    def fail():
        raise status_error(504)

    state.silent, state.fail = silent, fail
    state.c = classifier(monkeypatch, 120, lambda **kw: request(PRIMARY, **kw))
    monkeypatch.setattr(agent, "OpenAI", lambda **kw: SimpleNamespace(chat=SimpleNamespace(
        completions=SimpleNamespace(create=lambda **args: request(BACKUP, **args)))))

    def record(exc=None):
        manager = runs.RunManager()
        run = runs.Run("hash", "avax", PRIMARY, "server", "server")
        manager._write_meta(run)
        manager._handle_line(run, "Classifying addresses...")
        for line in capsys.readouterr().out.splitlines():
            manager._handle_line(run, line)
        if exc:
            manager._handle_line(run, runs.MARKER + " " + json.dumps(
                dict(event="error", type=type(exc).__name__, message=str(exc))))
            manager._decide(run, False)
        manager._persist(run)
        restored = runs.RunManager().get(run.id)
        assert restored.stage_attempts == run.stage_attempts
        return history.document(restored)

    state.record = record
    yield state
    state.release.set()


def test_silent_primary_completes_on_backup(setup):
    setup.primary = setup.silent
    with agent.deadline(900):
        result = setup.c.run("offline", "avax")
    assert result["inspected_address"][addr(1)]["role"] == ["lending"]
    rows = setup.record()["stage_attempts"]["classify"]
    assert [(r["model"], r["outcome"]) for r in rows] == [(PRIMARY, "timeout"), (BACKUP, "ok")]
    assert 150 <= rows[0]["latency_ms"] < 1500


def test_all_lanes_fail_fast(setup):
    setup.primary = setup.backup = setup.fail
    start = time.monotonic()
    with agent.deadline(900), pytest.raises(agent.ProviderFailure) as err:
        setup.c.run("offline", "avax")
    record = setup.record(err.value)
    assert record["error"]["code"] == "all_providers_degraded"
    assert [m for m, _ in setup.calls] == [PRIMARY, BACKUP]
    assert time.monotonic() - start < 2
    assert [r["outcome"] for r in record["stage_attempts"]["classify"]] == ["failed", "failed"]


def test_both_attempts_share_enclosing_deadline(setup, monkeypatch):
    monkeypatch.setenv("FAULTSEEKER_CLASSIFY_TIMEOUT_SECONDS", "750")
    setup.primary = setup.backup = setup.silent
    start = time.monotonic()
    with agent.deadline(.6), pytest.raises(agent.ProviderFailure):
        setup.c.run("offline", "avax")
    assert [m for m, _ in setup.calls] == [PRIMARY, BACKUP]
    assert 0 < setup.calls[0][1] <= .3 and 0 < setup.calls[1][1] <= .35
    assert .5 < time.monotonic() - start < .9


def test_victim_failure_switches_all_remaining_roles(setup, monkeypatch):
    from faultseeker.forensics import fund_flow_analyzer
    from tests.test_forensics_safe_parsing import txn_info

    monkeypatch.setattr(fund_flow_analyzer, "build_agent", lambda *_: setup.c.agent)
    setup.c.fundflow_analyzer = fund_flow_analyzer.FundFlowAnalyzer(PRIMARY)
    setup.c.txn_info_collector.run = lambda *_: txn_info()
    setup.primary = setup.fail
    replies = iter(["[]", '{"a1":["lending"]}'])
    setup.backup = lambda: answer(next(replies))
    result = setup.c.run("offline", "avax")
    assert result["inspected_address"][addr(1)]["role"] == ["lending"]
    assert [m for m, _ in setup.calls] == [PRIMARY, BACKUP, BACKUP]
    rows = setup.record()["stage_attempts"]["classify"]
    assert setup.limits == [4096, 4096, 4096]
    assert [row["operation"] for row in rows] == ["victims", "victims", "address_roles"]


def test_completed_batch_is_not_replayed(setup):
    setup.c.ROLE_BATCH_SIZE = 1
    setup.c.address_to_be_inspected[addr(2)] = {"function_calls": {"second()": 1}, "label": ""}
    replies = iter(['{"a1":["stablecoin"]}', '{"wrong":[]}'])
    setup.primary = lambda: answer(next(replies))
    result = setup.c.run("offline", "avax")
    assert result["inspected_address"][addr(1)]["role"] == ["stablecoin"]
    assert result["inspected_address"][addr(2)]["role"] == ["lending"]
    assert [m for m, _ in setup.calls] == [PRIMARY, PRIMARY, BACKUP]


def test_stage_one_respects_worker_segment_deadline(setup, monkeypatch):
    from faultseeker.forensics.orchestrator import ForensicsOrchestrator
    stage = object.__new__(ForensicsOrchestrator)
    stage._run = setup.c.run
    setup.primary = setup.backup = setup.silent
    monkeypatch.setenv("FAULTSEEKER_CLASSIFY_TIMEOUT_SECONDS", "300")
    monkeypatch.setenv("FAULTSEEKER_SEGMENT_DEADLINE", str(time.monotonic() + .5))
    with pytest.raises(agent.ProviderFailure):
        stage.run("offline", "avax")
    assert len(setup.calls) == 2 and sum(t for _, t in setup.calls) <= .5


def test_expired_deadline_sends_nothing(setup):
    with agent.deadline(0), pytest.raises(agent.ProviderFailure, match="deadline"):
        setup.c.run("offline", "avax")
    assert setup.calls == []


def test_stage_one_returns_forensics_result_after_timeout(setup, monkeypatch):
    from faultseeker.forensics import orchestrator, address_classifier
    stage = object.__new__(orchestrator.ForensicsOrchestrator)
    stage._preflight = lambda *_: True
    stage.model, stage.cache_dir = PRIMARY, None
    stage.address_classifier = setup.c
    stage.txn_sequencer = setup.c.txn_sequencer
    stage.txn_info_collector = setup.c.txn_info_collector
    trace = dict(trace={}, repeated_patterns={}, function_calls_to_expand_loc=dict(
        flashloan_callback=[], name_in_hash=[]), address_calls_with_created_contract_in_params=[])
    for module in (orchestrator, address_classifier):
        monkeypatch.setattr(module, "TraceAnalyzer", lambda *_: SimpleNamespace(run=lambda: trace))
    setup.primary = setup.silent
    result, _, _ = stage.run("offline", "avax")
    assert result.inspected_address[addr(1)]["role"] == ["lending"]
    assert [m for m, _ in setup.calls] == [PRIMARY, BACKUP]


def test_run_record_keeps_stage_attempts_separate(setup):
    with agent.stage_attempt("analyze", PRIMARY, "candidate(test)"):
        pass
    with agent.stage_attempt("rank", BACKUP, "ranking"):
        pass
    rows = setup.record()["stage_attempts"]
    assert rows["analyze"][0]["model"] == PRIMARY
    assert rows["rank"][0]["model"] == BACKUP
    assert rows["rank"][0]["latency_ms"] >= 0


def test_6000_completion_tokens_fail_over_even_with_valid_roles(setup):
    def runaway():
        result = answer('{"a1":["stablecoin"]}')
        result.usage = SimpleNamespace(prompt_tokens=790, completion_tokens=6000)
        return result

    setup.primary = runaway
    result = setup.c.run("offline", "avax")
    assert [m for m, _ in setup.calls] == [PRIMARY, BACKUP]
    assert result["inspected_address"][addr(1)]["role"] == ["lending"]
    rows = setup.record()["stage_attempts"]["classify"]
    assert setup.limits == [4096, 4096]
    assert (rows[0]["outcome"], rows[0]["reason"]) == ("output_limit", "cap_hit")
    assert rows[0]["prompt_tokens"] == 790 and rows[0]["completion_tokens"] == 6000
    assert rows[1]["outcome"] == "ok"


@pytest.mark.parametrize("reason,prompt,completion", [
    ("length", None, None),    # provider signalled truncation without usage
    ("stop", 790, 4096),        # exactly at the cap even though JSON parses
    ("stop", 80, 220),         # small completion despite a high ratio
])
def test_complete_role_object_survives_stop_or_cap(setup, reason, prompt, completion):
    reply = '{"a1":["lending"]}'

    def respond():
        result = answer(reply)
        result.choices[0].finish_reason = reason
        if prompt is not None:
            result.usage = SimpleNamespace(prompt_tokens=prompt, completion_tokens=completion)
        return result

    setup.primary = respond
    result = setup.c.run("offline", "avax")
    request, = setup.requests
    batch = json.loads(request["messages"][-1]["content"].split("The addresses are as follows:")[1])
    assert [item["id"] for item in batch] == list(json.loads(reply)) == ["a1"]
    assert result["inspected_address"][batch[0]["address"]]["role"] == ["lending"]
    rows = setup.record()["stage_attempts"]["classify"]
    assert setup.limits == [4096]
    assert [(r["model"], r["outcome"], r["reason"]) for r in rows] == [(PRIMARY, "ok", None)]
    assert rows[0]["output_cap"] == 4096
    assert rows[0]["completion_tokens"] == completion and rows[0]["prompt_tokens"] == prompt


@pytest.mark.parametrize("text,reasons", [
    ('{"a1":["stablecoin"]}', ["invalid_response"]),
    ('{"a1":["stablecoin"],"a2":[', ["verbosity", "verbosity"]),
])
def test_capped_noncovering_reply_fails_over(setup, text, reasons):
    four_roles(setup)
    bad = role_reply(4096)
    bad.choices[0].message.content = text
    bad.choices[0].finish_reason = "length"
    setup.primary = lambda: bad
    setup.backup = lambda: role_reply(58)
    result = setup.c.run("offline", "avax")
    rows = setup.record()["stage_attempts"]["classify"]
    assert [(r["model"], r["outcome"], r["reason"]) for r in rows] == [
        (PRIMARY, "failed", why) for why in reasons] + [(BACKUP, "ok", None)]
    assert setup.limits == [4096] * len(rows)
    assert all(r["completion_tokens"] == r["output_cap"] == 4096 for r in rows[:-1])
    assert all(result["inspected_address"][addr(i)]["role"] == ["lending"] for i in range(1, 5))


@pytest.mark.parametrize("used,cap,outcome,reason", [
    (31, 768, "failed", "truncated"),
    (1276, 1536, "failed", "truncated"),
    (768, 768, "output_limit", "cap_hit"),
    (None, 768, "failed", "unknown"),
])
def test_attempt_label_evidence_survives_reload(setup, used, cap, outcome, reason):
    print(runs.MARKER + " " + json.dumps(dict(
        event="stage_attempt", stage="classify", operation="address_roles", model=PRIMARY,
        latency_ms=40, outcome="output_limit", reason="cap_hit", completion_tokens=used, output_cap=cap)))
    row, = setup.record()["stage_attempts"]["classify"]
    assert (row["outcome"], row["reason"]) == (outcome, reason)
    assert (row["completion_tokens"], row["output_cap"]) == (used, cap)
    if outcome == "failed":
        assert (row["original_outcome"], row["original_reason"]) == ("output_limit", "cap_hit")


def test_four_roles_then_one_with_separate_caps_and_usage(setup):
    for i in range(2, 6):
        setup.c.address_to_be_inspected[addr(i)] = {"function_calls": {f"f{i}()": 1}, "label": ""}

    def normal():
        size = 4 if len(setup.calls) == 1 else 1
        result = answer(json.dumps({f"a{i}": ["lending"] for i in range(1, size + 1)}))
        result.usage = SimpleNamespace(prompt_tokens=916, completion_tokens=180)
        return result

    setup.primary = normal
    result = setup.c.run("offline", "avax")
    assert len(result["inspected_address"]) == 5
    assert setup.limits == [4096, 4096]
    rows = setup.record()["stage_attempts"]["classify"]
    assert [(r["operation"], r["output_cap"]) for r in rows] == [
        ("address_roles", 4096), ("address_roles", 4096)
    ]
    assert all(r["completion_tokens"] == 180 and r["outcome"] == "ok" for r in rows)
    assert "max_tokens" not in setup.c.agent._request_params(0)


def test_oversized_unmetered_text_fails_over(setup):
    setup.primary = lambda: answer(json.dumps({"a1": ["x" * 12000]}))
    setup.c.run("offline", "avax")
    assert [m for m, _ in setup.calls] == [PRIMARY, BACKUP]
    row = setup.record()["stage_attempts"]["classify"][0]
    assert (row["outcome"], row["reason"]) == ("failed", "oversized")


@pytest.fixture
def victims(setup, monkeypatch):
    from faultseeker.forensics import fund_flow_analyzer
    from tests.test_forensics_safe_parsing import txn_info

    monkeypatch.setattr(fund_flow_analyzer, "build_agent", lambda *_: setup.c.agent)
    setup.c.fundflow_analyzer = fund_flow_analyzer.FundFlowAnalyzer(PRIMARY)
    setup.c.txn_info_collector.run = lambda *_: txn_info()
    setup.c.address_to_be_inspected = {}
    setup.backup = lambda: answer("[]")
    return setup


def capped_victims(limit, text="["):
    result = answer(text)
    result.usage = SimpleNamespace(prompt_tokens=2153, completion_tokens=limit)
    return result


def test_timely_victim_limit_retries_same_lane_and_keeps_it_for_roles(victims):
    victims.c.address_to_be_inspected[addr(1)] = {"function_calls": {"foo()": 1}, "label": ""}

    def respond():
        if len(victims.calls) == 1:
            return capped_victims(victims.limits[-1])
        if len(victims.calls) == 2:
            return answer("[]")
        return answer()

    victims.primary = victims.backup = respond
    victims.c.run("offline", "avax")
    assert [m for m, _ in victims.calls] == [PRIMARY, PRIMARY, PRIMARY]
    rows = victims.record()["stage_attempts"]["classify"]
    assert [row["outcome"] for row in rows] == ["output_limit", "ok", "ok"]
    assert [row["output_cap"] for row in rows] == victims.limits == [4096, 4096, 4096]
    assert rows[0]["completion_tokens"] == rows[0]["output_cap"]
    assert rows[0]["prompt_chars"] > rows[1]["prompt_chars"]


@pytest.mark.parametrize("count,cap", [(1, 4096), (32, 4096), (500, 25024)])
def test_victim_cap_counts_addresses(victims, count, cap):
    flow = victims.c.fundflow_analyzer
    flow.balance_change = {addr(i): {} for i in range(count)}
    flow.address_memo = {}
    flow._get_balance_change = lambda: None
    victims.primary = lambda: answer("[]")
    victims.c.run("offline", "avax")
    assert victims.limits == [cap]
    assert victims.record()["stage_attempts"]["classify"][0]["output_cap"] == cap


def test_second_victim_limit_fails_over_and_resets_cap(victims):
    victims.primary = lambda: capped_victims(victims.limits[-1])
    victims.c.run("offline", "avax")
    assert [m for m, _ in victims.calls] == [PRIMARY, PRIMARY, BACKUP]
    assert victims.limits == [4096, 4096, 4096]


@pytest.mark.parametrize("both_silent", [False, True])
def test_victim_timeout_skips_cap_retry(victims, both_silent):
    victims.primary = victims.silent
    if both_silent:
        victims.backup = victims.silent
        with pytest.raises(agent.ProviderFailure) as err:
            victims.c.run("offline", "avax")
        record = victims.record(err.value)
        assert record["error"]["code"] == "all_providers_degraded"
        assert record["error"]["stage"] == "classify"
    else:
        victims.c.run("offline", "avax")
        record = victims.record()
    assert [m for m, _ in victims.calls] == [PRIMARY, BACKUP]
    rows = record["stage_attempts"]["classify"]
    assert [r["outcome"] for r in rows] == ["timeout", "timeout" if both_silent else "ok"]


def test_victim_retry_timeout_respects_remaining_deadline(victims, monkeypatch):
    from tests.test_provider_resilience import Clock
    clock = Clock()
    monkeypatch.setattr(agent, "monotonic", clock.monotonic)
    monkeypatch.delenv("FAULTSEEKER_CLASSIFY_TIMEOUT_SECONDS")

    def respond():
        clock.now += 55.83591
        return capped_victims(victims.limits[-1]) if len(victims.calls) == 1 else answer("[]")

    victims.primary = respond
    with agent.deadline(650):
        victims.c.run("offline", "avax")
    assert [m for m, _ in victims.calls] == [PRIMARY, PRIMARY]
    assert victims.calls[0][1] == 300
    assert victims.calls[1][1] == pytest.approx((650 - 55.83591) / 2)
    assert victims.record()["stage_attempts"]["classify"][0]["latency_ms"] == 55835.91


def test_late_cap_hit_is_a_timeout_not_a_retry(victims, monkeypatch):
    from tests.test_provider_resilience import Clock
    clock = Clock()
    monkeypatch.setattr(agent, "monotonic", clock.monotonic)

    def late():
        clock.now += 1
        reply = capped_victims(victims.limits[-1])
        reply.choices[0].finish_reason = "length"
        return reply

    victims.primary = late
    victims.c.run("offline", "avax")
    assert [m for m, _ in victims.calls] == [PRIMARY, BACKUP]
    assert victims.record()["stage_attempts"]["classify"][0]["outcome"] == "timeout"


@pytest.mark.parametrize("ceiling,expected", [(5000, [4096, 4096, 4096]), (4096, [4096])])
def test_victim_retry_respects_provider_ceiling(victims, ceiling, expected):
    from dataclasses import replace
    model = victims.c.agent
    model.resolved = replace(model.resolved, extra_params={"max_tokens": ceiling})
    victims.primary = lambda: capped_victims(victims.limits[-1], "[]" if ceiling == 4096 else "[")
    victims.c.run("offline", "avax")
    rows = victims.record()["stage_attempts"]["classify"]
    assert [row["output_cap"] for row in rows if row["model"] == PRIMARY] == expected[:2]
    assert victims.limits == expected
    assert rows[-1]["outcome"] == "ok"
    assert [row["model"] for row in rows] == ([PRIMARY] if ceiling == 4096 else [PRIMARY, PRIMARY, BACKUP])


def four_roles(setup):
    for i in range(2, 5):
        setup.c.address_to_be_inspected[addr(i)] = {"function_calls": {f"f{i}()": 1}, "label": ""}


def role_reply(tokens, prompt=489, size=4):
    result = answer(json.dumps({f"a{i}": ["lending"] for i in range(1, size + 1)}))
    result.usage = SimpleNamespace(prompt_tokens=prompt, completion_tokens=tokens)
    return result


def unfinished(tokens, prompt=489):
    result = role_reply(tokens, prompt)
    result.choices[0].message.content = 'Explanation... {"a1":'
    return result


def test_legacy_four_role_cap_retries_same_lane(setup, monkeypatch):
    # Replay the recorded 1,409-char request shape independently of the new initial cap.
    from faultseeker.forensics import address_classifier
    from tests.test_provider_resilience import Clock
    clock = Clock()
    monkeypatch.setattr(agent, "monotonic", clock.monotonic)
    monkeypatch.delenv("FAULTSEEKER_CLASSIFY_TIMEOUT_SECONDS")
    four_roles(setup)
    original = address_classifier.classify_call

    monkeypatch.setattr("faultseeker.forensics.classify_lanes.STRUCTURED_FLOOR", 512)

    def legacy(client, operation, prompt, cap, invoke, **kwargs):
        assert operation == "address_roles"
        return original(client, operation, prompt, 512, invoke, **kwargs)

    monkeypatch.setattr(address_classifier, "classify_call", legacy)
    padding = 1409 - len(setup.c.prompts.identify_role_of_address_batch + "\nThe addresses are as follows:" +
                         json.dumps([dict(setup.c._role_summary(addr(i)), id=f"a{i}") for i in range(1, 5)]))
    setup.c.prompts.identify_role_of_address_batch += " " * padding

    def respond():
        clock.now += 34.33515
        return unfinished(512) if len(setup.calls) == 1 else role_reply(504)

    setup.primary = setup.backup = respond
    result = setup.c.run("offline", "avax")
    assert [m for m, _ in setup.calls] == [PRIMARY, PRIMARY]
    assert setup.limits == [512, 512]
    assert len(result["inspected_address"]) == 4
    rows = setup.record()["stage_attempts"]["classify"]
    assert [r["outcome"] for r in rows] == ["failed", "ok"]
    assert [r["reason"] for r in rows] == ["verbosity", None]
    assert [r["output_cap"] for r in rows] == [512, 512]
    assert rows[0]["prompt_chars"] == 1409 and rows[0]["latency_ms"] == 34335.15
    assert rows[0]["prompt_tokens"] == 489 and rows[0]["completion_tokens"] == 512


def test_runaway_6132_on_790_skips_growth(setup, monkeypatch):
    four_roles(setup)
    # Observe the real guard's reason before it reaches the lane selector.
    check_output = agent._check_classify_output
    rejected = []

    def observe_guard(content, finish_reason):
        try:
            return check_output(content, finish_reason)
        except agent.ProviderFailure as exc:
            rejected.append(exc.kind)
            raise

    monkeypatch.setattr(agent, "_check_classify_output", observe_guard)
    setup.primary = lambda: role_reply(6132, prompt=790)
    setup.backup = lambda: role_reply(288, prompt=916)
    setup.c.run("offline", "avax")
    assert rejected == ["runaway_output"]
    assert [m for m, _ in setup.calls] == [PRIMARY, BACKUP]
    assert setup.limits == [4096, 4096]
    rows = setup.record()["stage_attempts"]["classify"]
    assert rows[0]["prompt_tokens"] == 790
    assert [r["output_cap"] for r in rows] == [4096, 4096]
    assert [(r["outcome"], r["completion_tokens"]) for r in rows] == [("output_limit", 6132), ("ok", 288)]
    assert rows[0]["reason"] == "cap_hit"


def test_all_silent_roles_have_no_growth_retry(setup):
    four_roles(setup)
    setup.primary = setup.backup = setup.silent
    with agent.deadline(900), pytest.raises(agent.ProviderFailure) as err:
        setup.c.run("offline", "avax")
    record = setup.record(err.value)
    assert record["error"]["code"] == "all_providers_degraded"
    assert [m for m, _ in setup.calls] == [PRIMARY, BACKUP]
    assert [r["outcome"] for r in record["stage_attempts"]["classify"]] == ["timeout", "timeout"]


@pytest.mark.parametrize("size,limit", [(1, 4096), (2, 4096), (3, 4096), (4, 4096)])
def test_role_cap_transmitted_and_recorded_for_each_batch_size(setup, size, limit):
    four_roles(setup)
    for i in range(size + 1, 5):
        del setup.c.address_to_be_inspected[addr(i)]
    setup.primary = setup.backup = lambda: role_reply(176 * size, size=size)
    setup.c.run("offline", "avax")
    assert setup.limits == [limit]
    rows = setup.record()["stage_attempts"]["classify"]
    assert [(row["operation"], row["output_cap"], row["outcome"]) for row in rows] == [
        ("address_roles", limit, "ok")
    ]


def test_each_lane_gets_one_terse_retry_at_batch_cap(setup):
    four_roles(setup)
    setup.primary = setup.backup = lambda: unfinished(setup.limits[-1], prompt=916)
    with pytest.raises(agent.ProviderFailure) as err:
        setup.c.run("offline", "avax")
    record = setup.record(err.value)
    assert record["error"]["code"] == "all_providers_degraded"
    assert [m for m, _ in setup.calls] == [PRIMARY, PRIMARY, BACKUP, BACKUP] * 3
    assert setup.limits == [4096] * 12
    assert [r["reason"] for r in record["stage_attempts"]["classify"]] == ["verbosity"] * 12
    for start in (0, 4, 8):
        first, retry, other, other_retry = [r["messages"] for r in setup.requests[start:start + 4]]
        assert first == other and retry == other_retry and first != retry
    assert [r["output_cap"] for r in record["stage_attempts"]["classify"]] == setup.limits


def test_new_capped_operation_needs_no_name_specific_rule(setup):
    from faultseeker.forensics.classify_lanes import classification_lanes, classify_call
    replies = iter([role_reply(4096, prompt=900), role_reply(4097, prompt=900)])
    setup.primary = lambda: next(replies)
    with agent.provider_stage("classify"), classification_lanes(PRIMARY):
        result = classify_call(setup.c.agent, "test_operation", "prompt", 320,
                               lambda client: client.query_json("prompt", expect=dict))
    assert result["a1"] == ["lending"]
    assert [m for m, _ in setup.calls] == [PRIMARY, PRIMARY, BACKUP]
    assert setup.limits == [4096, 4096, 4096]
    assert [r["outcome"] for r in setup.record()["stage_attempts"]["classify"]] == ["output_limit", "output_limit", "ok"]


@pytest.fixture
def historical_cap(monkeypatch):
    """Replay archived 1536-token guard inputs independently of current request sizing."""
    from faultseeker.forensics import address_classifier
    original = address_classifier.classify_call

    monkeypatch.setattr("faultseeker.forensics.classify_lanes.STRUCTURED_FLOOR", 1536)

    def replay(client, operation, prompt, cap, invoke, **kwargs):
        assert operation == "address_roles" and cap == 4096
        return original(client, operation, prompt, 1536, invoke, **kwargs)

    monkeypatch.setattr(address_classifier, "classify_call", replay)


def test_real_four_role_retry_under_cap_is_accepted(setup, historical_cap):
    four_roles(setup)
    setup.primary = lambda: unfinished(1536) if len(setup.calls) == 1 else role_reply(1276, prompt=489)
    setup.backup = lambda: role_reply(31)
    setup.c.run("offline", "avax")
    rows = setup.record()["stage_attempts"]["classify"]
    assert [m for m, _ in setup.calls] == [PRIMARY, PRIMARY]
    assert setup.limits == [1536, 1536]
    assert [r["completion_tokens"] for r in rows] == [1536, 1276]
    assert [(r["outcome"], r["reason"]) for r in rows] == [
        ("failed", "verbosity"), ("ok", None)]


@pytest.mark.parametrize("case,reason,outcome", [
    ("cap", "verbosity", "failed"),
    ("length", "truncated", "failed"),
    ("malformed", "malformed_json", "failed"),
    ("bad_shape", "invalid_response", "failed"),
    ("over_cap_runaway", "cap_hit", "output_limit"),
    ("provider", "http_504", "failed"),
    ("timeout", "timeout", "timeout"),
])
def test_specific_classify_rejection_in_history(setup, case, reason, outcome):
    four_roles(setup)

    def first():
        if case == "provider":
            return setup.fail()
        if case == "timeout":
            return setup.silent()
        reply = role_reply({"cap": 4096, "over_cap_runaway": 6132}.get(case, 31),
                           prompt=790 if case == "over_cap_runaway" else 489)
        if case in ("length", "cap"):
            reply.choices[0].message.content = '{"a1":'
        if case == "length":
            reply.choices[0].finish_reason = "length"
        elif case == "malformed":
            reply.choices[0].message.content = '{"a1":'
        elif case == "bad_shape":
            reply.choices[0].message.content = "[]"
        return reply

    setup.primary = lambda: first() if len(setup.calls) == 1 else role_reply(120)
    setup.backup = lambda: role_reply(120)
    setup.c.run("offline", "avax")
    rows = setup.record()["stage_attempts"]["classify"]
    assert (rows[0]["outcome"], rows[0]["reason"]) == (outcome, reason)
    assert rows[1]["reason"] is None and rows[1]["outcome"] == "ok"
    assert rows[1]["model"] == (PRIMARY if case in ("length", "cap") else BACKUP)
    for row in rows:
        if row["outcome"] == "output_limit" or row["reason"] == "cap_hit":
            assert row["completion_tokens"] >= row["output_cap"]


@pytest.mark.parametrize("tokens,reason", [(1080, None), (1081, "disproportionate")])
def test_four_address_ratio_boundary_below_cap(setup, tokens, reason, historical_cap):
    four_roles(setup)
    setup.primary = lambda: unfinished(1536) if len(setup.calls) == 1 else role_reply(tokens, prompt=180)
    setup.backup = lambda: role_reply(100)
    setup.c.run("offline", "avax")
    row = setup.record()["stage_attempts"]["classify"][1]
    assert row["output_cap"] == 1536
    assert row["reason"] == reason
    assert row["outcome"] == ("failed" if reason else "ok")
    assert [m for m, _ in setup.calls] == ([PRIMARY, PRIMARY, BACKUP] if reason else [PRIMARY, PRIMARY])


@pytest.mark.parametrize("size,prompt,completion,cap", [
    (1, 120, 241, 4096),
    (2, 180, 361, 4096),
])
def test_small_role_batches_finish_on_primary(setup, size, prompt, completion, cap):
    if size == 2:
        setup.c.address_to_be_inspected[addr(2)] = {"function_calls": {"bar()": 1}, "label": ""}

    def valid():
        result = answer(json.dumps({f"a{i}": ["lending"] for i in range(1, size + 1)}))
        result.usage = SimpleNamespace(prompt_tokens=prompt, completion_tokens=completion)
        return result

    setup.primary = valid
    result = setup.c.run("offline", "avax")
    assert len(result["inspected_address"]) == size
    assert [lane for lane, _ in setup.calls] == [PRIMARY]
    assert setup.limits == [cap]
    row, = setup.record()["stage_attempts"]["classify"]
    assert (row["outcome"], row["reason"]) == ("ok", None)
    assert (row["prompt_tokens"], row["completion_tokens"], row["output_cap"]) == (prompt, completion, cap)


@pytest.mark.parametrize("prompt,completion,cap,reason", [
    (489, 1276, 1536, None),
    (790, 6132, 8192, "disproportionate"),
    (120, 1024, 1536, None),
    (120, 1025, 1536, "disproportionate"),
    (200, 1200, 1536, None),
    (200, 1201, 1536, "disproportionate"),
    (120, 257, 256, "cap_hit"),
    (120, 1537, 1536, "cap_hit"),
])
def test_guard_floor_multiple_and_cap_precedence(setup, prompt, completion, cap, reason):
    # Supply a cap to the guard without altering the caps sent by the classifier.
    from contextlib import nullcontext
    expectation = pytest.raises(agent.ProviderFailure) if reason else nullcontext()
    with expectation, agent.stage_attempt("classify", PRIMARY, "address_roles", batch_size=4,
                                          prompt_chars=1409, output_cap=cap) as metrics:
        metrics.update(prompt_tokens=prompt, completion_tokens=completion)
        agent._check_classify_output('{"a1":["lending"]}', "stop")
    row, = setup.record()["stage_attempts"]["classify"]
    assert row["reason"] == reason
    assert row["outcome"] == {None: "ok", "cap_hit": "output_limit", "disproportionate": "failed"}[reason]


def test_attempt_limit_spans_terse_retry_and_fallback(setup, monkeypatch):
    monkeypatch.setenv("FAULTSEEKER_CALL_MAX_ATTEMPTS", "2")
    setup.primary = lambda: unfinished(setup.limits[-1])
    with pytest.raises(agent.ProviderFailure) as exc:
        setup.c.run("offline", "avax")
    assert exc.value.kind == "call_budget"
    assert [m for m, _ in setup.calls] == [PRIMARY, PRIMARY]


def test_truncated_at_model_ceiling_reasks_whole_batch(setup):
    from dataclasses import replace
    four_roles(setup)
    model = setup.c.agent
    model.resolved = replace(model.resolved, extra_params={"max_tokens": 4096})

    def respond():
        if len(setup.calls) == 1:
            reply = role_reply(4096)
            reply.choices[0].message.content = '{"a1":'
            reply.choices[0].finish_reason = "length"
            return reply
        return role_reply(58)

    setup.primary = respond
    result = setup.c.run("offline", "avax")
    assert len(result["inspected_address"]) == 4
    assert setup.limits == [4096, 4096]
    assert [m for m, _ in setup.calls] == [PRIMARY] * 2
    assert all('"a4"' in req["messages"][-1]["content"] for req in setup.requests)


def test_pacing_precedes_classify_attempt(setup, monkeypatch):
    from tests.test_provider_resilience import Clock
    clock = Clock()
    monkeypatch.setattr(agent, "monotonic", clock.monotonic)
    monkeypatch.setattr(agent, "_wait_for_slot", lambda *_: clock.sleep(20))
    monkeypatch.setenv("FAULTSEEKER_CLASSIFY_TIMEOUT_SECONDS", "5")
    with agent.deadline(30):
        setup.c.run("offline", "avax")
    assert setup.calls == [(PRIMARY, 5)]
    assert clock.sleeps == [20]
    row, = setup.record()["stage_attempts"]["classify"]
    assert row["latency_ms"] == 0 and row["outcome"] == "ok"


@pytest.mark.parametrize("status", [429, 401, 500, 404])
def test_specific_http_failure_survives_reload(setup, status):
    def reject():
        raise status_error(status)
    setup.primary = reject
    setup.c.run("offline", "avax")
    doc = setup.record()
    assert doc["stage_attempts"]["classify"][0]["reason"] == f"http_{status}"
    assert doc["call_spend"][0]["http_statuses"] == [status]


def test_bsc_victims_prose_reasks_same_cap(victims):
    flow = victims.c.fundflow_analyzer
    flow.balance_change = {addr(i): {} for i in range(26)}
    flow.address_memo = {}
    flow._get_balance_change = lambda: None
    prose = answer("Explanation " * 4096)
    prose.usage = SimpleNamespace(prompt_tokens=4533, completion_tokens=4096)
    replies = iter([prose, answer("Result " + json.dumps([addr(2)]) + " done")])
    victims.primary = lambda: next(replies)
    victims.c.run("offline", "bsc")
    assert flow.potential_victim == [addr(2)]
    assert victims.limits == [4096, 4096]
    assert [m for m, _ in victims.calls] == [PRIMARY, PRIMARY]
    rows = victims.record()["stage_attempts"]["classify"]
    assert [r["output_cap"] for r in rows] == [4096, 4096]
    assert [r["outcome"] for r in rows] == ["output_limit", "ok"]
    assert rows[1]["prompt_chars"] < rows[0]["prompt_chars"]


@pytest.mark.parametrize("invalid", ['["not-a-key"]', '[4]', '{"victims":["not-a-key"]}', 'missing', "['bad']"])
def test_invalid_victims_rejected_before_explicit_empty_fallback(victims, invalid):
    victims.primary = lambda: answer(invalid)
    victims.c.run("offline", "bsc")
    rows = victims.record()["stage_attempts"]["classify"]
    assert [(r["model"], r["outcome"]) for r in rows] == [
        (PRIMARY, "failed"), (PRIMARY, "failed"), (BACKUP, "ok")]
    assert victims.c.fundflow_analyzer.potential_victim == []
