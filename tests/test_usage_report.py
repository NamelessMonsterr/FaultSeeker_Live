import unittest
from faultseeker.utils.usage_report import UsageReport, breakdown, summarize_log
from faultseeker.server.results import _resource_summary


class UsageChecks(unittest.TestCase):
    def test_settlement(self):
        u = UsageReport()
        u.receipt(100, 20, 120)
        u.receipt(4, 6, 10, True)
        u.job(True, 100)
        u.job(False, 20)
        u.job(False, 0)
        r = _resource_summary(dict(run_tokens_used=130, usage_report=u.export()))
        self.assertEqual((r["input_tokens"], r["output_tokens"], r["estimated_records"]), (104, 26, 1))
        self.assertEqual((r["failed_job_tokens"], r["other_tokens"], r["zero_cost_failed_jobs"]), (20, 10, 1))

    def test_total_only(self):
        u = UsageReport()
        u.receipt(None, None, 12)
        self.assertEqual(breakdown(u.export(), 12)["unsplit_tokens"], 12)

    def test_old_reports(self):
        self.assertNotIn("failed_job_tokens", _resource_summary({"run_tokens_used": 1}))

    def test_invalid_counts(self):
        u = UsageReport()
        self.assertEqual(breakdown(u.export(), 12), {})
        self.assertEqual(breakdown(dict(u.export(), failed_jobs=True), 0), {})
        u.job(False, 2)
        self.assertEqual(breakdown(u.export(), 0), {})

    def test_group_and_estimate(self):
        r = summarize_log(["[tokens] group prompt 40, completion 2, total 42, basis estimated_utf8_4",
                           "[candidates] 1 recorded (failed, 42 tokens)",
                           "[tokens] ranking prompt 7, completion 1, total 8"])
        self.assertEqual((r["failed_jobs"], r["failed_job_tokens"], r["other_tokens"]), (1, 42, 8))
        self.assertEqual(r["estimated_records"], 1)

    def test_repeated_or_missing_job(self):
        with self.assertRaises(ValueError):
            summarize_log(["[candidates] 2 recorded (failed, 0 tokens)"])

    def test_isolation(self):
        a, b = UsageReport(), UsageReport()
        a.receipt(2, 3, 5)
        self.assertEqual(b.usage_records, 0)
