"""Offline coverage contract. Uses only synthetic identities and recorded outcomes."""
import unittest
from copy import deepcopy
from itertools import product
from faultseeker.server.results import normalize
from faultseeker.utils.coverage_audit import scope_counts
from tests.test_report_state import decide

ADDR = "0x" + "a"*40
KEY = f"f0_{ADDR}"
ID = f"f0@{ADDR}"


def fixture(count=28):
    rows = [dict(identity=f"f{i}@{ADDR}", address=ADDR, function=f"f{i}",
                 execution="omitted" if i else "completed",
                 evidence="not_analyzed" if i else "complete") for i in range(count)]
    return dict(coverage=dict(status="limited" if count>1 else "complete", limited=count>1,
                              selected=1, candidates=count, analyzed=1, failed=[], pending=[],
                              evidence_limited=False, omitted=[r["identity"] for r in rows[1:]]),
                function_results=rows, candidate_order={"only":[ID]},
                ranked_suspicious_functions=[KEY], potentially_vulnerable_functions={KEY:["A", "A", "B"]})


class CoverageAudit(unittest.TestCase):
    def test_requested_only(self):
        raw = fixture()
        original = deepcopy(raw)
        d = normalize(raw)
        self.assertEqual(original, raw)
        self.assertEqual(d["coverage"]["request_scope"], dict(requested=1, matched=1, selected=1, completed=1))
        self.assertEqual(d["coverage"]["omitted_count"], 27)
        self.assertEqual(d["report_status"], "limited")
        self.assertIn("27 outside the requested scope", str(d["warnings"]))
        self.assertNotIn("model narrowed", str(d["warnings"]))
        self.assertEqual(d["functions"][2]["reason"], "Outside the requested scope.")
        self.assertEqual(d["candidate_accounting"]["items"][2]["reason"], "Outside the requested scope.")

    def test_raw_scope_without_saved_order(self):
        raw = fixture()
        raw.pop("candidate_order")
        raw["coverage"]["request_scope"] = dict(requested=1, matched=1, selected=1, completed=1)
        d = normalize(raw)
        self.assertIn("27 outside the requested scope", str(d["warnings"]))

    def test_order_is_not_a_filter(self):
        raw = fixture()
        raw["candidate_order"] = {"first":[ID]}
        d = normalize(raw)
        self.assertNotIn("request_scope", d["coverage"])
        self.assertIn("no confirmed selection reason", str(d["warnings"]))

    def test_mixed_exclusions(self):
        raw = fixture(3)
        raw["candidate_order"]["only"].append(f"f1@{ADDR}")
        raw["function_results"][1]["reason"] = "narrowing round 1: excluded"
        d = normalize(raw)
        self.assertIn("1 excluded by model selection", str(d["warnings"]))
        self.assertIn("1 outside the requested scope", str(d["warnings"]))
        self.assertEqual(d["coverage"]["request_scope"]["completed"], 1)
        self.assertEqual(d["coverage"]["request_scope"]["requested"], 2)

    def test_unmatched_and_duplicate_requests(self):
        raw = fixture(1)
        raw["candidate_order"]["only"] += [ID, "unknown"]
        d = normalize(raw)
        self.assertEqual(d["report_status"], "limited")
        self.assertEqual(d["coverage"]["request_scope"]["requested"], 2)
        self.assertIn("absent from the candidate list", str(d["warnings"]))

    def test_single_result_and_duplicate_notes(self):
        raw = fixture()
        r = normalize(raw)["ranking"][0]
        self.assertEqual(r["evidence"], ["A", "B"])
        self.assertEqual(r["duplicate_notes"], 1)
        self.assertIsNone(decide(raw).summary["top_function"])
        self.assertEqual(decide(raw).summary["request_scope"]["completed"], 1)

    def test_complete_rows_override_stale_totals(self):
        raw = fixture()
        raw["coverage"].update(analyzed=28, limited=False, status="complete", omitted=[])
        d = normalize(raw)
        self.assertEqual(d["coverage"]["analyzed"], 1)
        self.assertEqual(d["coverage"]["status"], "limited")
        self.assertIn("disagreed", str(d["warnings"]))

    def test_missing_rows_do_not_create_requested_success(self):
        raw = fixture()
        raw["function_results"].pop()
        d = normalize(raw)
        self.assertNotIn("request_scope", d["coverage"])
        self.assertIn("could not be verified", str(d["warnings"]))

    def test_duplicate_rows(self):
        raw = fixture()
        raw["function_results"][1] = raw["function_results"][0]
        self.assertNotIn("request_scope", normalize(raw)["coverage"])

    def test_reconciliation_across_partitions(self):
        for partition in product(("completed", "omitted", "pending", "failed"), repeat=4):
            raw = fixture(4)
            for row, outcome in zip(raw["function_results"], partition):
                row.update(execution=outcome, evidence="complete" if outcome=="completed" else "not_analyzed")
            c = normalize(raw)["coverage"]
            self.assertEqual(c["analyzed"]+c["failed_count"]+c["pending_count"]+c["omitted_count"],4)
            self.assertEqual(c["selected"]+c["omitted_count"],4)
            self.assertEqual(c["request_scope"]["completed"],int(partition[0]=="completed"))

    def test_unique_inventory(self):
        known = set(range(28)) | set(range(27,53))
        self.assertEqual(len(known),53)
        self.assertEqual(scope_counts([1,1], known, {1}, {1})["completed"],1)

    def test_limited_evidence_overrides_stale_adequacy(self):
        data = fixture(1)
        data["function_results"][0]["evidence"] = "source_missing"
        report = normalize(data)
        self.assertEqual(report["report_status"],"limited")
        self.assertTrue(report["coverage"]["evidence_limited"])
        self.assertEqual(report["coverage"]["source_missing_count"],1)

    def test_request_does_not_overwrite_pause(self):
        data = fixture()
        data["coverage"].update(resume_at=ID, stop_reason="provider_outage", pending=[ID], analyzed=0)
        data["function_results"][0].update(execution="pending",evidence="not_analyzed")
        data["ranked_suspicious_functions"]=[]
        data["potentially_vulnerable_functions"]={}
        doc=normalize(data)
        self.assertEqual(doc["report_status"],"paused")
        self.assertEqual(doc["coverage"]["request_scope"]["completed"],0)
        self.assertEqual(doc["coverage"]["remaining_candidates"],1)

    def test_pre_scope_counts_are_separate_from_overlap(self):
        data = fixture(53)
        data["coverage"]["pre_scope_only_count"] = 25
        doc=normalize(data)
        self.assertEqual(doc["coverage"]["omitted_count"],52)
        self.assertEqual(doc["coverage"]["pre_scope_only_count"],25)
        self.assertEqual(doc["coverage"]["candidates"],53)
        self.assertIn("includes 25 identities",str(doc["warnings"]))
