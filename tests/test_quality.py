import json
from pathlib import Path
import tempfile
import unittest

from indexgate import quality
from indexgate._data import IndexGateError


class QualityTests(unittest.TestCase):
    def test_rank_two_partial_relevance_keeps_unmatched_doc_in_denominator(self):
        result = quality.ranked_metrics(["irrelevant", "hit"], ["missing", "hit"])
        self.assertAlmostEqual(result["ndcg_at_5"], 0.3868528, places=7)
        self.assertEqual(result["recall_at_5"], 0.5)

    def test_rank_after_five_and_empty_ranking_contribute_zero(self):
        for ranked in ([], ["a", "b", "c", "d", "e", "hit"]):
            with self.subTest(ranked=ranked):
                result = quality.ranked_metrics(ranked, ["hit"])
                self.assertEqual(result, {"ndcg_at_5": 0.0, "recall_at_5": 0.0})

    def test_initial_absolute_thresholds_are_inclusive(self):
        metrics = {"ndcg_at_5": 0.80, "recall_at_5": 0.85}
        verdict = quality.assess(metrics, None)
        self.assertTrue(verdict["passed"])
        self.assertIsNone(verdict["delta"])
        self.assertEqual({row["kind"] for row in verdict["checks"]}, {"absolute"})

    def test_relative_thresholds_are_inclusive(self):
        baseline = {"ndcg_at_5": 1.0, "recall_at_5": 1.0}
        candidate = {"ndcg_at_5": 0.98, "recall_at_5": 0.98}
        self.assertTrue(quality.assess(candidate, baseline)["passed"])

    def test_relative_recall_can_fail_even_when_all_absolute_checks_pass(self):
        baseline = {"ndcg_at_5": 0.92, "recall_at_5": 0.94}
        candidate = {"ndcg_at_5": 0.91, "recall_at_5": 0.90}
        verdict = quality.assess(candidate, baseline)
        self.assertFalse(verdict["passed"])
        self.assertAlmostEqual(verdict["delta"]["recall_at_5"], -0.04)
        failures = [row for row in verdict["checks"] if not row["passed"]]
        self.assertEqual([(row["kind"], row["metric"]) for row in failures],
                         [("relative", "recall_at_5")])

    def test_suite_rejects_missing_and_duplicate_ground_truth(self):
        valid = {"id": "q1", "query": "access", "relevant": ["policy"]}
        invalid = [
            [],
            [valid, valid],
            [{**valid, "query": ""}],
            [{**valid, "relevant": []}],
            [{**valid, "relevant": ["policy", "policy"]}],
            [{**valid, "relevant": [" "]}],
            [{**valid, "relevant": "policy"}],
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "queries.jsonl"
            for records in invalid:
                with self.subTest(records=records):
                    path.write_text("".join(json.dumps(row) + "\n" for row in records))
                    with self.assertRaises(IndexGateError) as context:
                        quality.read_suite(path)
                    self.assertEqual(context.exception.code, "invalid_input")
