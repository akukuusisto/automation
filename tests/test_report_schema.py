"""Validate the keepalive report against its machine-readable schema."""

import importlib.util
import json
import pathlib
import tempfile
import unittest

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "openhands-keepalive.py"
SCHEMA = pathlib.Path(__file__).resolve().parents[1] / "docs" / "keepalive-report.schema.json"
SPEC = importlib.util.spec_from_file_location("openhands_keepalive_schema", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class ReportSchemaTests(unittest.TestCase):
    def setUp(self):
        self.schema = json.loads(SCHEMA.read_text(encoding="utf-8"))

    def _assert_matches(self, value, schema, path="$"):
        if "const" in schema:
            self.assertEqual(value, schema["const"], path)
        if "enum" in schema:
            self.assertIn(value, schema["enum"], path)

        expected = schema.get("type")
        if expected is not None:
            names = expected if isinstance(expected, list) else [expected]
            self.assertTrue(
                any(self._matches_type(value, name) for name in names),
                f"{path}: {value!r} is not {names}",
            )

        if "minimum" in schema and isinstance(value, (int, float)) and not isinstance(value, bool):
            self.assertGreaterEqual(value, schema["minimum"], path)

        if isinstance(value, dict):
            for key in schema.get("required", []):
                self.assertIn(key, value, f"{path}: missing {key}")
            properties = schema.get("properties", {})
            for key, child in properties.items():
                if key in value:
                    self._assert_matches(value[key], child, f"{path}.{key}")
            additional = schema.get("additionalProperties", True)
            if additional is False:
                extras = set(value) - set(properties)
                self.assertFalse(extras, f"{path}: unexpected {sorted(extras)}")
            elif isinstance(additional, dict):
                for key, child_value in value.items():
                    if key not in properties:
                        self._assert_matches(
                            child_value, additional, f"{path}.{key}"
                        )

        if isinstance(value, list) and "items" in schema:
            for index, item in enumerate(value):
                self._assert_matches(item, schema["items"], f"{path}[{index}]")

    @staticmethod
    def _matches_type(value, name):
        if name == "null":
            return value is None
        if name == "boolean":
            return isinstance(value, bool)
        if name == "integer":
            return isinstance(value, int) and not isinstance(value, bool)
        if name == "number":
            return isinstance(value, (int, float)) and not isinstance(value, bool)
        if name == "string":
            return isinstance(value, str)
        if name == "array":
            return isinstance(value, list)
        if name == "object":
            return isinstance(value, dict)
        return False

    def _write(self, results, **kwargs):
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = pathlib.Path(tmp_dir) / "report.json"
            self.assertIsNone(MODULE.write_json_report(results, str(path), **kwargs))
            return json.loads(path.read_text(encoding="utf-8"))

    def test_schema_is_version_one(self):
        self.assertEqual(self.schema["properties"]["schema_version"]["const"], 1)

    def test_writer_output_matches_schema(self):
        saved = MODULE.API_CALLS
        MODULE.API_CALLS = 5
        try:
            payload = self._write(
                [
                    ("org/alpha", "conversation-1", "nudged"),
                    ("org/beta", "conversation-2", "idle-wait"),
                ],
                durations={"org/alpha": 1.5},
                api_calls={"org/alpha": 2, "org/beta": 0},
                discovery_complete=True,
                excluded_repositories=1,
                excluded_probes=2,
            )
        finally:
            MODULE.API_CALLS = saved

        self.assertEqual(payload["api_calls_unattributed"], 3)
        self._assert_matches(payload, self.schema)

    def test_report_without_per_row_counts_matches_schema(self):
        payload = self._write(
            [("org/alpha", "conversation-1", "nudged")],
            durations=None,
            api_calls=None,
            discovery_complete=None,
        )
        self.assertIsNone(payload["api_calls_unattributed"])
        self._assert_matches(payload, self.schema)

    def test_empty_report_matches_schema(self):
        payload = self._write([], api_calls={})
        self.assertEqual(payload["summary"]["status"], "empty")
        self._assert_matches(payload, self.schema)


if __name__ == "__main__":
    unittest.main()
