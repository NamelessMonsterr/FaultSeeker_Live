"""Offline checks through the real provider adapter, analyzer and worker metadata."""
import json
from types import SimpleNamespace

import pytest

from faultseeker.function_analysis.function_analyzer import FunctionAnalyzer
from faultseeker.server import runs
from faultseeker.utils import agent
from tests.test_classify_failover import PRIMARY, BACKUP, four_roles, role_reply, setup
from tests.test_euler_roles import run_stage, verbose
from tests.test_model_response_validation import ScriptAgent, make_analyzer
from tests.test_provider_null_content import gpt


@pytest.mark.parametrize("method", ["query_json", "query_json_once"])
@pytest.mark.parametrize("data", [{"name": "brace } and [ and \""}, ["x", {"y": [1]}]])
@pytest.mark.parametrize("fence", ["", "```json"])
def test_first_complete_document(method, data, fence):
    client = ScriptAgent("Here {bad} is the result:\n" + fence + "\n" + json.dumps(data) + "\n" + fence[:3] + "\nDone. {}")
    assert getattr(client, method)("request", expect=type(data)) == data
    assert client.requests == 1


@pytest.mark.parametrize("word", ["lending protocol", "bogus", "unknown because no code"])
def test_reject_roles_outside_vocabulary(setup, monkeypatch, word):
    four_roles(setup)
    bad = role_reply(58)
    bad.choices[0].message.content = bad.choices[0].message.content.replace("lending", word)
    setup.primary = lambda: bad
    setup.backup = lambda: role_reply(58)
    assert len(run_stage(setup, monkeypatch).inspected_address) == 4
    rows = setup.record()["stage_attempts"]["classify"]
    assert [(r["model"], r["reason"]) for r in rows] == [(PRIMARY, "invalid_response"), (BACKUP, None)]


def test_split_only_after_same_cap_reasks_and_failover(setup, monkeypatch):
    four_roles(setup)
    setup.primary = setup.backup = lambda: verbose() if len(setup.calls) <= 4 else role_reply(44, size=2)
    assert len(run_stage(setup, monkeypatch).inspected_address) == 4
    assert setup.limits == [4096] * 6
    batches = [json.loads(r["messages"][-1]["content"].split("The addresses are as follows:")[1])
               for r in setup.requests]
    assert [len(batch) for batch in batches] == [4, 4, 4, 4, 2, 2]
    rows = setup.record()["stage_attempts"]["classify"]
    assert [r["reason"] for r in rows] == ["verbosity"] * 4 + [None, None]


@pytest.mark.parametrize("text,expected", [
    ("Yes, the analysis is adequate.", True), ("YES. It is complete!", True),
    ("No, the analysis is incomplete.", False), ("Yes, no.", False), ("Yes, but incomplete.", False),
    ("Yes, the analysis is not adequate.", False), ("Yes, " + "adequate " * 50, False),
])
def test_short_adequacy_answer(text, expected):
    assert FunctionAnalyzer._adequacy_verdict(text) is expected


def completion(text, finish="stop", count=32, prompt=200):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text), finish_reason=finish)],
                           usage=SimpleNamespace(prompt_tokens=prompt, completion_tokens=count))


def transport(monkeypatch, *answers):
    client = gpt(monkeypatch, "unused")
    client.resolved.extra_params["max_tokens"] = 256
    sent = []
    def request(**kwargs):
        sent.append(kwargs)
        return answers[min(len(answers), len(sent)) - 1]
    client._client.chat.completions.create = request
    return client, sent


@pytest.mark.parametrize("method", ["query_text", "query_json", "query_json_once"])
def test_truncated_complete_prefix_never_accepted_outside_classify(monkeypatch, method):
    client, sent = transport(monkeypatch, completion('{"a":1}', "length"))
    with pytest.raises(agent.ProviderFailure) as err:
        getattr(client, method)("request")
    assert err.value.kind == "truncated"
    assert len(sent) == 1


def test_runaway_outside_classify(monkeypatch):
    client, _ = transport(monkeypatch, completion('{"a":1}', count=6132, prompt=790))
    client.resolved.extra_params["max_tokens"] = 8192
    with pytest.raises(agent.ProviderFailure) as err:
        client.query_json("request")
    assert err.value.kind == "runaway_output"


