import importlib.util
import json
import os
import pathlib
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "report_stats.py"
SPEC = importlib.util.spec_from_file_location("report_stats", SCRIPT)
report_stats = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(report_stats)


class ReportStatsTests(unittest.TestCase):
    def payload(self, durations):
        return {
            "schema_version": 1,
            "summary": {"status": "ok"},
            "budget": {"run_seconds": 780, "repository_seconds": 180},
            "discovery_complete": True,
            "dry_run": False,
            "generated_at": "2026-01-01T00:00:00+00:00",
            "results": [
                {
                    "repository": f"repo#{index}",
                    "outcome": "nudged",
                    "needs_human": False,
                    "duration_seconds": duration,
                }
                for index, duration in enumerate(durations, start=1)
            ],
        }

    def test_rows_are_absent_by_default(self):
        summary = report_stats.summarize(self.payload([1.0]))
        self.assertNotIn("rows", summary)

    def test_rows_include_every_row_sorted_by_duration(self):
        payload = self.payload([1.0, None, 3.0])
        payload["results"][2]["api_calls"] = 4
        summary = report_stats.summarize(payload, include_rows=True)
        self.assertEqual(
            [row["repository"] for row in summary["rows"]],
            ["repo#3", "repo#1", "repo#2"],
        )
        self.assertEqual(summary["rows"][0]["api_calls"], 4)
        self.assertIsNone(summary["rows"][2]["duration_seconds"])

    def test_rows_are_available_from_the_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "report.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(self.payload([1.0, 2.0]), fh)
            output = StringIO()
            with redirect_stdout(output):
                code = report_stats.main([path, "--json", "--rows"])
        self.assertEqual(code, 0)
        data = json.loads(output.getvalue())
        self.assertEqual(len(data["rows"]), 2)

    def test_rows_text_shows_flags(self):
        payload = self.payload([1.0])
        payload["results"][0]["needs_human"] = True
        payload["results"][0]["at_risk"] = True
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "report.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            output = StringIO()
            with redirect_stdout(output):
                code = report_stats.main([path, "--rows"])
        self.assertEqual(code, 0)
        text = output.getvalue()
        self.assertIn("repo#1", text)
        self.assertIn("[at-risk,needs-human]", text)

    def test_rows_follow_the_attention_section(self):
        payload = self.payload([1.0])
        payload["results"][0]["needs_human"] = True
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "report.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            output = StringIO()
            with redirect_stdout(output):
                code = report_stats.main([path, "--rows"])
        self.assertEqual(code, 0)
        text = output.getvalue()
        self.assertLess(text.index("attention:"), text.index("rows:"))

    def test_null_budget_values_render_as_dash(self):
        payload = self.payload([1.0])
        payload["budget"]["run_seconds"] = None
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "report.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            output = StringIO()
            with redirect_stdout(output):
                code = report_stats.main([path])
        self.assertEqual(code, 0)
        self.assertIn("run=-", output.getvalue())
        self.assertNotIn("Nones", output.getvalue())

    def test_outcomes_are_counted(self):
        payload = self.payload([1.0, 2.0, 3.0])
        payload["results"][0]["outcome"] = "created"
        payload["results"][1]["outcome"] = "budget-exhausted"
        payload["results"][2]["outcome"] = "created"
        summary = report_stats.summarize(payload)
        self.assertEqual(
            summary["outcomes"], {"created": 2, "budget-exhausted": 1}
        )

    def test_missing_outcome_is_counted_as_unknown(self):
        payload = self.payload([1.0])
        payload["results"][0]["outcome"] = None
        summary = report_stats.summarize(payload)
        self.assertEqual(summary["outcomes"], {"unknown": 1})

    def test_outcomes_are_printed(self):
        payload = self.payload([1.0])
        payload["results"][0]["outcome"] = "created"
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "report.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            output = StringIO()
            with redirect_stdout(output):
                code = report_stats.main([path])
        self.assertEqual(code, 0)
        text = output.getvalue()
        self.assertIn("outcomes:", text)
        self.assertIn("  created: 1", text)

    def test_compare_summaries_reports_deltas(self):
        first = self.payload([1.0])
        second = self.payload([1.0, 2.0])
        second["summary"]["status"] = "at-risk"
        second["results"][0]["at_risk"] = True
        second["results"][1]["needs_human"] = True
        second["results"][0]["outcome"] = "created"
        second["results"][1]["outcome"] = "created"
        comparison = report_stats.compare_summaries(
            report_stats.summarize(first), report_stats.summarize(second)
        )
        self.assertEqual(
            comparison["status"], {"baseline": "ok", "current": "at-risk"}
        )
        self.assertEqual(comparison["counts"]["repositories"]["delta"], 1)
        self.assertEqual(comparison["counts"]["at_risk"]["delta"], 1)
        self.assertEqual(comparison["counts"]["needs_human"]["delta"], 1)
        self.assertEqual(comparison["outcomes"]["created"]["delta"], 2)
        self.assertEqual(comparison["outcomes"]["nudged"]["delta"], -1)
        self.assertEqual(comparison["regressions"], ["at_risk", "needs_human"])

    def test_compare_prints_a_delta(self):
        first = self.payload([1.0])
        second = self.payload([1.0, 2.0])
        second["summary"]["status"] = "at-risk"
        second["results"][0]["at_risk"] = True
        with tempfile.TemporaryDirectory() as tmp:
            first_path = os.path.join(tmp, "first.json")
            second_path = os.path.join(tmp, "second.json")
            with open(first_path, "w", encoding="utf-8") as fh:
                json.dump(first, fh)
            with open(second_path, "w", encoding="utf-8") as fh:
                json.dump(second, fh)
            output = StringIO()
            with redirect_stdout(output):
                code = report_stats.main([first_path, second_path, "--compare"])
        self.assertEqual(code, 0)
        text = output.getvalue()
        self.assertIn("comparison (first -> last):", text)
        self.assertIn("baseline generated: 2026-01-01T00:00:00+00:00", text)
        self.assertIn(
            "note: repository count changed; labels may shift between reports", text
        )
        self.assertIn("at-risk: 0 -> 1 (+1)", text)
        self.assertIn("regressions: at-risk", text)

    def test_fail_on_regression_exits_one(self):
        first = self.payload([1.0])
        second = self.payload([1.0, 2.0])
        second["results"][0]["at_risk"] = True
        with tempfile.TemporaryDirectory() as tmp:
            first_path = os.path.join(tmp, "first.json")
            second_path = os.path.join(tmp, "second.json")
            with open(first_path, "w", encoding="utf-8") as fh:
                json.dump(first, fh)
            with open(second_path, "w", encoding="utf-8") as fh:
                json.dump(second, fh)
            output = StringIO()
            with redirect_stdout(output):
                code = report_stats.main(
                    [first_path, second_path, "--compare", "--fail-on-regression"]
                )
        self.assertEqual(code, 1)

    def test_fail_on_regression_passes_without_a_rise(self):
        first = self.payload([1.0])
        second = self.payload([1.0, 2.0])
        with tempfile.TemporaryDirectory() as tmp:
            first_path = os.path.join(tmp, "first.json")
            second_path = os.path.join(tmp, "second.json")
            with open(first_path, "w", encoding="utf-8") as fh:
                json.dump(first, fh)
            with open(second_path, "w", encoding="utf-8") as fh:
                json.dump(second, fh)
            output = StringIO()
            with redirect_stdout(output):
                code = report_stats.main(
                    [first_path, second_path, "--compare", "--fail-on-regression"]
                )
        self.assertEqual(code, 0)

    def test_compare_omits_the_note_when_counts_match(self):
        first = self.payload([1.0])
        second = self.payload([2.0])
        with tempfile.TemporaryDirectory() as tmp:
            first_path = os.path.join(tmp, "first.json")
            second_path = os.path.join(tmp, "second.json")
            with open(first_path, "w", encoding="utf-8") as fh:
                json.dump(first, fh)
            with open(second_path, "w", encoding="utf-8") as fh:
                json.dump(second, fh)
            output = StringIO()
            with redirect_stdout(output):
                code = report_stats.main([first_path, second_path, "--compare"])
        self.assertEqual(code, 0)
        self.assertNotIn("repository count changed", output.getvalue())

    def test_compare_reports_a_discovery_change(self):
        first = self.payload([1.0])
        second = self.payload([1.0])
        second["discovery_complete"] = False
        with tempfile.TemporaryDirectory() as tmp:
            first_path = os.path.join(tmp, "first.json")
            second_path = os.path.join(tmp, "second.json")
            with open(first_path, "w", encoding="utf-8") as fh:
                json.dump(first, fh)
            with open(second_path, "w", encoding="utf-8") as fh:
                json.dump(second, fh)
            output = StringIO()
            with redirect_stdout(output):
                code = report_stats.main([first_path, second_path, "--compare"])
        self.assertEqual(code, 0)
        self.assertIn("discovery-complete: true -> false", output.getvalue())

    def test_compare_reports_a_dry_run_change(self):
        first = self.payload([1.0])
        second = self.payload([1.0])
        second["dry_run"] = True
        with tempfile.TemporaryDirectory() as tmp:
            first_path = os.path.join(tmp, "first.json")
            second_path = os.path.join(tmp, "second.json")
            with open(first_path, "w", encoding="utf-8") as fh:
                json.dump(first, fh)
            with open(second_path, "w", encoding="utf-8") as fh:
                json.dump(second, fh)
            output = StringIO()
            with redirect_stdout(output):
                code = report_stats.main([first_path, second_path, "--compare"])
        self.assertEqual(code, 0)
        self.assertIn("dry-run: false -> true", output.getvalue())

    def test_compare_reports_budget_changes(self):
        first = self.payload([1.0])
        second = self.payload([1.0])
        second["budget"] = {"run_seconds": 600, "repository_seconds": 120}
        with tempfile.TemporaryDirectory() as tmp:
            first_path = os.path.join(tmp, "first.json")
            second_path = os.path.join(tmp, "second.json")
            with open(first_path, "w", encoding="utf-8") as fh:
                json.dump(first, fh)
            with open(second_path, "w", encoding="utf-8") as fh:
                json.dump(second, fh)
            output = StringIO()
            with redirect_stdout(output):
                code = report_stats.main([first_path, second_path, "--compare"])
        self.assertEqual(code, 0)
        text = output.getvalue()
        self.assertIn("budget: run 780s/repo 180s -> run 600s/repo 120s", text)
        self.assertIn("budget changed", text)
        with tempfile.TemporaryDirectory() as tmp:
            first_path = os.path.join(tmp, "first.json")
            second_path = os.path.join(tmp, "second.json")
            with open(first_path, "w", encoding="utf-8") as fh:
                json.dump(first, fh)
            with open(second_path, "w", encoding="utf-8") as fh:
                json.dump(second, fh)
            output = StringIO()
            with redirect_stdout(output):
                code = report_stats.main(
                    [first_path, second_path, "--compare", "--json"]
                )
        self.assertEqual(code, 0)
        data = json.loads(output.getvalue())
        self.assertTrue(data["comparison"]["budget"]["changed"])
        self.assertEqual(
            data["comparison"]["budget"]["baseline"],
            {"run_seconds": 780, "repository_seconds": 180},
        )
        self.assertEqual(
            data["comparison"]["budget"]["current"],
            {"run_seconds": 600, "repository_seconds": 120},
        )

    def test_compare_reports_unattributed_api_calls(self):
        first = self.payload([1.0])
        second = self.payload([1.0])
        first["api_calls_unattributed"] = 1
        second["api_calls_unattributed"] = 3
        with tempfile.TemporaryDirectory() as tmp:
            first_path = os.path.join(tmp, "first.json")
            second_path = os.path.join(tmp, "second.json")
            with open(first_path, "w", encoding="utf-8") as fh:
                json.dump(first, fh)
            with open(second_path, "w", encoding="utf-8") as fh:
                json.dump(second, fh)
            output = StringIO()
            with redirect_stdout(output):
                code = report_stats.main([first_path, second_path, "--compare"])
        self.assertEqual(code, 0)
        self.assertIn("api-calls-unattributed: 1 -> 3 (+2)", output.getvalue())

    def test_compare_requires_two_reports(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "report.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(self.payload([1.0]), fh)
            with redirect_stderr(StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    report_stats.main([path, "--compare"])
        self.assertEqual(raised.exception.code, 2)

    def test_fail_on_regression_help_mentions_baseline(self):
        output = StringIO()
        with redirect_stdout(output):
            with self.assertRaises(SystemExit) as raised:
                report_stats.main(["--help"])
        self.assertEqual(raised.exception.code, 0)
        help_text = " ".join(output.getvalue().split())
        self.assertIn("requires --compare or --baseline", help_text)

    def test_fail_on_regression_requires_a_comparison(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "report.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(self.payload([1.0]), fh)
            with redirect_stderr(StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    report_stats.main([path, "--fail-on-regression"])
        self.assertEqual(raised.exception.code, 2)

    def test_baseline_keeps_the_current_summary(self):
        baseline = self.payload([1.0])
        current = self.payload([1.0, 2.0])
        current["results"][0]["at_risk"] = True
        with tempfile.TemporaryDirectory() as tmp:
            baseline_path = os.path.join(tmp, "baseline.json")
            current_path = os.path.join(tmp, "current.json")
            with open(baseline_path, "w", encoding="utf-8") as fh:
                json.dump(baseline, fh)
            with open(current_path, "w", encoding="utf-8") as fh:
                json.dump(current, fh)
            output = StringIO()
            with redirect_stdout(output):
                code = report_stats.main(
                    [current_path, "--baseline", baseline_path]
                )
        self.assertEqual(code, 0)
        text = output.getvalue()
        self.assertIn("reports: 1", text)
        self.assertIn("repositories: 2", text)
        self.assertIn("comparison (baseline -> current):", text)
        self.assertIn("baseline generated: 2026-01-01T00:00:00+00:00", text)
        self.assertIn("at-risk: 0 -> 1 (+1)", text)

    def test_baseline_is_available_in_json(self):
        baseline = self.payload([1.0])
        current = self.payload([1.0, 2.0])
        current["results"][0]["at_risk"] = True
        with tempfile.TemporaryDirectory() as tmp:
            baseline_path = os.path.join(tmp, "baseline.json")
            current_path = os.path.join(tmp, "current.json")
            with open(baseline_path, "w", encoding="utf-8") as fh:
                json.dump(baseline, fh)
            with open(current_path, "w", encoding="utf-8") as fh:
                json.dump(current, fh)
            output = StringIO()
            with redirect_stdout(output):
                code = report_stats.main(
                    [current_path, "--baseline", baseline_path, "--json"]
                )
        self.assertEqual(code, 0)
        data = json.loads(output.getvalue())
        self.assertEqual(data["reports"], 1)
        self.assertEqual(data["comparison"]["counts"]["repositories"]["delta"], 1)
        self.assertEqual(
            data["comparison"]["generated_at"]["baseline"]["last"],
            "2026-01-01T00:00:00+00:00",
        )
        self.assertTrue(data["comparison"]["repository_count_changed"])
        self.assertEqual(
            data["comparison"]["discovery_complete"],
            {"baseline": True, "current": True},
        )
        self.assertEqual(
            data["comparison"]["dry_run"], {"baseline": False, "current": False}
        )
        self.assertEqual(
            data["comparison"]["counts"]["api_calls_unattributed"],
            {"baseline": None, "current": None, "delta": None},
        )
        self.assertEqual(
            data["comparison"]["budget"]["changed"], False
        )

    def test_fail_on_regression_with_baseline_exits_one(self):
        baseline = self.payload([1.0])
        current = self.payload([1.0, 2.0])
        current["results"][0]["at_risk"] = True
        with tempfile.TemporaryDirectory() as tmp:
            baseline_path = os.path.join(tmp, "baseline.json")
            current_path = os.path.join(tmp, "current.json")
            with open(baseline_path, "w", encoding="utf-8") as fh:
                json.dump(baseline, fh)
            with open(current_path, "w", encoding="utf-8") as fh:
                json.dump(current, fh)
            output = StringIO()
            with redirect_stdout(output):
                code = report_stats.main(
                    [
                        current_path,
                        "--baseline",
                        baseline_path,
                        "--fail-on-regression",
                    ]
                )
        self.assertEqual(code, 1)

    def test_baseline_and_compare_are_mutually_exclusive(self):
        first = self.payload([1.0])
        second = self.payload([1.0, 2.0])
        with tempfile.TemporaryDirectory() as tmp:
            first_path = os.path.join(tmp, "first.json")
            second_path = os.path.join(tmp, "second.json")
            with open(first_path, "w", encoding="utf-8") as fh:
                json.dump(first, fh)
            with open(second_path, "w", encoding="utf-8") as fh:
                json.dump(second, fh)
            with redirect_stderr(StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    report_stats.main(
                        [
                            first_path,
                            second_path,
                            "--compare",
                            "--baseline",
                            first_path,
                        ]
                    )
        self.assertEqual(raised.exception.code, 2)

    def test_compare_is_available_in_json(self):
        first = self.payload([1.0])
        second = self.payload([1.0, 2.0])
        second["results"][0]["at_risk"] = True
        with tempfile.TemporaryDirectory() as tmp:
            first_path = os.path.join(tmp, "first.json")
            second_path = os.path.join(tmp, "second.json")
            with open(first_path, "w", encoding="utf-8") as fh:
                json.dump(first, fh)
            with open(second_path, "w", encoding="utf-8") as fh:
                json.dump(second, fh)
            output = StringIO()
            with redirect_stdout(output):
                code = report_stats.main(
                    [first_path, second_path, "--compare", "--json"]
                )
        self.assertEqual(code, 0)
        data = json.loads(output.getvalue())
        self.assertEqual(data["comparison"]["counts"]["at_risk"]["delta"], 1)

    def test_api_calls_are_summed(self):
        first = self.payload([1.0])
        second = self.payload([2.0])
        first["api_calls"] = 10
        second["api_calls"] = 5
        summary = report_stats.summarize_many([first, second])
        self.assertEqual(summary["api_calls"], 15)

    def test_top_api_calls_are_sorted(self):
        payload = self.payload([1.0, 2.0])
        payload["results"][0]["api_calls"] = 3
        payload["results"][1]["api_calls"] = 9
        summary = report_stats.summarize(payload, api_limit=1)
        self.assertEqual(len(summary["top_api_calls"]), 1)
        self.assertEqual(summary["top_api_calls"][0]["repository"], "repo#2")
        self.assertEqual(summary["top_api_calls"][0]["api_calls"], 9)

    def test_top_api_limit_is_applied_by_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "report.json")
            payload = self.payload([1.0, 2.0])
            payload["results"][0]["api_calls"] = 3
            payload["results"][1]["api_calls"] = 9
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            output = StringIO()
            with redirect_stdout(output):
                code = report_stats.main([path, "--json", "--top-api", "1"])
        self.assertEqual(code, 0)
        data = json.loads(output.getvalue())
        self.assertEqual(len(data["top_api_calls"]), 1)
        self.assertEqual(data["top_api_calls"][0]["api_calls"], 9)

    def test_unattributed_api_calls_are_summed(self):
        first = self.payload([1.0])
        second = self.payload([2.0])
        first["api_calls_unattributed"] = 2
        second["api_calls_unattributed"] = 3
        summary = report_stats.summarize_many([first, second])
        self.assertEqual(summary["api_calls_unattributed"], 5)

    def test_missing_unattributed_api_calls_is_unknown(self):
        summary = report_stats.summarize(self.payload([1.0]))
        self.assertIsNone(summary["api_calls_unattributed"])

    def test_missing_api_calls_is_unknown(self):
        summary = report_stats.summarize(self.payload([1.0]))
        self.assertIsNone(summary["api_calls"])

    def test_non_numeric_duration_is_rejected(self):
        payload = self.payload([1.0])
        payload["results"][0]["duration_seconds"] = "1"
        with self.assertRaises(ValueError):
            report_stats.summarize(payload)

    def test_non_finite_duration_is_rejected(self):
        payload = self.payload([1.0])
        payload["results"][0]["duration_seconds"] = float("nan")
        with self.assertRaises(ValueError):
            report_stats.summarize(payload)

    def test_non_integer_api_call_count_is_rejected(self):
        payload = self.payload([1.0])
        payload["results"][0]["api_calls"] = 1.5
        with self.assertRaises(ValueError):
            report_stats.summarize(payload)

    def test_non_numeric_budget_is_rejected(self):
        payload = self.payload([1.0])
        payload["budget"]["run_seconds"] = "780"
        with self.assertRaises(ValueError):
            report_stats.summarize(payload)

    def test_negative_api_call_counts_are_rejected(self):
        for field in ("api_calls", "api_calls_unattributed"):
            payload = self.payload([1.0])
            payload[field] = -1
            with self.subTest(field=field):
                with self.assertRaises(ValueError):
                    report_stats.summarize(payload)

    def test_negative_row_api_calls_are_rejected(self):
        payload = self.payload([1.0])
        payload["results"][0]["api_calls"] = -1
        with self.assertRaises(ValueError):
            report_stats.summarize(payload)

    def test_non_boolean_flags_are_rejected(self):
        for field in ("dry_run", "discovery_complete"):
            payload = self.payload([1.0])
            payload[field] = "false"
            with self.subTest(field=field):
                with self.assertRaises(ValueError):
                    report_stats.summarize(payload)
        for field in ("at_risk", "needs_human"):
            payload = self.payload([1.0])
            payload["results"][0][field] = "true"
            with self.subTest(field=field):
                with self.assertRaises(ValueError):
                    report_stats.summarize(payload)

    def test_negative_duration_is_rejected(self):
        payload = self.payload([1.0])
        payload["results"][0]["duration_seconds"] = -1
        with self.assertRaises(ValueError):
            report_stats.summarize(payload)

    def test_negative_budget_is_rejected(self):
        for field in ("run_seconds", "repository_seconds"):
            payload = self.payload([1.0])
            payload["budget"][field] = -1
            with self.subTest(field=field):
                with self.assertRaises(ValueError):
                    report_stats.summarize(payload)

    def test_budget_exhausted_uses_final_outcome(self):
        payload = self.payload([1.0, 2.0])
        payload["results"][0]["outcome"] = "resumed->budget-exhausted"
        payload["results"][0]["final_outcome"] = "budget-exhausted"
        payload["results"][1]["outcome"] = "budget-exhausted"
        summary = report_stats.summarize(payload)
        self.assertEqual(summary["budget_exhausted"], 2)

    def test_attention_rows_include_needs_human_and_budget_exhausted(self):
        payload = self.payload([1.0, 2.0, 3.0])
        payload["results"][0]["needs_human"] = True
        payload["results"][0]["outcome"] = "waiting_for_confirmation"
        payload["results"][1]["outcome"] = "resumed->budget-exhausted"
        payload["results"][1]["final_outcome"] = "budget-exhausted"
        summary = report_stats.summarize(payload)
        self.assertEqual(
            [row["repository"] for row in summary["attention"]],
            ["repo#1", "repo#2"],
        )
        self.assertTrue(summary["attention"][0]["needs_human"])
        self.assertTrue(summary["attention"][1]["budget_exhausted"])

    def test_at_risk_rows_are_counted_and_listed(self):
        payload = self.payload([1.0])
        payload["results"][0]["at_risk"] = True
        payload["results"][0]["outcome"] = "replacement-failed"
        summary = report_stats.summarize(payload)
        self.assertEqual(summary["at_risk"], 1)
        self.assertEqual(summary["attention"][0]["repository"], "repo#1")
        self.assertTrue(summary["attention"][0]["at_risk"])

    def test_attention_rows_are_limited(self):
        payload = self.payload([1.0, 2.0, 3.0])
        for row in payload["results"]:
            row["at_risk"] = True
        summary = report_stats.summarize(payload, attention_limit=2)
        self.assertEqual(len(summary["attention"]), 2)
        self.assertEqual(summary["attention_total"], 3)

    def test_attention_limit_keeps_the_most_severe_rows(self):
        payload = self.payload([1.0, 2.0, 3.0])
        payload["results"][0]["outcome"] = "budget-exhausted"
        payload["results"][1]["needs_human"] = True
        payload["results"][2]["at_risk"] = True
        summary = report_stats.summarize(payload, attention_limit=2)
        self.assertEqual(
            [row["repository"] for row in summary["attention"]],
            ["repo#3", "repo#2"],
        )
        self.assertEqual(summary["attention_total"], 3)

    def test_attention_rows_are_printed(self):
        payload = self.payload([1.0])
        payload["results"][0]["needs_human"] = True
        payload["results"][0]["outcome"] = "waiting_for_confirmation"
        output = StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "report.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            with redirect_stdout(output):
                code = report_stats.main([path])
        self.assertEqual(code, 0)
        self.assertIn("attention:", output.getvalue())
        self.assertIn(
            "repo#1 waiting_for_confirmation (needs-human)",
            output.getvalue(),
        )
        self.assertIn("at-risk: 0", output.getvalue())

    def test_mixed_budgets_are_marked(self):
        first = self.payload([1.0])
        second = self.payload([2.0])
        second["budget"]["repository_seconds"] = 90
        summary = report_stats.summarize_many([first, second])
        self.assertEqual(summary["budget"]["run_seconds"], "mixed")
        self.assertEqual(summary["budget"]["repository_seconds"], "mixed")
        self.assertEqual(report_stats._format_budget("mixed"), "mixed")
        self.assertEqual(report_stats._format_budget(90), "90s")

    def test_percentiles_use_nearest_rank(self):
        self.assertIsNone(report_stats.percentile([], 50))
        self.assertEqual(report_stats.percentile([40, 10, 30, 20], 50), 20)
        self.assertEqual(report_stats.percentile([40, 10, 30, 20], 95), 40)

    def test_summary_ignores_untimed_rows(self):
        payload = self.payload([10.0, None, 30.0])
        payload["results"].append(
            {
                "repository": "",
                "outcome": "discovery-incomplete",
                "duration_seconds": None,
            }
        )
        summary = report_stats.summarize(payload)
        self.assertEqual(summary["repositories"], 4)
        self.assertEqual(summary["timed"], 2)
        self.assertEqual(summary["p50_seconds"], 10.0)
        self.assertEqual(summary["p95_seconds"], 30.0)
        self.assertEqual(summary["max_seconds"], 30.0)
        self.assertEqual(summary["budget"]["repository_seconds"], 180)
        self.assertEqual(summary["needs_human"], 0)
        self.assertEqual(summary["slowest"][0]["duration_seconds"], 30.0)
        self.assertTrue(summary["discovery_complete"])
        self.assertFalse(summary["dry_run"])

    def test_main_prints_human_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "report.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(self.payload([12.5]), fh)
            output = StringIO()
            with redirect_stdout(output):
                code = report_stats.main([path])
        self.assertEqual(code, 0)
        self.assertIn("p95_seconds: 12.5s", output.getvalue())
        self.assertIn("repository=180s", output.getvalue())
        self.assertIn("discovery-complete: true", output.getvalue())
        self.assertIn("dry-run: false", output.getvalue())
        self.assertIn("slowest:", output.getvalue())
        self.assertIn("api-calls-unattributed: unknown", output.getvalue())
        self.assertIn("generated: 2026-01-01T00:00:00+00:00", output.getvalue())

    def test_fail_on_attention_returns_one_for_an_attention_row(self):
        payload = self.payload([1.0])
        payload["results"][0]["at_risk"] = True
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "report.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            with redirect_stdout(StringIO()):
                code = report_stats.main([path, "--fail-on-attention"])
        self.assertEqual(code, 1)

    def test_fail_on_attention_returns_zero_for_a_clean_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "report.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(self.payload([1.0]), fh)
            with redirect_stdout(StringIO()):
                code = report_stats.main([path, "--fail-on-attention"])
        self.assertEqual(code, 0)

    def test_main_merges_multiple_reports(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = os.path.join(tmp, "first.json")
            second = os.path.join(tmp, "second.json")
            with open(first, "w", encoding="utf-8") as fh:
                json.dump(self.payload([10.0]), fh)
            second_payload = self.payload([30.0])
            second_payload["summary"]["status"] = "at-risk"
            second_payload["discovery_complete"] = False
            second_payload["generated_at"] = "2026-01-02T00:00:00+00:00"
            with open(second, "w", encoding="utf-8") as fh:
                json.dump(second_payload, fh)
            output = StringIO()
            with redirect_stdout(output):
                code = report_stats.main([first, second, "--json"])
        self.assertEqual(code, 0)
        data = json.loads(output.getvalue())
        self.assertEqual(data["reports"], 2)
        self.assertEqual(data["timed"], 2)
        self.assertEqual(data["p95_seconds"], 30.0)
        self.assertEqual(data["status"], "mixed")
        self.assertEqual(data["discovery_complete"], "mixed")
        self.assertEqual(
            data["generated_at"]["first"], "2026-01-01T00:00:00+00:00"
        )
        self.assertEqual(
            data["generated_at"]["last"], "2026-01-02T00:00:00+00:00"
        )

    def test_slowest_is_limited_to_five(self):
        payload = self.payload([1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0])
        summary = report_stats.summarize(payload)
        self.assertEqual(len(summary["slowest"]), 5)
        self.assertEqual(summary["slowest"][0]["duration_seconds"], 7.0)
        self.assertEqual(summary["slowest"][-1]["duration_seconds"], 3.0)

    def test_generated_window_orders_by_instant_not_text(self):
        first = self.payload([1.0])
        second = self.payload([2.0])
        first["generated_at"] = "2025-12-31T23:30:00-02:00"
        second["generated_at"] = "2026-01-01T00:00:00+00:00"
        summary = report_stats.summarize_many([first, second])
        self.assertEqual(summary["generated_at"]["first"], second["generated_at"])
        self.assertEqual(summary["generated_at"]["last"], first["generated_at"])

    def test_invalid_generated_at_is_rejected(self):
        payload = self.payload([1.0])
        payload["generated_at"] = "not-a-date"
        with self.assertRaises(ValueError):
            report_stats.summarize(payload)

    def test_missing_generated_at_is_an_empty_window(self):
        payload = self.payload([1.0])
        payload.pop("generated_at")
        self.assertEqual(report_stats.summarize(payload)["generated_at"], {})

    def test_report_without_schema_version_is_accepted(self):
        payload = self.payload([1.0])
        payload.pop("schema_version")
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "report.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            output = StringIO()
            with redirect_stdout(output):
                code = report_stats.main([path, "--json"])
        self.assertEqual(code, 0)

    def test_top_option_limits_slowest(self):
        payload = self.payload([1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0])
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "report.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            output = StringIO()
            with redirect_stdout(output):
                code = report_stats.main([path, "--json", "--top", "2"])
        self.assertEqual(code, 0)
        data = json.loads(output.getvalue())
        self.assertEqual(len(data["slowest"]), 2)
        self.assertEqual(data["slowest"][0]["duration_seconds"], 7.0)
        self.assertEqual(data["slowest"][1]["duration_seconds"], 6.0)

    def test_top_rejects_zero(self):
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            report_stats.main(["report.json", "--top", "0"])

    def test_main_prints_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "report.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(self.payload([1.0, 2.0]), fh)
            output = StringIO()
            with redirect_stdout(output):
                code = report_stats.main([path, "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output.getvalue())["timed"], 2)

    def test_rejects_a_non_object_summary(self):
        payload = self.payload([1.0])
        payload["summary"] = "ok"
        with self.assertRaises(ValueError):
            report_stats.summarize(payload)

    def test_rejects_a_non_string_status(self):
        payload = self.payload([1.0])
        payload["summary"]["status"] = 1
        with self.assertRaises(ValueError):
            report_stats.summarize(payload)

    def test_rejects_a_non_object_budget(self):
        payload = self.payload([1.0])
        payload["budget"] = "none"
        with self.assertRaises(ValueError):
            report_stats.summarize(payload)

    def test_unsupported_schema_version_fails(self):
        payload = self.payload([1.0])
        payload["schema_version"] = 2
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "report.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            stderr = StringIO()
            with redirect_stderr(stderr):
                code = report_stats.main([path])
        self.assertEqual(code, 2)
        self.assertIn("unsupported report schema version: 2", stderr.getvalue())

    def test_non_integer_schema_version_fails(self):
        for version in (True, "1", 1.0):
            with self.subTest(version=version):
                payload = self.payload([1.0])
                payload["schema_version"] = version
                with tempfile.TemporaryDirectory() as tmp:
                    path = os.path.join(tmp, "report.json")
                    with open(path, "w", encoding="utf-8") as fh:
                        json.dump(payload, fh)
                    stderr = StringIO()
                    with redirect_stderr(stderr):
                        code = report_stats.main([path])
                self.assertEqual(code, 2)
                self.assertIn("invalid report schema version", stderr.getvalue())

    def test_non_object_report_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "report.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump([], fh)
            stderr = StringIO()
            with redirect_stderr(stderr):
                code = report_stats.main([path])
        self.assertEqual(code, 2)
        self.assertIn("not a JSON object", stderr.getvalue())

    def test_non_object_result_fails(self):
        payload = self.payload([1.0])
        payload["results"] = [None]
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "report.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            stderr = StringIO()
            with redirect_stderr(stderr):
                code = report_stats.main([path])
        self.assertEqual(code, 2)
        self.assertIn("report results must be objects", stderr.getvalue())

    def test_invalid_report_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "report.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"summary": {}}, fh)
            with redirect_stdout(StringIO()):
                code = report_stats.main([path])
        self.assertEqual(code, 2)

    def test_missing_file_fails(self):
        with redirect_stdout(StringIO()):
            code = report_stats.main(["/nonexistent/report.json"])
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
