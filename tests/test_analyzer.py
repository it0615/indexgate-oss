"""Analyzer selection, Korean matching and cross-analyzer release checks."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unicodedata
import unittest

from indexgate import retrieval
from indexgate._data import IndexGateError, canonical_json, text_digest
from indexgate.store import Store

BIGRAM = "hangul-bigram"
DOCS = [
    {"id": "card", "title": "출입카드 분실 신고", "text": "분실한 카드는 즉시 사용정지를 요청한다."},
    {"id": "dns", "title": "DNS캐시 갱신", "text": "서버를 옮긴 뒤 TTL 300초를 확인한다."},
    {"id": "leak", "title": "누수 접수", "text": "바닥에 물이 고이면 3층 관제에 알린다."},
    {"id": "cafe", "title": "Café OR", "text": "title NEAR menu"},
]


class AnalyzerTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.directory = Path(self.temp_dir.name)

    def write_jsonl(self, name, rows):
        path = self.directory / name
        path.write_text(
            "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8"
        )
        return path

    def search(self, query, analyzer=BIGRAM, rows=DOCS):
        path = self.directory / "artifact.sqlite"
        path.unlink(missing_ok=True)
        retrieval.write_artifact(path, rows, analyzer)
        with retrieval.open_artifact(path, retrieval.file_digest(path)) as db:
            return [hit["doc_id"] for hit in retrieval.rank(db, query, 5)]

    def test_default_content_identity_is_the_one_v0_1_0_computed(self):
        rows = sorted(DOCS, key=lambda row: row["id"])
        released = text_digest(canonical_json({
            "corpus": rows, "schema_version": 1, "engine": "sqlite-fts5",
            "engine_version": sqlite3.sqlite_version,
            "tokenizer": "unicode61 remove_diacritics 2",
            "title_weight": 2.0, "text_weight": 1.0,
        }))
        self.assertEqual(retrieval.content_id(rows), released)
        self.assertEqual(retrieval.content_id(rows, "unicode61"), released)
        self.assertNotEqual(retrieval.content_id(rows, BIGRAM), released)

    def test_bigrams_match_through_particles_and_compounds(self):
        self.assertEqual(self.search("출입카드를", "unicode61"), [])
        self.assertEqual(self.search("출입카드를"), ["card"])
        self.assertEqual(self.search("사용정지는"), ["card"])
        self.assertEqual(self.search("카드"), ["card"])

    def test_mixed_scripts_and_numbers_split_at_the_hangul_boundary(self):
        self.assertEqual(self.search("dns"), ["dns"])
        self.assertEqual(self.search("dns를"), ["dns"])
        self.assertEqual(self.search("캐시"), ["dns"])
        self.assertEqual(self.search("300"), ["dns"])
        self.assertEqual(self.search("30"), [])
        self.assertEqual(self.search("3층에서"), ["leak"])

    def test_one_syllable_query_word_matches_the_word_with_a_particle(self):
        self.assertEqual(self.search("물"), ["leak"])
        self.assertEqual(self.search("물", rows=[{"id": "a", "title": "물", "text": "물"}]), ["a"])
        # A lone syllable is only looked up at the start of a bigram.
        self.assertEqual(self.search("뇨"), [])

    def test_decomposed_and_composed_input_give_identical_results(self):
        decomposed = [
            {key: unicodedata.normalize("NFD", value) for key, value in row.items()} for row in DOCS
        ]
        self.assertNotEqual(decomposed, DOCS)
        for query in ("출입카드를", "물", "CAFÉ"):
            expected = self.search(query)
            self.assertTrue(expected)
            with self.subTest(query=query):
                self.assertEqual(self.search(unicodedata.normalize("NFD", query)), expected)
                self.assertEqual(self.search(query, rows=decomposed), expected)

    def test_query_syntax_is_searched_as_words_and_never_executed(self):
        for analyzer in ("unicode61", BIGRAM):
            with self.subTest(analyzer=analyzer):
                self.assertEqual(self.search('"(*&) ^ -:', analyzer), [])
                self.assertEqual(self.search('title : "없음" NOT', analyzer), ["cafe"])
                self.assertEqual(self.search("doc_id: card", analyzer), [])
                self.assertEqual(self.search("캐시* AND 없는말", analyzer), ["dns"] if analyzer == BIGRAM else [])
                self.assertEqual(self.search('물" OR "dns', analyzer),
                                 ["cafe", "dns", "leak"] if analyzer == BIGRAM else ["cafe"])
                self.assertEqual(self.search("'; DROP TABLE documents; --", analyzer), [])

    def test_query_word_beyond_the_token_limit_is_invalid_input(self):
        # SQLite cuts a token at 32,768 bytes, here in the middle of a 3-byte character.
        for analyzer, word in (("unicode61", "가" * 10_923), ("unicode61", "漢" * 10_923), (BIGRAM, "漢" * 10_923)):
            with self.subTest(analyzer=analyzer, word=word[0]), self.assertRaises(IndexGateError) as context:
                self.search(word, analyzer)
            self.assertEqual(context.exception.code, "invalid_input")

    def test_long_queries_within_the_token_limit_still_work(self):
        rows = [{"id": "long", "title": "가" * 10_922, "text": "漢" * 10_922}]
        self.assertEqual(self.search("가" * 10_922, "unicode61", rows), ["long"])
        self.assertEqual(self.search("漢" * 10_922, "unicode61", rows), ["long"])
        self.assertEqual(self.search("가" * 20_000, BIGRAM, rows), ["long"])
        self.assertEqual(self.search("없음 " * 20_000 + "menu", "unicode61"), ["cafe"])
        ascii_rows = [{"id": "ascii", "title": "a" * 40_000, "text": "b"}]
        self.assertEqual(self.search("a" * 40_000, "unicode61", ascii_rows), ["ascii"])

    def test_results_show_the_original_title(self):
        path = self.directory / "artifact.sqlite"
        retrieval.write_artifact(path, DOCS, BIGRAM)
        with retrieval.open_artifact(path, retrieval.file_digest(path)) as db:
            self.assertEqual(retrieval.rank(db, "카드", 1)[0]["title"], "출입카드 분실 신고")

    def test_title_weight_and_id_tie_break_hold_for_bigrams(self):
        rows = [
            {"id": "c", "title": "안내", "text": "소화기"},
            {"id": "b", "title": "소화기", "text": "안내"},
            {"id": "a", "title": "소화기", "text": "안내"},
            {"id": "d", "title": "기타", "text": "문서"},
            {"id": "e", "title": "기타", "text": "서류"},
            {"id": "f", "title": "기타", "text": "목록"},
            {"id": "g", "title": "기타", "text": "번호"},
        ]
        self.assertEqual(self.search("소화기", rows=rows), ["a", "b", "c"])

    def test_unknown_analyzer_is_rejected_when_building(self):
        with self.assertRaises(IndexGateError) as context:
            self.search("물", "mecab")
        self.assertEqual(context.exception.code, "invalid_input")
        self.assertIn("hangul-bigram", str(context.exception))

    def test_index_from_an_unknown_analyzer_fails_with_a_clear_message(self):
        path = self.directory / "future.sqlite"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE VIRTUAL TABLE documents_future USING fts5(title, text)")
        with self.assertRaises(IndexGateError) as context:
            with retrieval.open_artifact(path, retrieval.file_digest(path)):
                self.fail("opened an index without a known analyzer")
        self.assertEqual(context.exception.code, "integrity_error")
        self.assertIn("analyzer", str(context.exception))

    def test_v0_1_0_index_file_opens_with_the_default_analyzer(self):
        path = self.directory / "released.sqlite"
        with closing(sqlite3.connect(path)) as db, db:
            # The exact statement v0.1.0 used to create an artifact.
            db.execute("CREATE VIRTUAL TABLE documents USING fts5("
                       "doc_id UNINDEXED, title, text, tokenize='unicode61 remove_diacritics 2')")
            db.execute("INSERT INTO documents VALUES ('a', '출입카드', '분실')")
        with retrieval.open_artifact(path, retrieval.file_digest(path)) as db:
            self.assertEqual(db.analyzer, "unicode61")
            self.assertEqual([hit["doc_id"] for hit in retrieval.rank(db, "출입카드", 5)], ["a"])
            self.assertEqual(retrieval.rank(db, "출입카드를", 5), [])

    def test_gate_compares_and_switches_between_analyzers(self):
        # Two answers: whole words find only one of them, so bigrams improve recall.
        suite = self.write_jsonl("suite.jsonl", [
            {"id": f"q{n}", "query": "출입카드", "relevant": ["card"]} for n in range(9)
        ] + [{"id": "q9", "query": "물 분실", "relevant": ["card", "leak"]}])
        corpus = self.write_jsonl("corpus.jsonl", DOCS)
        store = Store(self.directory / "state")
        store.init(suite)
        words = store.build(corpus)
        bigrams = store.build(corpus, analyzer=BIGRAM)
        self.assertEqual((words["analyzer"], bigrams["analyzer"]), ("unicode61", BIGRAM))
        self.assertNotEqual(words["content_id"], bigrams["content_id"])
        store.promote(store.evaluate(words["content_id"])["report_id"], 0)
        self.assertEqual(store.search("출입카드를")["results"], [])

        report = store.evaluate(bigrams["content_id"])
        self.assertTrue(report["passed"])
        self.assertEqual(report["baseline_id"], words["content_id"])
        self.assertAlmostEqual(report["delta"]["recall_at_5"], 0.05)
        store.promote(report["report_id"], 1)
        self.assertEqual(store.search("출입카드를")["results"][0]["doc_id"], "card")
        store.rollback(2)
        self.assertEqual(store.search("출입카드를")["results"], [])

    def test_cli_selects_the_analyzer_and_keeps_the_default(self):
        suite = self.write_jsonl("suite.jsonl", [{"id": "q", "query": "카드", "relevant": ["card"]}])
        corpus = self.write_jsonl("corpus.jsonl", DOCS)

        def cli(*args):
            return subprocess.run(
                [sys.executable, "-m", "indexgate", "--state", str(self.directory / "state"), *map(str, args)],
                capture_output=True, text=True, timeout=10, check=False,
            )

        self.assertEqual(cli("init", "--suite", suite).returncode, 0)
        default = json.loads(cli("build", "--corpus", corpus).stdout)
        self.assertEqual(default["analyzer"], "unicode61")
        chosen = json.loads(cli("build", "--corpus", corpus, "--analyzer", BIGRAM).stdout)
        self.assertEqual(chosen["analyzer"], BIGRAM)
        self.assertNotEqual(default["content_id"], chosen["content_id"])
        rejected = cli("build", "--corpus", corpus, "--analyzer", "mecab")
        self.assertNotEqual(rejected.returncode, 0)
        self.assertEqual(json.loads(rejected.stderr)["error"]["code"], "invalid_input")


if __name__ == "__main__":
    unittest.main()
