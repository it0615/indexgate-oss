import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from wsgiref.util import setup_testing_defaults
from wsgiref.validate import validator


class InterfaceTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = self.root / "state"
        self.suite = self.write_jsonl(
            "queries.jsonl", {"id": "q1", "query": "점검 checklist", "relevant": ["a"]}
        )
        self.corpus = self.write_jsonl(
            "corpus.jsonl", {"id": "a", "title": "점검 checklist", "text": "Inspect the latch"}
        )

    def write_jsonl(self, name, row):
        path = self.root / name
        path.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
        return path

    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "indexgate", "--state", str(self.state), *map(str, args)],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

    def cli(self, *args):
        result = self.run_cli(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        return json.loads(result.stdout)

    def cli_error(self, code, *args):
        result = self.run_cli(*args)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertTrue(result.stderr.startswith("{"), result.stderr)
        self.assertEqual(json.loads(result.stderr)["error"]["code"], code)

    def activate(self):
        self.cli("init", "--suite", self.suite)
        baseline = self.cli("build", "--corpus", self.corpus)["content_id"]
        report = self.cli("evaluate", "--candidate", baseline)
        self.assertTrue(report["passed"])
        result = self.cli("promote", "--report", report["report_id"], "--expect-generation", 0)
        self.assertEqual(result["active_id"], baseline)
        return baseline

    def request(self, path, query="", method="GET"):
        try:
            from indexgate.http import create_app
            from indexgate.store import Store
        except ModuleNotFoundError as error:
            self.fail(str(error))

        env = {}
        setup_testing_defaults(env)
        env.update(PATH_INFO=path, QUERY_STRING=query, REQUEST_METHOD=method)
        response = []

        def start_response(status, headers, exc_info=None):
            response.extend((int(status.split()[0]), dict(headers)))

        app_response = validator(create_app(Store(self.state)))(env, start_response)
        try:
            body = b"".join(app_response)
        finally:
            app_response.close()
        status, headers = response
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertEqual(int(headers["Content-Length"]), len(body))
        return status, headers, json.loads(body)

    def test_cli_invalid_argument_and_initialization_errors_are_json(self):
        self.cli_error("invalid_input", "search", "--query", "checklist", "--k", "a")
        self.cli_error("not_initialized", "status")
        self.assertFalse(self.state.exists())

    def test_cli_failed_quality_evaluation_is_successful_but_promotion_is_rejected(self):
        baseline = self.activate()
        regressed = self.write_jsonl(
            "regressed.jsonl", {"id": "b", "title": "Unrelated page", "text": "Contact details"}
        )
        candidate = self.cli("build", "--corpus", regressed)["content_id"]
        report = self.cli("evaluate", "--candidate", candidate)
        self.assertFalse(report["passed"])
        self.cli_error(
            "quality_gate_failed", "promote", "--report", report["report_id"], "--expect-generation", 1
        )
        self.assertEqual(self.cli("status")["active_id"], baseline)
        self.assertEqual(self.cli("status")["generation"], 1)

    def test_http_liveness_and_readiness_follow_activation(self):
        self.assertEqual(self.request("/healthz")[0], 200)
        self.assertEqual(self.request("/readyz")[0], 503)
        self.assertEqual(self.request("/v1/search", "q=checklist")[0], 503)
        self.assertFalse(self.state.exists())
        initialized = self.cli("init", "--suite", self.suite)
        self.assertEqual((initialized["active_id"], initialized["generation"]), (None, 0))
        self.assertEqual(self.request("/readyz")[0], 503)
        baseline = self.activate()
        status, _, data = self.request("/readyz")
        self.assertEqual(status, 200)
        self.assertEqual((data["active_id"], data["generation"]), (baseline, 1))

    def test_http_search_uses_the_same_active_snapshot_as_cli(self):
        baseline = self.activate()
        status, _, data = self.request("/v1/search", "q=%EC%A0%90%EA%B2%80+checklist&k=1")
        self.assertEqual(status, 200)
        self.assertEqual(data, self.cli("search", "--query", "점검 checklist", "--k", 1))
        self.assertEqual((data["active_id"], data["generation"]), (baseline, 1))
        self.assertEqual([row["doc_id"] for row in data["results"]], ["a"])

    def test_http_rejects_invalid_queries(self):
        for query in (
            "", "q=+", "q=a&q=b", "q=a&k=", "q=a&k=no", "q=a&k=-1",
            "q=a&k=0", "q=a&k=1&k=2", "q=%FF", "q=%XX", "q=a&x=1",
        ):
            with self.subTest(query=query):
                status, _, data = self.request("/v1/search", query)
                self.assertEqual(status, 400)
                self.assertEqual(data["error"]["code"], "invalid_input")

    def test_http_has_no_write_routes(self):
        self.assertEqual(self.request("/v1/promote", method="POST")[0], 404)
        status, headers, _ = self.request("/v1/search", "q=checklist", method="POST")
        self.assertEqual(status, 405)
        self.assertEqual(headers["Allow"], "GET")
        self.assertFalse(self.state.exists())

    def test_http_corrupt_active_artifact_is_unavailable_without_path_disclosure(self):
        baseline = self.activate()
        with (self.state / "artifacts" / f"{baseline}.sqlite").open("ab") as artifact:
            artifact.write(b"damaged bytes")
        for route, query in (("/readyz", ""), ("/v1/search", "q=checklist")):
            with self.subTest(route=route):
                status, _, data = self.request(route, query)
                self.assertEqual(status, 503)
                self.assertEqual(data["error"]["code"], "integrity_error")
                self.assertNotIn(str(self.state), json.dumps(data))
        self.assertEqual(self.request("/healthz")[0], 200)
