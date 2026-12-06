import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class BenchmarkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as directory:
            script = ROOT / "scripts" / "benchmark.py"
            cls.runs = [
                subprocess.run(
                    [sys.executable, str(script), "--repeats", "2", "--output", str(destination)],
                    cwd=directory,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                for destination in (Path(directory) / "first.json", Path(directory) / "second.json")
            ]
            cls.reports = [
                json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
                for path in (Path(directory) / "first.json", Path(directory) / "second.json")
            ]

    def report(self):
        self.assertEqual(self.runs[0].returncode, 0, self.runs[0].stderr)
        self.assertIsNotNone(self.reports[0], "benchmark did not write its requested JSON")
        return self.reports[0]

    def test_frozen_quality_distinguishes_releases_using_ranked_results(self):
        report = self.report()
        quality = report["quality"]
        manifest = report["workload"]["fixtures"]
        self.assertGreaterEqual(manifest["baseline.jsonl"]["records"], 36)
        gate = manifest["queries.jsonl"]
        self.assertGreaterEqual(gate["records"], 30)
        self.assertEqual(gate["sha256"], hashlib.sha256((ROOT / "fixtures/queries.jsonl").read_bytes()).hexdigest())
        self.assertTrue(quality["baseline"]["passed"])
        self.assertTrue(quality["candidate"]["passed"])
        self.assertFalse(quality["regressed"]["passed"])
        for name in ("baseline", "candidate", "regressed", "relative_only"):
            evaluation = quality[name]
            self.assertEqual(len(evaluation["queries"]), gate["records"])
            self.assertEqual(evaluation["suite_id"], quality["baseline"]["suite_id"])
            for metric in ("ndcg_at_5", "recall_at_5"):
                per_query = sum(row["candidate"][metric] for row in evaluation["queries"])
                self.assertAlmostEqual(evaluation["candidate"][metric], per_query / gate["records"])
        self.assertTrue(any(len(row["relevant"]) > 1 for row in quality["candidate"]["queries"]))
        self.assertTrue(any(row["candidate"]["recall_at_5"] < 1 for row in quality["baseline"]["queries"]))
        self.assertTrue(any(row["candidate"]["recall_at_5"] == 0 for row in quality["regressed"]["queries"]))
        relative = quality["relative_only"]
        self.assertFalse(relative["passed"])
        self.assertEqual({check["kind"] for check in relative["checks"] if not check["passed"]}, {"relative"})

    def test_paraphrases_are_reported_under_a_separate_suite(self):
        report = self.report()
        diagnostic = report["diagnostic"]
        self.assertFalse(diagnostic["gating"])
        self.assertNotEqual(diagnostic["quality"]["candidate"]["suite_id"], report["quality"]["candidate"]["suite_id"])
        self.assertGreaterEqual(len(diagnostic["quality"]["candidate"]["queries"]), 12)
        self.assertTrue(diagnostic["failure_examples"])

    def test_operations_recover_rankings_and_serialize_contenders(self):
        report = self.report()
        operations = report["operations"]
        for event in ("stale_expected_generation", "stale_report", "aba_stale_report"):
            self.assertEqual(operations[event]["code"], "conflict")
            self.assertTrue(operations[event]["unchanged"])
        self.assertEqual(operations["corrupt_candidate"]["code"], "integrity_error")
        self.assertTrue(operations["corrupt_candidate"]["unchanged"])
        self.assertTrue(operations["recovery"]["separate_process"])
        self.assertTrue(operations["recovery"]["status_and_history_match"])
        self.assertEqual(operations["recovery"]["generation"], 2)
        rollback = operations["rollback"]
        self.assertEqual(rollback["baseline_rankings"], rollback["restored_rankings"])
        self.assertEqual(rollback["matched_queries"], report["workload"]["fixtures"]["queries.jsonl"]["records"])
        self.assertEqual(rollback["generation"], 3)
        for trial in operations["race"]:
            self.assertEqual(sorted(trial["outcomes"]), ["conflict", "promoted"])
            self.assertEqual(trial["event_delta"], 1)
            self.assertEqual(trial["final_generation"], trial["expect_generation"] + 1)

    def test_repeated_runs_produce_the_same_quality_and_rankings(self):
        first = self.report()
        self.assertEqual(self.runs[1].returncode, 0, self.runs[1].stderr)
        second = self.reports[1]
        self.assertEqual(first["quality"], second["quality"])
        self.assertEqual(first["diagnostic"], second["diagnostic"])
        self.assertEqual(first["operations"]["rollback"], second["operations"]["rollback"])
        self.assertTrue(first["repeat_quality_match"])
        for key, values in first["latency"]["search"].items():
            query_count = first["workload"]["fixtures"]["queries.jsonl"]["records"]
            self.assertEqual(values["sample_count"], query_count * 2, key)
            self.assertEqual(values["sample_count"], len(values["samples_ms"]))
            self.assertLessEqual(values["p50_ms"], values["p95_ms"])
            self.assertEqual(values["warmup_queries"], query_count * 2)


if __name__ == "__main__":
    unittest.main()
