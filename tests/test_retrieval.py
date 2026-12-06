import json
from pathlib import Path
import tempfile
import unittest

from indexgate import retrieval
from indexgate._data import IndexGateError


def documents(path, rows):
    path.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
        encoding="utf-8",
    )
    return path


class RetrievalTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.directory = Path(self.temp_dir.name)

    def test_content_identity_ignores_record_and_key_order(self):
        first = {"id": "a", "title": "Entry passes", "text": "Show your pass"}
        second = {"id": "b", "title": "Guest check-in", "text": "Sign at reception"}
        path = documents(self.directory / "corpus.jsonl", [first, second])
        original = retrieval.content_id(retrieval.read_corpus(path))

        documents(path, [second, dict(reversed(list(first.items())))])
        self.assertEqual(
            original, retrieval.content_id(retrieval.read_corpus(path))
        )

        documents(path, [second, {**first, "text": "Show your new pass"}])
        self.assertNotEqual(
            original, retrieval.content_id(retrieval.read_corpus(path))
        )

    def test_literal_rank_weights_title_and_resolves_ties_by_id(self):
        rows = [
            {"id": "c", "title": "after fire", "text": "procedures"},
            {"id": "a", "title": "after procedures", "text": "fire"},
            {"id": "b", "title": "after fire", "text": "procedures"},
            {"id": "d", "title": "ordinary", "text": "hours only"},
            {"id": "e", "title": "near", "text": "hall OR"},
        ]
        path = self.directory / "artifact.sqlite"
        retrieval.write_artifact(path, rows)

        with retrieval.open_artifact(path, retrieval.file_digest(path)) as db:
            matches = retrieval.rank(db, "fire", 5)
            self.assertEqual([row["doc_id"] for row in matches], ["b", "c", "a"])
            self.assertLess(matches[0]["score"], matches[2]["score"])
            self.assertEqual(matches[0]["score"], matches[1]["score"])
            self.assertEqual(retrieval.rank(db, "unmatched", 5), [])
            self.assertEqual(retrieval.rank(db, '"(*&)', 5), [])
            literal = retrieval.rank(db, 'title: "fire" OR NEAR(*)', 10)
            self.assertEqual({row["doc_id"] for row in literal}, {"a", "b", "c", "e"})

    def test_query_uses_the_same_unicode_tokens_as_the_document_index(self):
        path = self.directory / "artifact.sqlite"
        retrieval.write_artifact(
            path, [{"id": "cafe", "title": "Café", "text": "출입 안내"}]
        )
        with retrieval.open_artifact(path, retrieval.file_digest(path)) as db:
            self.assertEqual(retrieval.rank(db, "CAFE\u0301", 1)[0]["doc_id"], "cafe")
            self.assertEqual(retrieval.rank(db, "출입·통제", 1)[0]["doc_id"], "cafe")

    def test_corpus_rejects_values_outside_document_schema(self):
        valid = {"id": "one", "title": "Title", "text": "Instructions"}
        bad_inputs = [
            [],
            [valid, valid],
            [{**valid, "id": " "}],
            [{**valid, "title": 3}],
            [{**valid, "text": "\t"}],
            [{**valid, "extra": True}],
        ]
        for rows in bad_inputs:
            with self.subTest(rows=rows):
                path = documents(self.directory / "corpus.jsonl", rows)
                with self.assertRaises(IndexGateError) as context:
                    retrieval.read_corpus(path)
                self.assertEqual(context.exception.code, "invalid_input")
