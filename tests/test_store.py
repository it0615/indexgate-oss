from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier
import unittest

from indexgate.store import IndexGateError, Store


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.directory = Path(self.temp_dir.name)
        self.state = self.directory / "state"
        self.store = Store(self.state)
        self.suite = self.write_jsonl(
            "queries.jsonl", [{"id": "q1", "query": "signal", "relevant": ["correct"]}]
        )

    def write_jsonl(self, name, rows):
        path = self.directory / name
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        return path

    def corpus(self, name, keyword="signal"):
        return self.write_jsonl(
            name + ".jsonl",
            [
                {"id": "correct", "title": keyword, "text": "Instructions"},
                {"id": name, "title": "Related signal", "text": "Operations"},
            ],
        )

    def report(self, name, keyword="signal"):
        candidate = self.store.build(self.corpus(name, keyword))["content_id"]
        return self.store.evaluate(candidate)

    def start(self):
        self.store.init(self.suite)
        baseline = self.report("baseline")
        self.store.promote(baseline["report_id"], 0)
        return baseline["candidate_id"]

    def assert_error_code(self, code, operation, *arguments):
        with self.assertRaises(IndexGateError) as context:
            operation(*arguments)
        self.assertEqual(context.exception.code, code)

    def execute_registry(self, sql, parameters=()):
        with closing(sqlite3.connect(self.state / "registry.sqlite")) as db, db:
            db.execute(sql, parameters)

    def artifact(self, version):
        return self.state / "artifacts" / (version + ".sqlite")

    def test_read_before_init_leaves_state_absent(self):
        self.assert_error_code("not_initialized", self.store.status)
        self.assert_error_code("not_initialized", self.store.history)
        self.assert_error_code("not_initialized", self.store.search, "signal")
        self.assertFalse(self.state.exists())

    def test_init_freezes_suite_and_does_not_reset_active_state(self):
        status = self.store.init(self.suite)
        self.assertEqual((status["generation"], status["active_id"]), (0, None))
        self.assert_error_code("not_ready", self.store.search, "signal")
        self.assert_error_code("not_ready", self.store.ready)
        report = self.report("baseline")
        transition = self.store.promote(report["report_id"], 0)
        old_status = self.store.status()
        self.assertEqual(self.store.init(self.suite), old_status)
        self.assertEqual(self.store.ready(), {"generation": 1, "active_id": transition["to_id"]})
        self.assertEqual(transition["to_id"], report["candidate_id"])

        self.write_jsonl("queries.jsonl", [{"id": "q2", "query": "new", "relevant": ["correct"]}])
        self.assert_error_code("conflict", self.store.init, self.suite)
        self.assertEqual(self.store.status(), old_status)
        fresh_report = self.report("new")
        self.assertEqual(fresh_report["suite_id"], status["suite_id"])
        self.assertEqual(fresh_report["queries"][0]["query"], "signal")

    def test_build_snapshot_survives_source_change_and_reuses_identical_artifact(self):
        self.store.init(self.suite)
        original_source = self.corpus("baseline")
        original_bytes = original_source.read_bytes()
        original = self.store.build(original_source)
        path = self.artifact(original["content_id"])
        original_artifact = path.read_bytes()
        old_mtime = path.stat().st_mtime_ns

        self.corpus("baseline", "unrelated")
        changed_id = self.store.build(original_source)["content_id"]
        self.assertNotEqual(original["content_id"], changed_id)
        report = self.store.evaluate(original["content_id"])
        self.assertTrue(report["passed"])
        self.assertEqual(path.read_bytes(), original_artifact)

        original_source.write_bytes(original_bytes)
        self.assertEqual(self.store.build(original_source), original)
        self.assertEqual(path.stat().st_mtime_ns, old_mtime)

    def test_report_identity_covers_quality_baseline_and_queries(self):
        baseline = self.start()
        report = self.report("candidate")
        self.assertEqual(report["baseline_id"], baseline)
        self.assertEqual(report["baseline_generation"], 1)
        self.assertEqual(report["queries"][0]["candidate"]["ranked_ids"], ["correct", "candidate"])
        self.assertEqual(report["queries"][0]["baseline"]["ranked_ids"], ["correct", "baseline"])
        payload = {key: value for key, value in report.items() if key != "report_id"}
        encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        self.assertEqual(report["report_id"], hashlib.sha256(encoded.encode()).hexdigest())
        self.assertEqual(report, self.store.evaluate(report["candidate_id"]))

    def test_failed_report_cannot_transition(self):
        self.start()
        report = self.report("regressed", "damaged")
        self.assertFalse(report["passed"])
        self.assertEqual(report["candidate"]["recall_at_5"], 0.0)
        self.assertEqual(report["queries"][0]["relevant"], ["correct"])
        before = (self.store.status(), self.store.history())
        self.assert_error_code("quality_gate_failed", self.store.promote, report["report_id"], 1)
        self.assertEqual((self.store.status(), self.store.history()), before)

    def test_promotion_to_already_active_version_cannot_transition(self):
        active = self.start()
        report = self.store.evaluate(active)
        self.assertTrue(report["passed"])
        self.assert_error_code("conflict", self.store.promote, report["report_id"], 1)
        self.assertEqual(len(self.store.history()["events"]), 1)

    def test_first_promotion_cannot_rollback_into_empty_state(self):
        active = self.start()
        self.assert_error_code("conflict", self.store.rollback, 1)
        self.assertEqual(self.store.status()["active_id"], active)
        self.assertEqual(len(self.store.history()["events"]), 1)

    def test_stale_generation_and_stale_baseline_are_rejected_after_aba(self):
        active = self.start()
        promote_b = self.report("candidate-b")
        promote_c = self.report("candidate-c")
        self.store.promote(promote_b["report_id"], 1)
        self.assert_error_code("conflict", self.store.rollback, 1)
        self.assert_error_code("conflict", self.store.promote, promote_c["report_id"], 1)

        self.store.rollback(2)
        self.assertEqual(self.store.status()["generation"], 3)
        self.assertEqual(self.store.status()["active_id"], active)
        self.assert_error_code("conflict", self.store.promote, promote_c["report_id"], 3)
        self.assertEqual(len(self.store.history()["events"]), 3)

    def test_competing_writers_can_commit_only_one_transition_from_same_generation(self):
        self.start()
        reports = [self.report("candidate-b"), self.report("candidate-c")]
        start = Barrier(len(reports))

        def attempt(report):
            store = Store(self.state)
            start.wait(timeout=5)
            try:
                return store.promote(report["report_id"], 1)
            except IndexGateError as error:
                return error.code

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, reports))
        winners = [result for result in results if isinstance(result, dict)]
        self.assertEqual(len(winners), 1)
        self.assertIn("conflict", results)
        self.assertEqual(self.store.status()["generation"], 2)
        self.assertEqual(self.store.history()["events"][-1], winners[0])
        self.assertEqual(len(self.store.history()["events"]), 2)

    def test_reopened_store_recovers_rank_order_on_rollback_and_can_undo_it(self):
        self.start()
        before = self.store.search("signal")
        release = self.report("candidate")
        self.store.promote(release["report_id"], 1)
        reopened = Store(self.state)
        self.assertNotEqual(reopened.search("signal")["results"], before["results"])
        undone = reopened.rollback(2)
        restored = Store(self.state).search("signal")
        self.assertEqual(restored, {**before, "generation": 3})
        self.assertIsNone(undone["report_id"])
        self.assertEqual(reopened.history()["events"][-1], undone)
        self.assertEqual(reopened.rollback(3)["to_id"], release["candidate_id"])

    def test_artifact_checksum_failure_prevents_promotion_and_rebuild(self):
        self.start()
        report = self.report("candidate")
        path = self.artifact(report["candidate_id"])
        corrupted = path.read_bytes() + b"damage"
        path.write_bytes(corrupted)
        before = (self.store.status(), self.store.history())
        self.assert_error_code("integrity_error", self.store.promote, report["report_id"], 1)
        self.assert_error_code("integrity_error", self.store.build, self.corpus("candidate"))
        self.assertEqual(path.read_bytes(), corrupted)
        self.assertEqual((self.store.status(), self.store.history()), before)

    def test_active_checksum_failure_is_reported_by_search_and_readiness(self):
        active = self.start()
        self.artifact(active).unlink()
        self.assert_error_code("integrity_error", self.store.ready)
        self.assert_error_code("integrity_error", self.store.search, "signal")
        self.assertEqual(self.store.status()["active_id"], active)

    def test_rollback_checksum_failure_keeps_current_release(self):
        baseline = self.start()
        report = self.report("candidate")
        self.store.promote(report["report_id"], 1)
        self.artifact(baseline).unlink()
        before = (self.store.status(), self.store.history())
        self.assert_error_code("integrity_error", self.store.rollback, 2)
        self.assertEqual((self.store.status(), self.store.history()), before)

    def test_report_payload_tampering_is_detected(self):
        self.start()
        report = self.report("candidate")
        self.execute_registry("UPDATE reports SET payload = '{}' WHERE report_id = ?",
                              (report["report_id"],))
        before = (self.store.status(), self.store.history())
        self.assert_error_code("integrity_error", self.store.promote, report["report_id"], 1)
        self.assertEqual((self.store.status(), self.store.history()), before)

    def test_event_write_failure_also_rolls_back_active_pointer(self):
        self.start()
        report = self.report("candidate")
        self.execute_registry(
            "CREATE TRIGGER fail_audit BEFORE INSERT ON events "
            "BEGIN SELECT RAISE(ABORT, 'injected failure'); END"
        )
        before = (self.store.status(), self.store.history())
        self.assert_error_code("storage_error", self.store.promote, report["report_id"], 1)
        self.assertEqual((self.store.status(), self.store.history()), before)
        self.execute_registry("DROP TRIGGER fail_audit")
        self.assertEqual(self.store.promote(report["report_id"], 1)["generation"], 2)

    def test_bad_generation_query_k_and_unknown_ids_are_classified(self):
        self.start()
        self.assert_error_code("invalid_input", self.store.rollback, -1)
        self.assert_error_code("invalid_input", self.store.search, " ")
        self.assert_error_code("invalid_input", self.store.search, "signal", 0)
        self.assert_error_code("not_found", self.store.evaluate, "missing")
        self.assert_error_code("not_found", self.store.promote, "missing", 1)
        self.assertEqual(len(self.store.search("signal", 2**80)["results"]), 2)
