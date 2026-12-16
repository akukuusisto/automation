"""Tests for scripts/check-deadman.sh.

The workflow runs the script against the GitHub CLI. These tests replace `gh`
with a shim that prints a controlled run record, so the failure rules are
exercised without network access or a real Actions run.
"""

import datetime
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest


SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "check-deadman.sh"


def minutes_ago(minutes):
    moment = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(
        minutes=minutes
    )
    return moment.isoformat(timespec="seconds").replace("+00:00", "Z")


def minutes_from_now(minutes):
    moment = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(
        minutes=minutes
    )
    return moment.isoformat(timespec="seconds").replace("+00:00", "Z")


def fractional_minutes_ago(minutes):
    moment = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(
        minutes=minutes
    )
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


class DeadmanCheckTests(unittest.TestCase):
    def _run(self, record, max_age="45", required_branch=None, required_repo=None,
             repository=None, args_path=None, gh_exit=0, payload=None,
             branch=None, summary_path=None):
        with tempfile.TemporaryDirectory() as tmp_dir:
            fake_gh = pathlib.Path(tmp_dir) / "gh"
            fake_gh.write_text(
                '#!/usr/bin/env bash\n'
                'if [ "${FAKE_GH_EXIT:-0}" != "0" ]; then\n'
                '  exit "$FAKE_GH_EXIT"\n'
                'fi\n'
                'if [ -n "$FAKE_REQUIRED_BRANCH" ] && '
                '[[ " $* " != *" --branch $FAKE_REQUIRED_BRANCH "* ]]; then\n'
                '  exit 0\n'
                'fi\n'
                'if [ -n "$FAKE_REQUIRED_REPO" ] && '
                '[[ " $* " != *" --repo $FAKE_REQUIRED_REPO "* ]]; then\n'
                '  exit 0\n'
                'fi\n'
                'if [ -n "$FAKE_ARGS_FILE" ]; then\n'
                '  printf "%s\\n" "$*" > "$FAKE_ARGS_FILE"\n'
                'fi\n'
                'if [ -n "$FAKE_PAYLOAD" ]; then\n'
                '  filter=""\n'
                '  limit=""\n'
                '  previous=""\n'
                '  for arg in "$@"; do\n'
                '    if [ "$previous" = "--jq" ]; then filter="$arg"; fi\n'
                '    if [ "$previous" = "--limit" ]; then limit="$arg"; fi\n'
                '    previous="$arg"\n'
                '  done\n'
                '  if [ -z "$filter" ]; then echo "missing --jq" >&2; exit 2; fi\n'
                '  if [ -n "$limit" ]; then\n'
                '    payload="$(printf "%s" "$FAKE_PAYLOAD" | jq ".[0:$limit]")"\n'
                '  else\n'
                '    payload="$FAKE_PAYLOAD"\n'
                '  fi\n'
                '  printf "%s" "$payload" | jq -r "$filter"\n'
                '  exit 0\n'
                'fi\n'
                'printf "%s\\n" "$FAKE_RECORD"\n',
                encoding="utf-8",
            )
            fake_gh.chmod(0o755)
            env = dict(os.environ)
            env.pop("GITHUB_REPOSITORY", None)
            env.pop("DEADMAN_BRANCH", None)
            env.pop("GITHUB_STEP_SUMMARY", None)
            env.update({
                "PATH": tmp_dir + os.pathsep + env.get("PATH", ""),
                "FAKE_RECORD": record,
                "FAKE_REQUIRED_BRANCH": required_branch or "",
                "FAKE_REQUIRED_REPO": required_repo or "",
                "FAKE_ARGS_FILE": str(args_path) if args_path else "",
                "FAKE_GH_EXIT": str(gh_exit),
                "FAKE_PAYLOAD": payload or "",
                "MAX_AGE_MINUTES": max_age,
            })
            if repository is not None:
                env["GITHUB_REPOSITORY"] = repository
            if branch is not None:
                env["DEADMAN_BRANCH"] = branch
            if summary_path is not None:
                env["GITHUB_STEP_SUMMARY"] = str(summary_path)
            return subprocess.run(
                ["bash", str(SCRIPT)],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
            )

    def test_fresh_success_passes(self):
        proc = self._run(
            "|".join([minutes_ago(5), "completed", "success", "https://run/1"])
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("https://run/1", proc.stdout)
        self.assertIn("run_at=", proc.stdout)
        self.assertIn("status=completed", proc.stdout)

    def test_future_run_timestamp_fails(self):
        proc = self._run(
            "|".join(
                [minutes_from_now(5), "completed", "success", "https://run/1"]
            )
        )
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("tulevaisuudessa", (proc.stdout + proc.stderr).lower())

    def test_default_repository_is_used_without_github_repository(self):
        proc = self._run(
            "|".join([minutes_ago(5), "completed", "success", "https://run/1"]),
            required_repo="akukuusisto/automation",
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_github_repository_override_is_used(self):
        proc = self._run(
            "|".join([minutes_ago(5), "completed", "success", "https://run/1"]),
            required_repo="acme/fork",
            repository="acme/fork",
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_deadman_branch_override_is_used(self):
        proc = self._run(
            "|".join([minutes_ago(5), "completed", "success", "https://run/1"]),
            required_branch="release",
            branch="release",
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_only_main_branch_dispatches_count(self):
        proc = self._run(
            "|".join([minutes_ago(5), "completed", "success", "https://run/1"]),
            required_branch="main",
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_query_uses_started_at_with_created_at_fallback(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            args_path = pathlib.Path(tmp_dir) / "gh-args"
            proc = self._run(
                "|".join(
                    [minutes_ago(5), "completed", "success", "https://run/1"]
                ),
                args_path=args_path,
            )
            args = args_path.read_text(encoding="utf-8")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("startedAt", args)
        self.assertIn("createdAt", args)

    @unittest.skipUnless(shutil.which("jq"), "jq is required")
    def test_dry_run_does_not_count_as_proof_of_life(self):
        payload = json.dumps([
            {
                "createdAt": minutes_ago(5),
                "startedAt": minutes_ago(5),
                "status": "completed",
                "conclusion": "success",
                "url": "https://run/dry",
                "displayTitle": "OpenHands keepalive (dry-run=true, discover=true)",
            },
            {
                "createdAt": minutes_ago(60),
                "startedAt": minutes_ago(60),
                "status": "completed",
                "conclusion": "success",
                "url": "https://run/real",
                "displayTitle": "OpenHands keepalive (dry-run=false, discover=true)",
            },
        ])
        proc = self._run("", payload=payload)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("ei ole tuottanut tuoretta ajoa", proc.stdout)
        self.assertIn("https://run/real", proc.stdout)
        self.assertIn("dry_runs_skipped=1", proc.stdout)
        self.assertNotIn("https://run/dry", proc.stdout)

    @unittest.skipUnless(shutil.which("jq"), "jq is required")
    def test_dry_run_is_skipped_for_a_fresh_real_run(self):
        payload = json.dumps([
            {
                "createdAt": minutes_ago(5),
                "startedAt": minutes_ago(5),
                "status": "completed",
                "conclusion": "success",
                "url": "https://run/dry",
                "displayTitle": "OpenHands keepalive (dry-run=true, discover=true)",
            },
            {
                "createdAt": minutes_ago(5),
                "startedAt": minutes_ago(5),
                "status": "completed",
                "conclusion": "success",
                "url": "https://run/real",
                "displayTitle": "OpenHands keepalive (dry-run=false, discover=true)",
            },
        ])
        proc = self._run("", payload=payload)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("https://run/real", proc.stdout)
        self.assertIn("dry_runs_skipped=1", proc.stdout)
        self.assertNotIn("https://run/dry", proc.stdout)

    @unittest.skipUnless(shutil.which("jq"), "jq is required")
    def test_many_newer_dry_runs_do_not_hide_a_real_run(self):
        payload = []
        for minute in range(1, 12):
            payload.append({
                "createdAt": minutes_ago(minute),
                "startedAt": minutes_ago(minute),
                "status": "completed",
                "conclusion": "success",
                "url": f"https://run/dry-{minute}",
                "displayTitle": "OpenHands keepalive (dry-run=true, discover=true)",
            })
        payload.append({
            "createdAt": minutes_ago(20),
            "startedAt": minutes_ago(20),
            "status": "completed",
            "conclusion": "success",
            "url": "https://run/real",
            "displayTitle": "OpenHands keepalive (dry-run=false, discover=true)",
        })
        proc = self._run("", payload=json.dumps(payload))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("https://run/real", proc.stdout)
        self.assertIn("dry_runs_skipped=11", proc.stdout)
        self.assertNotIn("https://run/dry-", proc.stdout)

    @unittest.skipUnless(shutil.which("jq"), "jq is required")
    def test_more_than_fifty_dry_runs_do_not_hide_a_real_run(self):
        payload = []
        for index in range(60):
            minute = 0.5 + index * 0.5
            payload.append({
                "createdAt": fractional_minutes_ago(minute),
                "startedAt": fractional_minutes_ago(minute),
                "status": "completed",
                "conclusion": "success",
                "url": f"https://run/dry-{index}",
                "displayTitle": "OpenHands keepalive (dry-run=true, discover=true)",
            })
        payload.append({
            "createdAt": fractional_minutes_ago(35),
            "startedAt": fractional_minutes_ago(35),
            "status": "completed",
            "conclusion": "success",
            "url": "https://run/real",
            "displayTitle": "OpenHands keepalive (dry-run=false, discover=true)",
        })
        proc = self._run("", payload=json.dumps(payload))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("https://run/real", proc.stdout)
        self.assertIn("dry_runs_skipped=60", proc.stdout)
        self.assertNotIn("https://run/dry-", proc.stdout)

    @unittest.skipUnless(shutil.which("jq"), "jq is required")
    def test_only_dry_runs_fail_as_missing(self):
        payload = json.dumps([{
            "createdAt": minutes_ago(5),
            "startedAt": minutes_ago(5),
            "status": "completed",
            "conclusion": "success",
            "url": "https://run/dry",
            "displayTitle": "OpenHands keepalive (dry-run=true, discover=true)",
        }])
        proc = self._run("", payload=payload)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("Yhtään", proc.stdout)
        self.assertIn("1 dry-run-dispatchia", proc.stdout)

    @unittest.skipUnless(shutil.which("jq"), "jq is required")
    def test_started_at_is_used_when_present(self):
        payload = json.dumps([{
            "createdAt": minutes_ago(60),
            "startedAt": minutes_ago(5),
            "status": "completed",
            "conclusion": "success",
            "url": "https://run/1",
        }])
        proc = self._run("", payload=payload)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    @unittest.skipUnless(shutil.which("jq"), "jq is required")
    def test_null_started_at_falls_back_to_created_at(self):
        payload = json.dumps([{
            "createdAt": minutes_ago(60),
            "startedAt": None,
            "status": "completed",
            "conclusion": "success",
            "url": "https://run/1",
        }])
        proc = self._run("", payload=payload)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("ei ole tuottanut tuoretta ajoa", proc.stdout)

    @unittest.skipUnless(shutil.which("jq"), "jq is required")
    def test_empty_started_at_falls_back_to_created_at(self):
        payload = json.dumps([{
            "createdAt": minutes_ago(60),
            "startedAt": "",
            "status": "completed",
            "conclusion": "success",
            "url": "https://run/1",
        }])
        proc = self._run("", payload=payload)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("ei ole tuottanut tuoretta ajoa", proc.stdout)

    def test_in_progress_run_is_not_a_failure(self):
        proc = self._run(
            "|".join([minutes_ago(5), "in_progress", "", "https://run/1"])
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("conclusion=pending", proc.stdout)

    def test_failed_completed_run_fails(self):
        proc = self._run(
            "|".join([minutes_ago(5), "completed", "failure", "https://run/1"])
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("epäonnistui", proc.stdout)

    def test_step_summary_marks_a_failed_run(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            summary = pathlib.Path(tmp_dir) / "summary.md"
            proc = self._run(
                "|".join(
                    [minutes_ago(5), "completed", "failure", "https://run/1"]
                ),
                summary_path=summary,
            )
            self.assertEqual(proc.returncode, 1)
            text = summary.read_text(encoding="utf-8")
            self.assertIn("At risk", text)
            self.assertIn("https://run/1", text)

    def test_step_summary_includes_the_run_link(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            summary = pathlib.Path(tmp_dir) / "summary.md"
            proc = self._run(
                "|".join(
                    [minutes_ago(5), "completed", "success", "https://run/1"]
                ),
                summary_path=summary,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            text = summary.read_text(encoding="utf-8")
            self.assertIn("OpenHands keepalive dead-man", text)
            self.assertIn("run_at=", text)
            self.assertIn("https://run/1", text)

    def test_step_summary_marks_a_stale_dispatch(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            summary = pathlib.Path(tmp_dir) / "summary.md"
            proc = self._run(
                "|".join(
                    [minutes_ago(60), "completed", "success", "https://run/1"]
                ),
                summary_path=summary,
            )
            self.assertEqual(proc.returncode, 1)
            text = summary.read_text(encoding="utf-8")
            self.assertIn("At risk", text)
            self.assertIn("https://run/1", text)

    def test_step_summary_marks_configuration_and_query_failures(self):
        cases = (
            ("invalid max age", {"record": "", "max_age": "abc"}),
            ("gh failure", {"record": "", "gh_exit": 1}),
            ("missing run", {"record": ""}),
            ("malformed record", {"record": "|||"}),
            (
                "invalid timestamp",
                {"record": "not-a-date|completed|success|https://run/1"},
            ),
        )
        for name, kwargs in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp_dir:
                summary = pathlib.Path(tmp_dir) / "summary.md"
                record = kwargs.pop("record")
                proc = self._run(record, summary_path=summary, **kwargs)
                self.assertEqual(proc.returncode, 1)
                text = summary.read_text(encoding="utf-8")
                self.assertIn("At risk", text)

    def test_stale_run_fails(self):
        proc = self._run(
            "|".join([minutes_ago(60), "completed", "success", "https://run/1"])
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("ei ole tuottanut tuoretta ajoa", proc.stdout)
        self.assertIn("https://run/1", proc.stdout)

    def test_gh_failure_is_reported(self):
        proc = self._run("", gh_exit=1)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("gh run list epäonnistui", proc.stdout)

    def test_malformed_run_record_is_reported(self):
        proc = self._run("|||")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("puutteellisen ajon tiedot", proc.stdout)

    def test_fractional_seconds_timestamp_is_accepted(self):
        proc = self._run(
            "|".join(
                [fractional_minutes_ago(5), "completed", "success", "https://run/1"]
            )
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_invalid_run_timestamp_is_reported(self):
        proc = self._run("not-a-date|completed|success|https://run/1")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("virheellisen aikaleiman", proc.stdout)

    def test_missing_run_fails(self):
        proc = self._run("")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("Yhtään", proc.stdout)

    def test_invalid_max_age_fails(self):
        for value in ("abc", "0", "00"):
            with self.subTest(value=value):
                proc = self._run(
                    "|".join(
                        [minutes_ago(5), "completed", "success", "https://run/1"]
                    ),
                    max_age=value,
                )
                self.assertEqual(proc.returncode, 1)
                self.assertIn("positive integer", proc.stdout)


if __name__ == "__main__":
    unittest.main()
