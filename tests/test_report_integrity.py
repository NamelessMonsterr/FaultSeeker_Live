"""Offline reporting checks. No RPC calls, models, server or pytest needed."""
import unittest
from types import SimpleNamespace
from faultseeker.server import progress, results, runs


def sample():
    rows = []
    for i in range(53):
        address = f"0x{i:040x}"
        identity = f"item{i}@{address}"
        row = dict(identity=identity, function=f"item{i}", address=address,
                   execution="completed" if i < 3 else "failed",
                   evidence="complete" if not i else "source_missing" if i < 3 else "not_analyzed")
        if i == 3:
            row["failure"] = "source_unavailable"
        elif i > 3:
            row.update(stop_reason="candidate_token_budget", failure="candidate_token_budget")
        rows.append(row)
    limits = {r["identity"]: r["stop_reason"] for r in rows if "stop_reason" in r}
    first = next(iter(limits))
    return dict(function_results=rows, evidence_gaps={r["identity"]: ["no function source code"] for r in rows[1:4]},
                coverage=dict(candidates=53, selected=53, analyzed=3, pending=[], omitted=[],
                              failed=[r["identity"] for r in rows[3:]], limited=True, status="limited",
                              evidence_limited=True, source_missing_count=2, limit_stops=limits,
                              first_limit_identity=first, limit_scope="individual",
                              stop_reason="candidate_token_budget", stopped_at=first),
                analysis_jobs_started=52, run_token_limit=500000, run_tokens_used=447594,
                run_unconfirmed_reserve=0, ranking_phase_tokens=985, ranking_reserve_tokens=50000)


class ReportIntegrity(unittest.TestCase):
    def test_counts(self):
        report = results.normalize(sample())
        cov = report["coverage"]
        self.assertEqual((cov["blocked_count"], cov["failed_count"], cov["pending_count"]), (49, 50, 0))
        self.assertEqual(len(report["functions"]), 53)
        self.assertEqual(report["resources"]["analysis_jobs_started"], 52)
        self.assertEqual(cov["report_status"], "limited")

    def test_warning(self):
        warnings = results.normalize(sample())["warnings"]
        line = next(w for w in warnings if "No source code was available" in w)
        self.assertIn("2 analyzed functions", line)
        self.assertNotIn("item3@", line)
        self.assertTrue(any("trace was insufficient" in w for w in warnings))

    def test_resources(self):
        r = results.normalize(sample())["resources"]
        self.assertEqual((r["remaining"], r["unused_ranking_reserve"], r["unallocated"]), (52406, 49015, 3391))

    def test_unknown_resources(self):
        self.assertEqual(results._resource_summary({"run_tokens_used": True, "ranking_phase_tokens": -1}), {})

    def test_legacy_export(self):
        data = sample()
        del data["coverage"]["limit_scope"], data["coverage"]["first_limit_identity"]
        warnings = results.normalize(data)["warnings"]
        self.assertFalse(any("First recorded" in w or "Stopped at" in w for w in warnings))

    def test_paused(self):
        data = sample()
        data["coverage"]["resume_at"] = "item5"
        self.assertEqual(results.normalize(data)["coverage"]["report_status"], "paused")

    def test_progress(self):
        update = progress.parse_line("[52/53] Analyzing example...")
        self.assertEqual(update.title, "Analysis job 52")
        self.assertIn("initially planned 53", update.activity)

    def test_finalization(self):
        manager = object.__new__(runs.RunManager)
        manager.result = lambda *a, **kw: sample()
        manager._write_result = lambda *a: None
        run = runs.Run("0x" + "0"*64, "eth", "mock", "offline", "mock")
        run.proc = SimpleNamespace(returncode=0)
        run.result_ready = True
        manager._decide(run, False)
        self.assertEqual(run.state, "completed")
        self.assertEqual(run.current["title"], "Report ready with limitations")
        self.assertEqual(run.summary["incomplete_count"], 50)
        self.assertEqual(run.summary["blocked_count"], 49)
        self.assertEqual(run.summary["failed_count"], 1)
