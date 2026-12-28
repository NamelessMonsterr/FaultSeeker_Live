"""Offline checks of the public report and terminal run-state contract."""
import json
import unittest
from types import SimpleNamespace

from faultseeker.server import results, runs
from faultseeker.utils.report_state import describe_failure, public_issue

KEY = 'example_0x' + '1' * 40


def paused():
    return dict(coverage=dict(candidates=3, selected=3, analyzed=1, failed=[], pending=['a', 'b'],
                              status="limited", limited=True, resume_at='a', remaining_candidates=1,
                              stop_reason="provider_outage", stopped_at="prior"),
                ranking_problem="Provider outage. Resume this run to finish analysis and ranking.",
                potentially_vulnerable_functions={KEY: ["example"]},
                provider_issue=dict(status=429, kind="usage_limit_reached", resets_at=1798489237))


def decide(data, timeout=False, **attrs):
    manager = object.__new__(runs.RunManager)
    manager.result = lambda *a, **kw: data
    manager._write_result = lambda *a: None
    run = runs.Run("0x" + "0" * 64, "eth", "mock", "offline", "mock")
    run.proc = SimpleNamespace(returncode=0)
    run.result_ready = True
    for key, value in attrs.items():
        setattr(run, key, value)
    manager._decide(run, timeout)
    return run


class ReportStates(unittest.TestCase):
    def test_nested_quota(self):
        err = SimpleNamespace(body={"error": {"type": "usage_limit_reached", "resets_at": 1798489237,
                                             "message": "private", "plan_type": "private"}})
        issue = describe_failure(err, 429)
        self.assertEqual(issue["reset_utc"], "2026-12-28T20:20:37+00:00")
        self.assertNotIn("private", json.dumps(issue))

    def test_response_fallback(self):
        response = SimpleNamespace(text='{"error":{"code":"usage_limit_reached","resets_at":1798489237}}')
        self.assertEqual(describe_failure(SimpleNamespace(response=response), 429), paused()["provider_issue"] |
                         {"reset_utc": "2026-12-28T20:20:37+00:00"})

    def test_generic_or_unknown(self):
        for body in ("invalid", {}, {"code": "turn_rate_limit_exceeded"}, None):
            self.assertEqual(describe_failure(SimpleNamespace(body=body), 429)["kind"], "rate_limited")
        self.assertIsNone(describe_failure(SimpleNamespace(), 503))
        for reset in (False, -1, 10**20, "tomorrow"):
            self.assertNotIn("resets_at", public_issue(dict(status=429, kind="usage_limit_reached", resets_at=reset)))

    def test_pause(self):
        doc = results.normalize(paused())
        self.assertEqual(doc["ranking_status"], "skipped")
        self.assertEqual(doc["coverage"]["remaining_candidates"], 2)
        self.assertEqual(doc["coverage"]["reported_remaining_legacy"], 1)
        self.assertIsNone(doc["ranking"][0]["rank"])
        self.assertTrue(doc["ranking"][0]["unranked"])
        self.assertNotIn("Provider outage", str(doc["warnings"]))
        self.assertNotIn("..", str(doc["warnings"]))

    def test_no_false_quota(self):
        raw = paused()
        del raw["provider_issue"]
        self.assertEqual(results.normalize(raw)["pause_reason"], "Repeated provider failures")

    def test_stale_error_after_success(self):
        raw = paused()
        raw["coverage"] = dict(candidates=1, selected=1, analyzed=1, status="complete")
        raw.update(ranking_problem="", ranked_suspicious_functions=[KEY])
        doc = results.normalize(raw)
        self.assertEqual(doc["report_status"], "complete")
        self.assertNotIn("provider_issue", doc)
        self.assertEqual(doc["ranking_status"], "ranked")
        self.assertEqual(doc["ranking"][0]["rank"], 1)

    def test_pause_metadata(self):
        run = decide(paused())
        self.assertEqual(run.state, "completed")
        self.assertEqual(run.summary["report_status"], "paused")
        self.assertEqual(run.summary["ranked_count"], 0)
        self.assertEqual(run.summary["unranked_count"], 1)
        self.assertIsNone(run.summary["top_function"])
        self.assertEqual(run.stages[-2]["status"], "paused")
        self.assertEqual(run.stages[-1]["status"], "done")
        self.assertEqual(run.summary["pending_count"], 2)

    def test_stopped_ranking(self):
        run = decide(dict(run_stop_reason="run_token_budget", potentially_vulnerable_functions={KEY:["text"]}))
        self.assertEqual(run.summary["ranking_status"], "stopped")
        self.assertEqual(run.summary["report_status"], "stopped")

    def test_empty(self):
        run = decide(dict(coverage=dict(status="no_candidates", candidates=0)))
        self.assertEqual(run.summary["report_status"], "no_candidates")
        self.assertEqual(run.stages[-2]["status"], "skipped")

    def test_bad_ranking(self):
        raw = dict(potentially_vulnerable_functions={KEY: ["observation"]}, ranking_problem="Malformed response.")
        doc = results.normalize(raw)
        self.assertEqual(doc["ranking_status"], "unavailable")
        self.assertEqual(doc["report_status"], "limited")
        self.assertNotIn("..", str(doc["warnings"]))

    def test_terminal_events_override_late_data(self):
        for args, expected in (({"cancel_requested":True},"cancelled"), ({"shutting_down":True},"interrupted"),
                               ({"timeout":True},"failed"), ({"fatal":{"code":"test","message":"error"}},"failed")):
            run = decide(paused(), **args)
            self.assertEqual(run.state, expected)
            self.assertNotIn("active", [s["status"] for s in run.stages])

    def test_raw_export_and_saved_report(self):
        from contextlib import nullcontext
        from unittest.mock import patch
        import sys
        from faultseeker.core.pipeline import FaultSeekerPipeline
        from faultseeker.utils.usage_report import UsageReport

        raw = paused()
        raw["function_results"] = [dict(execution="pending", reason="provider outage, awaiting resume")]
        ledger = SimpleNamespace(last_provider_issue=raw.pop("provider_issue"), usage_report=UsageReport(),
                                 blocked=False, start=0, limit=500000, reserved=0)
        fake = SimpleNamespace(token_budget=lambda: nullcontext(ledger), tokens_spent=lambda: 0,
                               run_budget_reserve=lambda: 50000)
        pipeline = object.__new__(FaultSeekerPipeline)
        pipeline._analyze_transaction = lambda *args: raw
        with patch.dict(sys.modules, {"faultseeker.utils.agent": fake}):
            export = json.loads(json.dumps(pipeline.analyze_transaction()))
        self.assertEqual(export["ranking_status"], "skipped")
        self.assertEqual(export["provider_issue"]["resets_at"], 1798489237)
        self.assertIn("usage limit", export["function_results"][0]["reason"])
        self.assertEqual(decide(export).summary["ranking_status"], "skipped")
