"""End-to-end test for scripts/openhands-keepalive.py --once.

The script is run exactly the way GitHub Actions runs it, against a local fake
OpenHands API. This covers the behavior that unit tests cannot: canonical
selection, stalled escalation, dry-run decisions, redaction and the step
summary. No network access outside 127.0.0.1 and no API key are required.
"""

import datetime
import json
import os
import pathlib
import socket
import subprocess
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse


SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "openhands-keepalive.py"
OLD = "2026-10-01T10:00:00Z"


def iso_now():
    return (
        datetime.datetime.now(datetime.timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def conversation(cid, repository, created, sandbox, execution, updated, title="agent"):
    return {
        "id": cid,
        "selected_repository": repository,
        "created_at": created,
        "sandbox_status": sandbox,
        "execution_status": execution,
        "updated_at": updated,
        "title": title,
        "sandbox_id": "sandbox-" + cid[:8],
    }


ALPHA_DEAD = "dead0001-1111-2222-3333-444444444444"
ALPHA_ALIVE = "alive001-1111-2222-3333-444444444444"
BETA_STALLED = "busy0001-1111-2222-3333-444444444444"
GAMMA_FRESH = "gamma001-1111-2222-3333-444444444444"
DELTA_HUMAN = "delta001-1111-2222-3333-444444444444"
PAUSED_SLEEPY = "sleepy01-1111-2222-3333-444444444444"
PAUSED_STUCK = "stuck001-1111-2222-3333-444444444444"
FAILING_NUDGE = "nudge001-1111-2222-3333-444444444444"
TRANSIENT_NUDGE = "nudge002-1111-2222-3333-444444444444"
TRANSIENT_RESUMED_NUDGE = "nudge003-1111-2222-3333-444444444444"
TRANSIENT_RESUME = "resume01-1111-2222-3333-444444444444"
PROBE = "probe001-1111-2222-3333-444444444444"
PROBE_REAL = "real0001-1111-2222-3333-444444444444"

# Sandboxit, joiden resume jää tarkoituksella STARTING-tilaan. Tämä mallintaa
# hidasta sandboxia, joka ei ehdi RUNNING-tilaan yhden keepalive-kierroksen
# resume-odotuksen aikana.
STUCK_SANDBOXES = set()
# Sandboxit, jotka jäävät PAUSED-tilaan resume-pyynnön jälkeen. Tämä mallintaa
# resume-odotuksen timeoutia ja cooldownin säilymistä ajokertojen välillä.
PAUSED_AFTER_RESUME_SANDBOXES = set()
# Conversationit, joiden send-message hylätään pysyvästi. Nuden epäonnistuminen
# ei saa korvata tervettä conversationia.
FAILING_NUDGE_IDS = set()
# Conversationit, joiden send-message epäonnistuu tilapäisesti. Seuraava
# kierros voi yrittää uudelleen; tämä ei ole conversationin menetys.
TRANSIENT_NUDGE_IDS = set()
# Sandboxit, joiden resume epäonnistuu tilapäisesti. Seuraava kierros voi
# yrittää uudelleen; tämä ei ole pysyvä resume-virhe.
FAILING_RESUME_SANDBOXES = set()

CONVERSATIONS = {
    # newest conversation lost its sandbox -> an older live one must be canonical
    ALPHA_DEAD: conversation(ALPHA_DEAD, "org/alpha", "2026-10-03T10:00:00Z", "MISSING", None, OLD),
    ALPHA_ALIVE: conversation(ALPHA_ALIVE, "org/alpha", "2026-10-01T10:00:00Z", "RUNNING", "finished", OLD),
    # agent never answered four nudges -> stalled -> recovery
    BETA_STALLED: conversation(BETA_STALLED, "org/beta", "2026-10-02T10:00:00Z", "RUNNING", "finished", OLD),
    # recently active -> still inside the nudge threshold
    GAMMA_FRESH: conversation(GAMMA_FRESH, "org/gamma", "2026-10-02T11:00:00Z", "RUNNING", "finished", None),
    # blocked on a human confirmation
    DELTA_HUMAN: conversation(DELTA_HUMAN, "org/delta", "2026-10-02T12:00:00Z", "RUNNING", "waiting_for_confirmation", OLD),
}

_posted_paths = []


class _FakeOpenHands(BaseHTTPRequestHandler):
    def log_message(self, *args):
        return

    def _send(self, payload, status=200):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlparse(self.path)
        path, query = url.path, parse_qs(url.query)
        if path == "/api/v1/app-conversations/search":
            self._send({"items": list(CONVERSATIONS.values()), "next_page_id": None})
        elif path == "/api/v1/app-conversations":
            cid = (query.get("ids") or [""])[0]
            item = CONVERSATIONS.get(cid)
            self._send([item] if item else [])
        elif path.endswith("/events/search"):
            cid = path.split("/api/v1/conversation/")[1].split("/")[0]
            if cid == BETA_STALLED:
                self._send({
                    "items": [
                        {
                            "source": "user",
                            "llm_message": {"content": [{"type": "text", "text": "nudge"}]},
                            "timestamp": "2026-10-01T10:0%d:00Z" % minute,
                        }
                        for minute in (1, 2, 3, 4)
                    ]
                })
            else:
                self._send({"items": []})
        elif path == "/api/v1/app-conversations/start-tasks/search":
            self._send({"items": []})
        else:
            self._send({}, 404)

    def do_POST(self):
        _posted_paths.append(self.path)
        if self.path.endswith("/send-message"):
            conversation_id = self.path.split("/api/v1/app-conversations/")[1].split("/")[0]
            if conversation_id in FAILING_NUDGE_IDS:
                self._send({"detail": "nudge rejected"}, 400)
                return
            if conversation_id in TRANSIENT_NUDGE_IDS:
                self._send({"detail": "sandbox is busy"}, 409)
                return
        # Resume on asynkroninen: sandbox siirtyy RUNNING-tilaan vasta kun
        # resume on vastaanotettu, joten pollaus näkee STARTING -> RUNNING.
        if self.path.endswith("/resume"):
            sandbox_id = self.path.split("/api/v1/sandboxes/")[1].split("/")[0]
            if sandbox_id in FAILING_RESUME_SANDBOXES:
                self._send({"detail": "resume busy"}, 503)
                return
            if sandbox_id in PAUSED_AFTER_RESUME_SANDBOXES:
                self._send({"ok": True})
                return
            next_status = "STARTING" if sandbox_id in STUCK_SANDBOXES else "RUNNING"
            for item in CONVERSATIONS.values():
                if item.get("sandbox_id") == sandbox_id:
                    item["sandbox_status"] = next_status
        self._send({"ok": True})


class KeepaliveEndToEndTests(unittest.TestCase):
    def setUp(self):
        handle = socket.socket()
        handle.bind(("127.0.0.1", 0))
        self.port = handle.getsockname()[1]
        handle.close()
        self.server = HTTPServer(("127.0.0.1", self.port), _FakeOpenHands)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        _posted_paths.clear()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def _run_once(self, tmp_dir, dry_run=True, extra_env=None):
        summary = str(pathlib.Path(tmp_dir) / "summary.md")
        env = dict(os.environ)
        env.update({
            "OPENHANDS_API_KEY": "test-key",
            "OPENHANDS_BASE_URL": "http://127.0.0.1:%d" % self.port,
            "OPENHANDS_AUTO_DISCOVER": "1",
            "OPENHANDS_DRY_RUN": "1" if dry_run else "",
            "OPENHANDS_NUDGE_MODE": "loop",
            "OPENHANDS_IDLE_TIMEOUT": "900",
            "OPENHANDS_MIN_NUDGE_INTERVAL": "900",
            "OPENHANDS_MAX_STALLED_NUDGES": "4",
            "OPENHANDS_RUN_BUDGET_SECONDS": "420",
            "GITHUB_STEP_SUMMARY": summary,
        })
        for name in ("OPENHANDS_VERBOSE", "OPENHANDS_CONVERSATION_IDS",
                     "OPENHANDS_FAIL_ON_ATTENTION", "OPENHANDS_FAIL_ON_RISK",
                     "OPENHANDS_NO_DONE_CHECK"):
            env.pop(name, None)
        env.update(extra_env or {})
        # a freshness relative to the real clock keeps the idle assertion stable
        if GAMMA_FRESH in CONVERSATIONS:
            CONVERSATIONS[GAMMA_FRESH] = conversation(
                GAMMA_FRESH, "org/gamma", "2026-10-02T11:00:00Z", "RUNNING", "finished", iso_now()
            )

        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--once"],
            capture_output=True,
            text=True,
            env=env,
            timeout=120,
        )
        with open(summary, encoding="utf-8") as handle:
            return proc, handle.read()

    def test_skip_repository_owner_wildcard_excludes_the_owner(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp_dir:
            proc, summary = self._run_once(
                tmp_dir,
                extra_env={"OPENHANDS_SKIP_REPOSITORIES": "org/*"},
            )

        self.assertEqual(proc.returncode, 0)
        self.assertIn(
            "No keepalive conversations remain after exclusions", proc.stdout
        )
        self.assertNotIn("repo#", summary)
        self.assertIn("Status: `empty`", summary)

    def test_only_repositories_limits_the_managed_fleet(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp_dir:
            proc, summary = self._run_once(
                tmp_dir,
                extra_env={"OPENHANDS_ONLY_REPOSITORIES": "org/alpha"},
            )

        self.assertEqual(proc.returncode, 0)
        self.assertIn("repositories: 1", proc.stdout)
        self.assertIn("repo#1", summary)
        self.assertNotIn("repo#2", summary)
        self.assertIn("Summary: dry-nudge=1", summary)
        self.assertIn("Status: `ok`", summary)

    def test_report_counts_repositories_excluded_by_the_allowlist(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp_dir:
            report = os.path.join(tmp_dir, "report.json")
            proc, summary = self._run_once(
                tmp_dir,
                extra_env={
                    "OPENHANDS_ONLY_REPOSITORIES": "org/alpha",
                    "OPENHANDS_REPORT_JSON": report,
                },
            )
            with open(report, encoding="utf-8") as handle:
                data = json.load(handle)

        self.assertEqual(proc.returncode, 0)
        self.assertEqual(data["summary"]["total"], 1)
        self.assertEqual(data["summary"]["excluded_repositories"], 3)
        self.assertEqual(data["summary"]["excluded_probes"], 0)
        self.assertIsInstance(data["api_calls_unattributed"], int)
        self.assertEqual(
            data["api_calls_unattributed"],
            data["api_calls"]
            - sum(row.get("api_calls") or 0 for row in data["results"]),
        )
        self.assertIn("Status: `ok`", summary)
        self.assertIn("Excluded by scope: 3 repositories, 0 probe conversations", summary)

    def test_once_run_behaves_as_documented(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp_dir:
            proc, summary = self._run_once(tmp_dir)
        out = proc.stdout

        failures = []
        for name, ok in (
            ("exit code 0", proc.returncode == 0),
            ("stderr empty", proc.stderr.strip() == ""),
            ("lost newest conversation is not canonical",
             "alive001" in out and "dead0001" not in out),
            ("stalled agent is escalated and replaced",
             "sandbox-replaced" in out),
            ("recent activity only waits",
             "idle-wait" in out),
            ("human confirmation is reported",
             "confirmation" in out),
            ("repository names are redacted from stdout",
             "org/alpha" not in out and "org/beta" not in out
             and "org/gamma" not in out and "org/delta" not in out),
            ("repository names are redacted from the summary",
             "org/" not in summary),
            ("titles are redacted", "'<redacted>'" in out),
            ("title synchronisation would prefix the repository name",
             "otsikko alkaisi" in out),
            ("full conversation UUIDs are never printed",
             "-1111-2222-3333-444444444444" not in out),
            ("summary marks needs human",
             "Needs human (1)" in summary),
            ("summary distinguishes successful recovery from unresolved risk",
             "Recovered (1)" in summary and "stalled->sandbox-replaced" in summary
             and "At risk (0)" in summary),
            ("dry run sends nothing", _posted_paths == []),
        ):
            if not ok:
                failures.append(name)

        if failures:
            self.fail(
                "failed checks: %s\n--- stdout ---\n%s\n--- summary ---\n%s"
                % (", ".join(failures), out, summary)
            )


    def test_report_is_written_for_an_empty_fleet(self):
        import tempfile

        saved = dict(CONVERSATIONS)
        try:
            CONVERSATIONS.clear()
            with tempfile.TemporaryDirectory() as tmp_dir:
                report = os.path.join(tmp_dir, "report.json")
                proc, summary = self._run_once(
                    tmp_dir, extra_env={"OPENHANDS_REPORT_JSON": report}
                )
                with open(report, encoding="utf-8") as handle:
                    data = json.load(handle)
        finally:
            CONVERSATIONS.clear()
            CONVERSATIONS.update(saved)

        self.assertEqual(proc.returncode, 2)
        self.assertEqual(data["schema_version"], 1)
        self.assertTrue(data["discovery_complete"])
        self.assertEqual(data["summary"]["total"], 0)
        self.assertEqual(data["results"], [])
        self.assertIn("Summary:", summary)


    def test_a_woken_conversation_is_nudged_in_the_same_pass(self):
        """PAUSED -> resume -> odota RUNNING -> nudge, samalla kierroksella.

        Resume nollaa activity-aikaleiman, joten ilman saman kierroksen nudgea
        her\u00e4tetty conversation n\u00e4ytt\u00e4isi "juuri aktiiviselta" ja odottaisi
        koko nudge-rajan (30 min) ennen kuin sit\u00e4 pyydett\u00e4isiin t\u00f6ihin.
        """
        import tempfile

        saved = dict(CONVERSATIONS)
        try:
            CONVERSATIONS.clear()
            CONVERSATIONS[PAUSED_SLEEPY] = conversation(
                PAUSED_SLEEPY,
                "org/sleepy",
                "2026-10-02T10:00:00Z",
                "PAUSED",
                None,
                OLD,
            )
            with tempfile.TemporaryDirectory() as tmp_dir:
                proc, summary = self._run_once(
                    tmp_dir,
                    dry_run=False,
                    extra_env={
                        "OPENHANDS_RESUME_WAIT_SECONDS": "10",
                        "OPENHANDS_RESUME_POLL_INTERVAL": "1",
                    },
                )
        finally:
            CONVERSATIONS.clear()
            CONVERSATIONS.update(saved)

        posts = list(_posted_paths)
        resume_at = next(
            (i for i, path in enumerate(posts) if path.endswith("/resume")), None
        )
        nudge_at = next(
            (i for i, path in enumerate(posts) if path.endswith("/send-message")),
            None,
        )

        failures = []
        for name, ok in (
            ("exit code 0", proc.returncode == 0),
            ("the sandbox was resumed", resume_at is not None),
            ("the conversation was nudged", nudge_at is not None),
            ("the nudge came only after the resume",
             resume_at is not None and nudge_at is not None and resume_at < nudge_at),
            ("the sandbox was waited for", "resume poll" in proc.stdout),
            ("the outcome is visible", "resumed->nudged" in proc.stdout),
            ("the repository name stays redacted", "org/sleepy" not in proc.stdout),
        ):
            if not ok:
                failures.append(name)

        if failures:
            self.fail(
                "failed checks: %s\nposted: %s\n--- stdout ---\n%s\n--- summary ---\n%s"
                % (", ".join(failures), posts, proc.stdout, summary)
            )


    def test_slow_resume_is_in_progress_and_does_not_fail_the_run(self):
        """Resume, jonka sandbox ei ehdi RUNNING-tilaan, ei ole riski.

        Resume-pyyntö onnistui ja sandbox on STARTING. Seuraava kierros jatkaa
        siitä. Ennen tätä korjausta `resuming` kuului AT_RISK_OUTCOMES-joukkoon,
        joten `OPENHANDS_FAIL_ON_RISK=true` kaatoi koko ajon ja tuotti turhan
        hälytyksen jokaisesta hitaasta sandboxista.
        """
        import tempfile

        saved = dict(CONVERSATIONS)
        sandbox = "sandbox-" + PAUSED_STUCK[:8]
        try:
            CONVERSATIONS.clear()
            CONVERSATIONS[PAUSED_STUCK] = conversation(
                PAUSED_STUCK,
                "org/stuck",
                "2026-10-02T10:00:00Z",
                "PAUSED",
                None,
                OLD,
            )
            STUCK_SANDBOXES.add(sandbox)
            with tempfile.TemporaryDirectory() as tmp_dir:
                proc, summary = self._run_once(
                    tmp_dir,
                    dry_run=False,
                    extra_env={
                        "OPENHANDS_RESUME_WAIT_SECONDS": "2",
                        "OPENHANDS_RESUME_POLL_INTERVAL": "1",
                        "OPENHANDS_FAIL_ON_RISK": "1",
                    },
                )
        finally:
            CONVERSATIONS.clear()
            CONVERSATIONS.update(saved)
            STUCK_SANDBOXES.discard(sandbox)

        failures = []
        for name, ok in (
            ("exit code 0 despite fail-on-risk", proc.returncode == 0),
            ("the outcome is resuming", "resuming" in proc.stdout),
            ("the summary lists it as in progress", "In progress (1)" in summary),
            ("the summary does not call it a risk", "At risk (0)" in summary),
            ("a refused resume would still be a risk",
             "resume-failed" not in summary),
        ):
            if not ok:
                failures.append(name)

        if failures:
            self.fail(
                "failed checks: %s\n--- stdout ---\n%s\n--- summary ---\n%s"
                % (", ".join(failures), proc.stdout, summary)
            )


    def test_failed_nudge_does_not_replace_a_live_conversation(self):
        """Nuden epäonnistuminen ei ole conversationin menetys.

        Sandbox on RUNNING ja agentti vain finished. Jos send-message hylätään,
        seuraava kierros voi yrittää uudelleen. Recovery ei saa käynnistää
        uutta conversationia, koska se loisi duplikaattiagentin.
        """
        import tempfile

        saved = dict(CONVERSATIONS)
        try:
            CONVERSATIONS.clear()
            CONVERSATIONS[FAILING_NUDGE] = conversation(
                FAILING_NUDGE,
                "org/nudge",
                "2026-10-02T10:00:00Z",
                "RUNNING",
                "finished",
                OLD,
            )
            FAILING_NUDGE_IDS.add(FAILING_NUDGE)
            with tempfile.TemporaryDirectory() as tmp_dir:
                proc, summary = self._run_once(
                    tmp_dir,
                    dry_run=False,
                    extra_env={"OPENHANDS_FAIL_ON_RISK": "1"},
                )
        finally:
            CONVERSATIONS.clear()
            CONVERSATIONS.update(saved)
            FAILING_NUDGE_IDS.discard(FAILING_NUDGE)

        start_posts = [path for path in _posted_paths if "start-tasks" in path]
        failures = []
        for name, ok in (
            ("exit code 4 for an unresolved nudge", proc.returncode == 4),
            ("the outcome is nudge-failed", "nudge-failed" in proc.stdout),
            ("no replacement conversation is started", not start_posts),
            ("the summary reports it at risk", "At risk (1)" in summary),
        ):
            if not ok:
                failures.append(name)

        if failures:
            self.fail(
                "failed checks: %s\nposted: %s\n--- stdout ---\n%s\n--- summary ---\n%s"
                % (", ".join(failures), _posted_paths, proc.stdout, summary)
            )

    def test_transient_nudge_failure_is_in_progress_and_does_not_fail_the_run(self):
        """Tilapäinen send-message-virhe ei ole riski eikä menetys.

        Sandbox on RUNNING ja agentti finished. Jos send-message vastaa 409,
        seuraava kierros voi yrittää uudelleen. Ajon pitää pysyä vihreänä eikä
        uutta conversationia saa käynnistää.
        """
        import tempfile

        saved = dict(CONVERSATIONS)
        try:
            CONVERSATIONS.clear()
            CONVERSATIONS[TRANSIENT_NUDGE] = conversation(
                TRANSIENT_NUDGE,
                "org/transient",
                "2026-10-02T10:00:00Z",
                "RUNNING",
                "finished",
                OLD,
            )
            TRANSIENT_NUDGE_IDS.add(TRANSIENT_NUDGE)
            with tempfile.TemporaryDirectory() as tmp_dir:
                proc, summary = self._run_once(
                    tmp_dir,
                    dry_run=False,
                    extra_env={"OPENHANDS_FAIL_ON_RISK": "1"},
                )
        finally:
            CONVERSATIONS.clear()
            CONVERSATIONS.update(saved)
            TRANSIENT_NUDGE_IDS.discard(TRANSIENT_NUDGE)

        start_posts = [path for path in _posted_paths if "start-tasks" in path]
        failures = []
        for name, ok in (
            ("exit code 0 for a transient nudge", proc.returncode == 0),
            ("the outcome is nudge-retry", "nudge-retry" in proc.stdout),
            ("no replacement conversation is started", not start_posts),
            ("the summary lists it as in progress", "In progress (1)" in summary),
            ("the summary does not call it a risk", "At risk (0)" in summary),
        ):
            if not ok:
                failures.append(name)

        if failures:
            self.fail(
                "failed checks: %s\nposted: %s\n--- stdout ---\n%s\n--- summary ---\n%s"
                % (", ".join(failures), _posted_paths, proc.stdout, summary)
            )

    def test_repeated_transient_nudge_becomes_at_risk(self):
        """Kaksi peräkkäistä transienttia nudgea ei saa jäädä ikuisesti vihreäksi."""
        import tempfile

        saved = dict(CONVERSATIONS)
        try:
            CONVERSATIONS.clear()
            CONVERSATIONS[TRANSIENT_NUDGE] = conversation(
                TRANSIENT_NUDGE,
                "org/transient",
                "2026-10-02T10:00:00Z",
                "RUNNING",
                "finished",
                OLD,
            )
            TRANSIENT_NUDGE_IDS.add(TRANSIENT_NUDGE)
            with tempfile.TemporaryDirectory() as tmp_dir:
                state_path = str(pathlib.Path(tmp_dir) / "retry-state.json")
                env = {
                    "OPENHANDS_FAIL_ON_RISK": "1",
                    "OPENHANDS_STATE_FILE": state_path,
                    "OPENHANDS_RETRY_ALERT_AFTER": "2",
                    # Test escalation, not the persisted resume cooldown.
                    "OPENHANDS_RESUME_COOLDOWN": "0",
                }
                first_proc, first_summary = self._run_once(
                    tmp_dir, dry_run=False, extra_env=env
                )
                _posted_paths.clear()
                second_proc, second_summary = self._run_once(
                    tmp_dir, dry_run=False, extra_env=env
                )
                state_written = os.path.exists(state_path)
        finally:
            CONVERSATIONS.clear()
            CONVERSATIONS.update(saved)
            TRANSIENT_NUDGE_IDS.discard(TRANSIENT_NUDGE)

        start_posts = [path for path in _posted_paths if "start-tasks" in path]
        failures = []
        for name, ok in (
            ("the first retry stays green", first_proc.returncode == 0),
            ("the first run reports a retry", "nudge-retry" in first_proc.stdout),
            ("the first summary is in progress", "In progress (1)" in first_summary),
            ("the state file is written", state_written),
            ("the second retry fails the run", second_proc.returncode == 4),
            (
                "the second run reports a stuck retry",
                "nudge-retry-stuck" in second_proc.stdout,
            ),
            ("the second summary is at risk", "At risk (1)" in second_summary),
            ("no replacement conversation is started", not start_posts),
        ):
            if not ok:
                failures.append(name)

        if failures:
            self.fail(
                "failed checks: %s\nposted: %s\n--- first stdout ---\n%s\n"
                "--- second stdout ---\n%s\n--- second summary ---\n%s"
                % (
                    ", ".join(failures),
                    _posted_paths,
                    first_proc.stdout,
                    second_proc.stdout,
                    second_summary,
                )
            )

    def test_corrupt_state_is_reported_and_replaced(self):
        """Rikkinäinen state ei saa nollata eskalointia hiljaisesti."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp_dir:
            state_path = pathlib.Path(tmp_dir) / "retry-state.json"
            state_path.write_text("{not json", encoding="utf-8")
            env = {
                "OPENHANDS_STATE_FILE": str(state_path),
                "OPENHANDS_FAIL_ON_RISK": "1",
            }
            proc, summary = self._run_once(
                tmp_dir, dry_run=False, extra_env=env
            )
            state = json.loads(state_path.read_text(encoding="utf-8"))

        failures = []
        for name, ok in (
            ("the run fails as at risk", proc.returncode == 4),
            ("the state error is reported", "state-error" in proc.stdout),
            ("the summary lists the state error",
             "state-error" in summary and "At risk (" in summary),
            ("the state file is replaced", state.get("version") == 2),
        ):
            if not ok:
                failures.append(name)

        if failures:
            self.fail(
                "failed checks: %s\n--- stdout ---\n%s\n--- summary ---\n%s"
                % (", ".join(failures), proc.stdout, summary)
            )

    def test_resume_cooldown_persists_across_runs(self):
        """Toinen ajo cooldownin sisällä ei resumaa samaa sandboxia uudelleen."""
        import tempfile

        saved = dict(CONVERSATIONS)
        cid = "persist1-1111-2222-3333-444444444444"
        sandbox = "sandbox-" + cid[:8]
        try:
            CONVERSATIONS.clear()
            CONVERSATIONS[cid] = conversation(
                cid, "org/persist", "2026-10-02T10:00:00Z", "PAUSED", None, OLD
            )
            PAUSED_AFTER_RESUME_SANDBOXES.add(sandbox)
            with tempfile.TemporaryDirectory() as tmp_dir:
                state_path = str(pathlib.Path(tmp_dir) / "retry-state.json")
                env = {
                    "OPENHANDS_STATE_FILE": state_path,
                    "OPENHANDS_RESUME_COOLDOWN": "900",
                    "OPENHANDS_RESUME_WAIT_SECONDS": "1",
                    "OPENHANDS_RESUME_POLL_INTERVAL": "1",
                }
                first_proc, first_summary = self._run_once(
                    tmp_dir, dry_run=False, extra_env=env
                )
                _posted_paths.clear()
                second_proc, second_summary = self._run_once(
                    tmp_dir, dry_run=False, extra_env=env
                )
                state_text = pathlib.Path(state_path).read_text(encoding="utf-8")
        finally:
            CONVERSATIONS.clear()
            CONVERSATIONS.update(saved)
            PAUSED_AFTER_RESUME_SANDBOXES.discard(sandbox)

        failures = []
        for name, ok in (
            ("the first run resumes", "/resume" in first_proc.stdout
             or "resume poll" in first_proc.stdout),
            ("the first run reports resuming", "resuming" in first_proc.stdout),
            ("the first summary is in progress", "In progress (1)" in first_summary),
            ("the second run does not resume again",
             not any(path.endswith("/resume") for path in _posted_paths)),
            ("the second run still nudges the paused sandbox",
             "nudged" in second_proc.stdout),
            ("the persisted cooldown is visible in the state file",
             "last_resume" in state_text),
        ):
            if not ok:
                failures.append(name)

        if failures:
            self.fail(
                "failed checks: %s\n--- first stdout ---\n%s\n"
                "--- second stdout ---\n%s\n--- second summary ---\n%s"
                % (", ".join(failures), first_proc.stdout, second_proc.stdout,
                   second_summary)
            )

    def test_resumed_transient_nudge_failure_is_in_progress(self):
        """The 20:30 failure mode: resume succeeds, then the nudge times out."""
        import tempfile

        saved = dict(CONVERSATIONS)
        try:
            CONVERSATIONS.clear()
            CONVERSATIONS[TRANSIENT_RESUMED_NUDGE] = conversation(
                TRANSIENT_RESUMED_NUDGE,
                "org/resumed",
                "2026-10-02T10:00:00Z",
                "PAUSED",
                None,
                OLD,
            )
            TRANSIENT_NUDGE_IDS.add(TRANSIENT_RESUMED_NUDGE)
            with tempfile.TemporaryDirectory() as tmp_dir:
                proc, summary = self._run_once(
                    tmp_dir,
                    dry_run=False,
                    extra_env={
                        "OPENHANDS_FAIL_ON_RISK": "1",
                        "OPENHANDS_RESUME_WAIT_SECONDS": "10",
                        "OPENHANDS_RESUME_POLL_INTERVAL": "1",
                    },
                )
        finally:
            CONVERSATIONS.clear()
            CONVERSATIONS.update(saved)
            TRANSIENT_NUDGE_IDS.discard(TRANSIENT_RESUMED_NUDGE)

        start_posts = [path for path in _posted_paths if "start-tasks" in path]
        failures = []
        for name, ok in (
            ("exit code 0 for a resumed transient nudge", proc.returncode == 0),
            ("the outcome keeps the resumed prefix", "resumed->nudge-retry" in proc.stdout),
            ("no replacement conversation is started", not start_posts),
            ("the summary lists it as in progress", "In progress (1)" in summary),
            ("the summary does not call it a risk", "At risk (0)" in summary),
        ):
            if not ok:
                failures.append(name)

        if failures:
            self.fail(
                "failed checks: %s\nposted: %s\n--- stdout ---\n%s\n--- summary ---\n%s"
                % (", ".join(failures), _posted_paths, proc.stdout, summary)
            )

    def test_transient_resume_failure_is_in_progress_and_does_not_fail_the_run(self):
        """Tilapäinen resume-virhe ei ole pysyvä eikä kaada ajoa."""
        import tempfile

        saved = dict(CONVERSATIONS)
        sandbox = "sandbox-" + TRANSIENT_RESUME[:8]
        try:
            CONVERSATIONS.clear()
            CONVERSATIONS[TRANSIENT_RESUME] = conversation(
                TRANSIENT_RESUME,
                "org/resume",
                "2026-10-02T10:00:00Z",
                "PAUSED",
                None,
                OLD,
            )
            FAILING_RESUME_SANDBOXES.add(sandbox)
            with tempfile.TemporaryDirectory() as tmp_dir:
                proc, summary = self._run_once(
                    tmp_dir,
                    dry_run=False,
                    extra_env={"OPENHANDS_FAIL_ON_RISK": "1"},
                )
        finally:
            CONVERSATIONS.clear()
            CONVERSATIONS.update(saved)
            FAILING_RESUME_SANDBOXES.discard(sandbox)

        start_posts = [path for path in _posted_paths if "start-tasks" in path]
        failures = []
        for name, ok in (
            ("exit code 0 for a transient resume", proc.returncode == 0),
            ("the outcome is resume-retry", "resume-retry" in proc.stdout),
            ("no replacement conversation is started", not start_posts),
            ("the summary lists it as in progress", "In progress (1)" in summary),
            ("the summary does not call it a risk", "At risk (0)" in summary),
        ):
            if not ok:
                failures.append(name)

        if failures:
            self.fail(
                "failed checks: %s\nposted: %s\n--- stdout ---\n%s\n--- summary ---\n%s"
                % (", ".join(failures), _posted_paths, proc.stdout, summary)
            )

    def test_repeated_transient_resume_becomes_at_risk(self):
        """Kaksi peräkkäistä resume-retryä ei saa jäädä ikuisesti vihreäksi."""
        import tempfile

        saved = dict(CONVERSATIONS)
        sandbox = "sandbox-" + TRANSIENT_RESUME[:8]
        try:
            CONVERSATIONS.clear()
            CONVERSATIONS[TRANSIENT_RESUME] = conversation(
                TRANSIENT_RESUME,
                "org/resume",
                "2026-10-02T10:00:00Z",
                "PAUSED",
                None,
                OLD,
            )
            FAILING_RESUME_SANDBOXES.add(sandbox)
            with tempfile.TemporaryDirectory() as tmp_dir:
                state_path = str(pathlib.Path(tmp_dir) / "retry-state.json")
                env = {
                    "OPENHANDS_FAIL_ON_RISK": "1",
                    "OPENHANDS_STATE_FILE": state_path,
                    "OPENHANDS_RETRY_ALERT_AFTER": "2",
                    # Test escalation, not the persisted resume cooldown.
                    "OPENHANDS_RESUME_COOLDOWN": "0",
                }
                first_proc, first_summary = self._run_once(
                    tmp_dir, dry_run=False, extra_env=env
                )
                _posted_paths.clear()
                second_proc, second_summary = self._run_once(
                    tmp_dir, dry_run=False, extra_env=env
                )
        finally:
            CONVERSATIONS.clear()
            CONVERSATIONS.update(saved)
            FAILING_RESUME_SANDBOXES.discard(sandbox)

        start_posts = [path for path in _posted_paths if "start-tasks" in path]
        failures = []
        for name, ok in (
            ("the first resume retry stays green", first_proc.returncode == 0),
            ("the first run reports a retry", "resume-retry" in first_proc.stdout),
            ("the first summary is in progress", "In progress (1)" in first_summary),
            ("the second resume retry fails the run", second_proc.returncode == 4),
            (
                "the second run reports a stuck retry",
                "resume-retry-stuck" in second_proc.stdout,
            ),
            ("the second summary is at risk", "At risk (1)" in second_summary),
            ("no replacement conversation is started", not start_posts),
        ):
            if not ok:
                failures.append(name)

        if failures:
            self.fail(
                "failed checks: %s\nposted: %s\n--- first stdout ---\n%s\n"
                "--- second stdout ---\n%s\n--- second summary ---\n%s"
                % (
                    ", ".join(failures),
                    _posted_paths,
                    first_proc.stdout,
                    second_proc.stdout,
                    second_summary,
                )
            )

    def test_dry_run_does_not_touch_retry_state(self):
        """Dry run ei saa lukea eikä kirjoittaa retry-tilaa."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp_dir:
            state_path = pathlib.Path(tmp_dir) / "retry-state.json"
            before = '{"version": 1, "retry_streaks": {"keep": {"outcome": "nudge-retry", "count": 3}}}'
            state_path.write_text(before, encoding="utf-8")
            proc, summary = self._run_once(
                tmp_dir,
                dry_run=True,
                extra_env={"OPENHANDS_STATE_FILE": str(state_path)},
            )
            after = state_path.read_text(encoding="utf-8")

        failures = []
        for name, ok in (
            ("exit code 0", proc.returncode == 0),
            ("the state file is unchanged", after == before),
        ):
            if not ok:
                failures.append(name)

        if failures:
            self.fail(
                "failed checks: %s\n--- stdout ---\n%s\n--- summary ---\n%s"
                % (", ".join(failures), proc.stdout, summary)
            )

    def test_zero_retry_alert_after_is_rejected(self):
        """Nollakynnys poistaisi retryjen eskaloinnin kokonaan."""
        env = dict(os.environ, OPENHANDS_API_KEY="test-key")
        proc = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--once",
                "--retry-alert-after",
                "0",
            ],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("--retry-alert-after", proc.stderr)

    def test_probe_conversation_is_never_nudged(self):
        """Environment-probe ei saa tulla valituksi tai saada nudgea."""
        import tempfile

        saved = dict(CONVERSATIONS)
        try:
            CONVERSATIONS.clear()
            CONVERSATIONS[PROBE] = conversation(
                PROBE,
                "org/probe",
                "2026-10-03T10:00:00Z",
                "RUNNING",
                "finished",
                OLD,
                title="zz env probe - smoke test",
            )
            CONVERSATIONS[PROBE_REAL] = conversation(
                PROBE_REAL,
                "org/probe",
                "2026-10-02T10:00:00Z",
                "RUNNING",
                "finished",
                OLD,
                title="probe: keepalive",
            )
            with tempfile.TemporaryDirectory() as tmp_dir:
                proc, summary = self._run_once(tmp_dir, dry_run=False)
        finally:
            CONVERSATIONS.clear()
            CONVERSATIONS.update(saved)

        posts = list(_posted_paths)
        probe_posts = [path for path in posts if PROBE in path]
        real_posts = [path for path in posts if PROBE_REAL in path]
        failures = []
        for name, ok in (
            ("exit code 0", proc.returncode == 0),
            ("the probe gets no request", not probe_posts),
            ("the real conversation is nudged", bool(real_posts)),
            ("the probe is excluded by title prefix",
             "excluded by title prefix" in proc.stdout),
        ):
            if not ok:
                failures.append(name)

        if failures:
            self.fail(
                "failed checks: %s\nposted: %s\n--- stdout ---\n%s\n--- summary ---\n%s"
                % (", ".join(failures), posts, proc.stdout, summary)
            )


if __name__ == "__main__":
    unittest.main()
