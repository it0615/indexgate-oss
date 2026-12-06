import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class BenchmarkScaleTests(unittest.TestCase):
    def test_scale_option_measures_larger_artifacts_with_the_same_suite(self):
        with tempfile.TemporaryDirectory() as directory:
            run = subprocess.run(
                [sys.executable, str(ROOT / "scripts/benchmark.py"), "--repeats", "1", "--scale"],
                cwd=directory,
                capture_output=True,
                text=True,
                timeout=60,
            )
        self.assertEqual(run.returncode, 0, run.stderr)
        report = json.loads(run.stdout)
        sites = report["scaling"]["collections"]
        self.assertEqual([site["document_count"] for site in sites], [40, 1000, 10000])
        sizes = [site["artifact_bytes"] for site in sites]
        self.assertLess(sizes[0], sizes[1])
        self.assertLess(sizes[1], sizes[2])
        for site in sites:
            self.assertEqual(site["suite_id"], report["quality"]["baseline"]["suite_id"])
            self.assertEqual(site["search"]["sample_count"], 36)
            self.assertGreaterEqual(site["search"]["p95_ms"], site["search"]["p50_ms"])


if __name__ == "__main__":
    unittest.main()
