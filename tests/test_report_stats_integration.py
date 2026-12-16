import importlib.util
import json
import pathlib
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO


ROOT = pathlib.Path(__file__).resolve().parents[1]


def load(name, relative):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


report_stats = load("report_stats_integration", "scripts/report_stats.py")
keepalive = load(
    "openhands_keepalive_integration", "scripts/openhands-keepalive.py"
)


class ReportStatsIntegrationTests(unittest.TestCase):
    def test_fail_on_attention_reads_a_confirmation_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(pathlib.Path(tmp) / "report.json")
            keepalive.write_json_report(
                [("acme/repo", "conversation-id", "confirmation")],
                path,
            )
            output = StringIO()
            with redirect_stdout(output):
                code = report_stats.main([path, "--fail-on-attention"])
        self.assertEqual(code, 1)
        self.assertIn("needs-human: 1", output.getvalue())
        self.assertIn("attention:", output.getvalue())

    def test_reads_a_report_written_by_the_keepalive_script(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(pathlib.Path(tmp) / "report.json")
            keepalive.write_json_report(
                [("acme/repo", "conversation-id", "nudged")],
                path,
                dry_run=False,
                discovery_complete=True,
                run_budget=780,
                repository_budget=180,
                durations={"acme/repo": 12.5},
            )
            output = StringIO()
            with redirect_stdout(output):
                code = report_stats.main([path, "--json"])
        self.assertEqual(code, 0)
        data = json.loads(output.getvalue())
        self.assertEqual(data["timed"], 1)
        self.assertEqual(data["p95_seconds"], 12.5)
        self.assertTrue(data["discovery_complete"])
        self.assertFalse(data["dry_run"])
        self.assertEqual(data["budget"]["repository_seconds"], 180)


if __name__ == "__main__":
    unittest.main()
