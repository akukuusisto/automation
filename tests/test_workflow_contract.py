import pathlib
import unittest


WORKFLOW = (
    pathlib.Path(__file__).resolve().parents[1]
    / ".github"
    / "workflows"
    / "openhands-keepalive.yml"
)


class WorkflowContractTests(unittest.TestCase):
    def setUp(self):
        self.text = WORKFLOW.read_text(encoding="utf-8")

    def test_keepalive_job_is_serialized(self):
        self.assertEqual(self.text.count("group: openhands-keepalive"), 1)
        self.assertIn("cancel-in-progress: false", self.text)

    def test_keepalive_runs_only_on_schedule_or_dispatch(self):
        self.assertIn(
            "if: github.event_name == 'schedule' || "
            "github.event_name == 'workflow_dispatch'",
            self.text,
        )

    def test_workflow_has_read_only_permissions(self):
        self.assertIn("permissions:\n  contents: read\n", self.text)

    def test_report_summary_step_cannot_fail_the_run(self):
        marker = "      - name: Summarize keepalive report\n"
        start = self.text.index(marker)
        block = self.text[start:start + 400]
        self.assertIn("continue-on-error: true", block)
        self.assertIn("report_stats.py", block)


if __name__ == "__main__":
    unittest.main()
