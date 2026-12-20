import pathlib
import re
import unittest


WORKFLOWS = (
    pathlib.Path(__file__).resolve().parents[1]
    / ".github"
    / "workflows"
    / "openhands-keepalive.yml",
    pathlib.Path(__file__).resolve().parents[1]
    / ".github"
    / "workflows"
    / "keepalive-deadman.yml",
)
WORKFLOW = WORKFLOWS[0]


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

    def test_actions_are_pinned_to_full_commits(self):
        for path in WORKFLOWS:
            text = path.read_text(encoding="utf-8")
            refs = re.findall(r"^\s*uses:\s*([^\s#]+)", text, re.M)
            self.assertTrue(refs, path.name)
            for ref in refs:
                if ref.startswith("./") or ref.startswith("docker://"):
                    continue
                self.assertRegex(
                    ref,
                    r"^[^@]+@[0-9a-f]{40}$",
                    f"{path.name} uses an unpinned action: {ref}",
                )

    def test_attention_failure_is_configurable_from_repository_variables(self):
        self.assertIn(
            "OPENHANDS_FAIL_ON_ATTENTION: "
            "${{ vars.OPENHANDS_FAIL_ON_ATTENTION || 'false' }}",
            self.text,
        )

    def test_dispatch_can_override_the_repository_budget(self):
        self.assertIn("      repository-budget:\n", self.text)
        self.assertIn(
            "OPENHANDS_REPOSITORY_BUDGET_SECONDS: ${{ inputs.repository-budget "
            "|| secrets.OPENHANDS_REPOSITORY_BUDGET_SECONDS || '90' }}",
            self.text,
        )

    def test_report_summary_step_cannot_fail_the_run(self):
        marker = "      - name: Summarize keepalive report\n"
        start = self.text.index(marker)
        block = self.text[start:start + 2400]
        self.assertIn("continue-on-error: true", block)
        self.assertIn("report_stats.py", block)

    def test_report_summary_step_reads_the_row_variable(self):
        marker = "      - name: Summarize keepalive report\n"
        start = self.text.index(marker)
        block = self.text[start:start + 2400]
        self.assertIn("vars.OPENHANDS_REPORT_ROWS", block)
        self.assertIn("--rows", block)

    def test_report_summary_compares_with_the_baseline(self):
        marker = "      - name: Summarize keepalive report\n"
        start = self.text.index(marker)
        block = self.text[start:start + 2400]
        self.assertIn("baseline-keepalive-report.json", block)
        self.assertIn("Dry run; baseline comparison skipped", block)
        self.assertIn("--baseline", block)
        self.assertNotIn("--compare", block)

    def test_baseline_restore_failure_is_visible(self):
        self.assertIn(
            "steps.restore_baseline_report.outcome == 'failure'", self.text
        )
        self.assertIn("Baseline report cache restore failed", self.text)

    def test_baseline_stage_uses_the_validator(self):
        marker = "      - name: Stage baseline report\n"
        start = self.text.index(marker)
        block = self.text[start:start + 800]
        self.assertIn("scripts/validate_report.py", block)
        self.assertIn("Keeping the previous baseline", block)
        self.assertIn("Baseline not updated", block)

    def test_baseline_report_is_cached_separately(self):
        self.assertIn("path: baseline-keepalive-report.json", self.text)
        self.assertIn("key: keepalive-report-${{ github.run_id }}", self.text)
        self.assertIn("restore-keys: |\n            keepalive-report-", self.text)
        self.assertIn("data.get(\"dry_run\")", self.text)


if __name__ == "__main__":
    unittest.main()
