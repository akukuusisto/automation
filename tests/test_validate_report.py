import importlib.util
import json
import os
import pathlib
import tempfile
import unittest
from contextlib import redirect_stderr
from io import StringIO

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "validate_report.py"
SPEC = importlib.util.spec_from_file_location("validate_report", SCRIPT)
validate_report = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(validate_report)


class ValidateReportTests(unittest.TestCase):
    def payload(self):
        return {
            "schema_version": 1,
            "results": [{"repository": "repo#1"}],
            "generated_at": "2026-01-01T00:00:00+00:00",
            "dry_run": False,
        }

    def run_main(self, payload):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "report.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            error = StringIO()
            with redirect_stderr(error):
                code = validate_report.main([path])
        return code, error.getvalue()

    def test_promotable_report_is_accepted(self):
        code, error = self.run_main(self.payload())
        self.assertEqual(code, 0)
        self.assertEqual(error, "")

    def test_dry_run_is_rejected(self):
        payload = self.payload()
        payload["dry_run"] = True
        code, error = self.run_main(payload)
        self.assertEqual(code, 1)
        self.assertIn("dry run", error)

    def test_unsupported_schema_is_rejected(self):
        for version in (2, True, "1", None):
            with self.subTest(version=version):
                payload = self.payload()
                payload["schema_version"] = version
                code, error = self.run_main(payload)
                self.assertEqual(code, 1)
                self.assertIn("unsupported schema_version", error)

    def test_missing_results_is_rejected(self):
        payload = self.payload()
        del payload["results"]
        code, error = self.run_main(payload)
        self.assertEqual(code, 1)
        self.assertIn("missing results list", error)

    def test_invalid_generated_at_is_rejected(self):
        for value in (None, "", "not-a-time", "2026-01-01T00:00:00"):
            with self.subTest(value=value):
                payload = self.payload()
                payload["generated_at"] = value
                code, error = self.run_main(payload)
                self.assertEqual(code, 1)
                self.assertIn("invalid generated_at", error)

    def test_non_object_result_is_rejected(self):
        payload = self.payload()
        payload["results"] = [1]
        code, error = self.run_main(payload)
        self.assertEqual(code, 1)
        self.assertIn("unusable report", error)

    def test_non_object_summary_is_rejected(self):
        payload = self.payload()
        payload["summary"] = []
        code, error = self.run_main(payload)
        self.assertEqual(code, 1)
        self.assertIn("unusable report", error)

    def test_non_boolean_dry_run_is_rejected(self):
        payload = self.payload()
        payload["dry_run"] = 1
        code, error = self.run_main(payload)
        self.assertEqual(code, 1)
        self.assertIn("invalid dry_run", error)

    def test_missing_dry_run_is_accepted(self):
        payload = self.payload()
        del payload["dry_run"]
        code, error = self.run_main(payload)
        self.assertEqual(code, 0)
        self.assertEqual(error, "")

    def test_unreadable_json_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "report.json")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("{")
            error = StringIO()
            with redirect_stderr(error):
                code = validate_report.main([path])
        self.assertEqual(code, 1)
        self.assertIn("JSONDecodeError", error.getvalue())

    def test_non_object_report_is_rejected(self):
        code, error = self.run_main([])
        self.assertEqual(code, 1)
        self.assertIn("not a JSON object", error)


if __name__ == "__main__":
    unittest.main()
