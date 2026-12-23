"""Integrity of the held-out Korean set and the script that measures it."""

import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from indexgate import quality, retrieval

ROOT = Path(__file__).resolve().parents[1]
HELDOUT = ROOT / "fixtures" / "heldout_ko"


def rows(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def load_script():
    spec = importlib.util.spec_from_file_location("evaluate_korean", ROOT / "scripts/evaluate_korean.py")
    module = importlib.util.module_from_spec(spec)
    path = list(sys.path)
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = path
    return module


class HeldOutSetTests(unittest.TestCase):
    def test_labels_point_at_documents_and_queries_are_new(self):
        suite = quality.read_suite(HELDOUT / "queries.jsonl")
        no_answer = rows(HELDOUT / "no_answer.jsonl")
        original = {row["id"] for row in retrieval.read_corpus(ROOT / "fixtures/candidate.jsonl")}
        added = {row["id"] for row in retrieval.read_corpus(HELDOUT / "documents.jsonl")}
        self.assertFalse(original & added)
        self.assertGreaterEqual(len(suite), 60)
        self.assertGreaterEqual(len(no_answer), 10)
        used = {label for row in suite for label in row["relevant"]}
        self.assertLessEqual(used, original | added)
        self.assertTrue(used & original and used & added)
        self.assertTrue(all(row.keys() == {"id", "query", "relevant"} and row["relevant"] == [] for row in no_answer))
        texts = [row["query"] for row in suite + no_answer]
        self.assertEqual(len(texts), len(set(texts)))
        seen = {row["query"] for name in ("queries", "challenge") for row in rows(ROOT / f"fixtures/{name}.jsonl")}
        self.assertFalse(seen & set(texts))


class KoreanScriptTests(unittest.TestCase):
    def test_set_measurement_matches_a_hand_calculated_example(self):
        script = load_script()
        documents = [
            {"id": "card", "title": "출입카드", "text": "분실 신고"},
            {"id": "guide", "title": "안내", "text": "정문 위치"},
        ]
        suite = [
            {"id": "A-1", "query": "출입카드를", "relevant": ["card"]},
            {"id": "A-2", "query": "안내", "relevant": ["guide"]},
            {"id": "B-1", "query": "안내", "relevant": ["card", "guide"]},
        ]
        with tempfile.TemporaryDirectory() as directory:
            paths = script.build(Path(directory), "toy", documents)
            result = script.measure_set(paths, suite)
            nothing = script.measure_no_answer(paths, [{"id": "N", "query": "분실물", "relevant": []}])
        # Whole words: 0, 1, 1/2. Bigrams: 1, 1, 1/2.
        self.assertAlmostEqual(result["unicode61"]["recall_at_5"], 0.5)
        self.assertAlmostEqual(result["hangul-bigram"]["recall_at_5"], 2.5 / 3)
        recall = result["comparison"]["metrics"]["recall_at_5"]
        self.assertEqual((recall["wins"], recall["losses"], recall["ties"]), (1, 0, 2))
        self.assertEqual(result["groups"]["A"]["unicode61"]["recall_at_5"], 0.5)
        self.assertEqual(result["groups"]["B"]["hangul-bigram"]["recall_at_5"], 0.5)
        self.assertEqual(nothing["unicode61"]["queries_with_any_result"], 0)
        self.assertEqual(nothing["hangul-bigram"]["queries_with_any_result"], 1)

    def test_recorded_measurement_replays_and_a_changed_record_is_reported(self):
        recorded = ROOT / "benchmarks" / "korean.json"
        report = json.loads(recorded.read_text(encoding="utf-8"))
        report["results"]["sets"]["heldout_korean"]["queries"][0]["candidate"]["ranked_ids"].reverse()
        with tempfile.TemporaryDirectory() as directory:
            changed = Path(directory) / "changed.json"
            changed.write_text(json.dumps(report), encoding="utf-8")
            runs = [
                subprocess.run([sys.executable, str(ROOT / "scripts/evaluate_korean.py"), "--check", str(path)],
                               cwd=directory, capture_output=True, text=True, timeout=60, check=False)
                for path in (recorded, changed)
            ]
        self.assertEqual(runs[0].returncode, 0, runs[0].stderr)
        self.assertEqual(runs[1].returncode, 1, runs[1].stdout)

    def test_breakdown_uses_recorded_rankings_and_matches_the_documents(self):
        script = load_script()
        row = {"relevant": ["a", "b"], "baseline": {"ranked_ids": []}, "candidate": {"ranked_ids": ["a"]}}
        toy = [{**row, "id": "MUL-05"}, {**row, "id": "COL-01", "relevant": ["a"]}]
        # Dropping the doubtful label "b" lifts MUL-05 recall from 1/2 to 1.
        self.assertEqual(script.average(toy)["candidate"]["recall_at_5"], 0.75)
        self.assertEqual(script.average(toy, {("MUL-05", "b")})["candidate"]["recall_at_5"], 1.0)

        recorded = json.loads((ROOT / "benchmarks/korean.json").read_text(encoding="utf-8"))
        table = script.breakdown(recorded)
        self.assertEqual(len(table.splitlines()), 6)
        self.assertIn(table, (ROOT / "README.md").read_text(encoding="utf-8"))
        self.assertIn(table, (ROOT / "benchmarks/README.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
