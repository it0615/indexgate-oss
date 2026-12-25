"""Hand-checked per-query comparison and bootstrap intervals."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from indexgate import regression
from indexgate.store import IndexGateError, Store


def row(identifier, baseline, candidate):
    def side(value):
        return {"ranked_ids": [], "ndcg_at_5": value, "recall_at_5": value}

    return {"id": identifier, "query": identifier, "relevant": ["d"],
            "baseline": side(baseline), "candidate": side(candidate)}


class RegressionTests(unittest.TestCase):
    def test_wins_losses_ties_and_mean_match_hand_calculation(self):
        rows = [row("up", 0.0, 1.0), row("down", 1.0, 0.5), row("same", 0.5, 0.5), row("up2", 0.25, 0.5)]
        result = regression.compare(rows)["metrics"]["ndcg_at_5"]
        self.assertEqual((result["wins"], result["losses"], result["ties"]), (2, 1, 1))
        # (1 - 0.5 + 0 + 0.25) / 4
        self.assertAlmostEqual(result["mean_delta"], 0.1875)

    def test_rounding_noise_is_a_tie(self):
        result = regression.compare([row("q", 0.1 + 0.2, 0.3)])["metrics"]["ndcg_at_5"]
        self.assertEqual((result["wins"], result["losses"], result["ties"]), (0, 0, 1))

    def test_changed_queries_list_losses_first_and_omit_ties(self):
        rows = [row("same", 1.0, 1.0), row("gain", 0.0, 1.0), row("small-loss", 1.0, 0.9), row("big-loss", 1.0, 0.0)]
        changed = regression.compare(rows)["changed_queries"]
        self.assertEqual([item["id"] for item in changed], ["big-loss", "small-loss", "gain"])
        self.assertEqual(changed[0]["delta"], {"ndcg_at_5": -1.0, "recall_at_5": -1.0})

    def test_interval_of_identical_deltas_has_no_width(self):
        rows = [row(str(n), 0.25, 0.75) for n in range(4)]
        self.assertEqual(regression.compare(rows)["metrics"]["recall_at_5"]["interval"], [0.5, 0.5])

    def test_interval_matches_the_exact_two_query_distribution(self):
        # Resampling deltas {0, 1} twice gives means 0, 0.5, 1 with
        # probabilities 1/4, 1/2, 1/4. The central 40% is therefore 0.5 alone
        # and the central 95% spans the full range.
        rows = [row("same", 0.0, 0.0), row("up", 0.0, 1.0)]
        self.assertEqual(regression.compare(rows)["metrics"]["ndcg_at_5"]["interval"], [0.0, 1.0])
        narrow = regression.compare(rows, confidence=0.4)["metrics"]["ndcg_at_5"]["interval"]
        self.assertEqual(narrow, [0.5, 0.5])

    def test_percentiles_use_nearest_rank(self):
        ordered = [10, 20, 30, 40]
        self.assertEqual(regression.nearest_rank(ordered, 0.0), 10)
        self.assertEqual(regression.nearest_rank(ordered, 0.25), 10)
        self.assertEqual(regression.nearest_rank(ordered, 0.26), 20)
        self.assertEqual(regression.nearest_rank(ordered, 1.0), 40)

    def test_same_seed_repeats_and_another_seed_changes_the_resampling(self):
        rows = [row(str(n), 0.0, n / 37) for n in range(12)]
        first = regression.compare(rows, seed=1, resamples=50)
        self.assertEqual(first, regression.compare(rows, seed=1, resamples=50))
        self.assertNotEqual(first["metrics"], regression.compare(rows, seed=2, resamples=50)["metrics"])

    def test_invalid_settings_are_rejected(self):
        rows = [row("q", 0.0, 1.0)]
        for settings in ({"resamples": 0}, {"confidence": 1.0}, {"confidence": float("nan")}, {"seed": "x"}):
            with self.subTest(settings=settings), self.assertRaises(IndexGateError) as context:
                regression.compare(rows, **settings)
            self.assertEqual(context.exception.code, "invalid_input")


class StoredReportTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.directory = Path(self.temp_dir.name)
        self.store = Store(self.directory / "state")

    def write(self, name, rows):
        path = self.directory / name
        path.write_text("".join(json.dumps(item, ensure_ascii=False) + "\n" for item in rows), encoding="utf-8")
        return path

    def test_compare_reads_a_stored_report_and_names_both_analyzers(self):
        # "안내" finds only its document. "출입카드를" needs bigrams.
        self.store.init(self.write("suite.jsonl", [
            {"id": f"q{n}", "query": "안내", "relevant": ["guide"]} for n in range(9)
        ] + [{"id": "q9", "query": "출입카드를", "relevant": ["card"]}]))
        corpus = self.write("corpus.jsonl", [
            {"id": "card", "title": "출입카드", "text": "분실 신고"},
            {"id": "guide", "title": "안내", "text": "정문 위치"},
        ])
        words = self.store.build(corpus)["content_id"]
        first = self.store.evaluate(words)
        with self.assertRaises(IndexGateError) as context:
            self.store.compare(first["report_id"])
        self.assertEqual(context.exception.code, "conflict")
        self.store.promote(first["report_id"], 0)
        before = self.store.status()

        second = self.store.evaluate(self.store.build(corpus, analyzer="hangul-bigram")["content_id"])
        result = self.store.compare(second["report_id"], seed=7, resamples=200)
        self.assertEqual(result["baseline"], {"content_id": words, "analyzer": "unicode61"})
        self.assertEqual(result["candidate"],
                         {"content_id": second["candidate_id"], "analyzer": "hangul-bigram"})
        recall = result["metrics"]["recall_at_5"]
        self.assertEqual((recall["wins"], recall["losses"], recall["ties"]), (1, 0, 9))
        self.assertAlmostEqual(recall["mean_delta"], second["delta"]["recall_at_5"])
        self.assertEqual([item["id"] for item in result["changed_queries"]], ["q9"])
        self.assertEqual((result["seed"], result["resamples"]), (7, 200))
        self.assertEqual(self.store.status(), before)

        command = subprocess.run(
            [sys.executable, "-m", "indexgate", "--state", str(self.directory / "state"), "compare",
             "--report", second["report_id"], "--seed", "7", "--resamples", "200"],
            capture_output=True, text=True, timeout=10, check=False,
        )
        self.assertEqual(command.returncode, 0, command.stderr)
        self.assertEqual(json.loads(command.stdout), result)

        with self.assertRaises(IndexGateError) as context:
            self.store.compare("missing")
        self.assertEqual(context.exception.code, "not_found")


if __name__ == "__main__":
    unittest.main()