@pytest.mark.parametrize("finish", ["stop", "length"])
def test_task_cap_reasks_once(monkeypatch, finish):
    a = make_analyzer(monkeypatch, "")
    a.generation_agent, sent = transport(monkeypatch, completion('{"task_description":"cut', finish, 4096),
                                          completion('Result: {"task_description":"review"} Done.'))
    a._select_task()
    assert a.current_task["task_description"] == "review"
    assert [r["max_tokens"] for r in sent] == [4096, 4096]
    assert "only" in sent[1]["messages"][-1]["content"].lower()


def test_repeated_task_truncation_is_bounded(monkeypatch):
    a = make_analyzer(monkeypatch, "")
    a.generation_agent, sent = transport(monkeypatch, completion('{"task_description":', "length", 4096))
    with pytest.raises(agent.ProviderFailure):
        a._select_task()
    assert len(sent) == 2


def ranking(monkeypatch, recover):
    a = make_analyzer(monkeypatch, "")
    keys = [f"f{i}_0x{i:040x}" for i in range(40)]
    a.potentially_vulnerable_functions = dict.fromkeys(keys, ["evidence"])
    a.vulnerability_prompts = SimpleNamespace(rank_potentially_vulnerable_functions="{potentially_vulnerable_functions}")
    partial = json.dumps([keys[0]] * 40)
    a.agent = ScriptAgent(partial, json.dumps(keys) if recover else partial)
    return a


@pytest.mark.parametrize("recover", [False, True])
def test_rank_counts_distinct_candidates_before_success(monkeypatch, tmp_path, capsys, recover):
    monkeypatch.setenv("FAULTSEEKER_ISOLATED_RUN", "1")
    monkeypatch.setattr(runs.settings, "RUNS_DIR", tmp_path)
    a = ranking(monkeypatch, recover)
    run = runs.Run("hash", "eth", PRIMARY, "server", "server")
    manager = runs.RunManager()
    if recover:
        a._rank_potentially_vulnerable_functions()
        assert len(a.ranked_result) == 40
    else:
        with pytest.raises(RuntimeError, match="partial_ranking") as exc:
            a._rank_potentially_vulnerable_functions()
        run.worker_error = {"type": type(exc.value).__name__, "message": str(exc.value)}
        assert manager._classify_failure(run, 1)["code"] == "partial_ranking"
        assert not a.ranked_result
    assert a.agent.requests == 2
    for line in capsys.readouterr().out.splitlines():
        manager._handle_line(run, line)
    manager._persist(run)
    rows = runs.RunManager().get(run.id).stage_attempts["rank"]
    assert [(r["entries"], r["candidates"], r["outcome"]) for r in rows] == [
        (1, 40, "failed"), (40, 40, "ok") if recover else (1, 40, "failed")]
    assert rows[0]["reason"] == "partial_ranking"


@pytest.mark.parametrize("count,cap", [(1276, 1536), (31, 768)])
def test_worker_cannot_record_under_cap_as_output_limit(tmp_path, monkeypatch, count, cap):
    monkeypatch.setattr(runs.settings, "RUNS_DIR", tmp_path)
    run = runs.Run("hash", "eth", PRIMARY, "server", "server")
    manager = runs.RunManager()
    manager._handle_line(run, runs.MARKER + " " + json.dumps(dict(
        event="stage_attempt", stage="classify", operation="address_roles", model=PRIMARY,
        latency_ms=40, outcome="output_limit", reason="cap_hit", completion_tokens=count, output_cap=cap)))
    manager._persist(run)
    row, = runs.RunManager().get(run.id).stage_attempts["classify"]
    assert row["outcome"] == "failed"
    assert row["reason"] != "cap_hit"


def test_one_entry_out_of_forty_is_partial(monkeypatch):
    a = ranking(monkeypatch, False)
    a.agent = ScriptAgent(json.dumps([next(iter(a.potentially_vulnerable_functions))]))
    with pytest.raises(RuntimeError, match="partial_ranking: 1/40"):
        a._rank_potentially_vulnerable_functions()
    assert a.agent.requests == 2
    assert a.ranking_coverage == {"entries": 1, "candidates": 40}
