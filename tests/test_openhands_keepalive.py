import importlib.util
import json
import os
import pathlib
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import requests


SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "openhands-keepalive.py"
SPEC = importlib.util.spec_from_file_location("openhands_keepalive", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class FakeRequests:
    def __init__(self, payload=None, error=None):
        self.payload = payload
        self.error = error

    def get(self, *args, **kwargs):
        if self.error:
            raise self.error
        return FakeResponse(self.payload)


class FailOnAttentionParsingTests(unittest.TestCase):
    def _parse(self, argv):
        with patch.object(sys, "argv", argv):
            return MODULE.parse_args()

    def test_environment_variable_enables_fail_on_attention(self):
        with patch.dict(
            os.environ, {"OPENHANDS_FAIL_ON_ATTENTION": "true"}, clear=True
        ):
            args = self._parse(["keepalive", "--once"])
        self.assertTrue(args.fail_on_attention)

    def test_environment_variable_defaults_to_false(self):
        with patch.dict(os.environ, {}, clear=True):
            args = self._parse(["keepalive", "--once"])
        self.assertFalse(args.fail_on_attention)

    def test_cli_flag_enables_fail_on_attention(self):
        with patch.dict(os.environ, {}, clear=True):
            args = self._parse(["keepalive", "--once", "--fail-on-attention"])
        self.assertTrue(args.fail_on_attention)


class ArgumentValidationTests(unittest.TestCase):
    def setUp(self):
        MODULE.VERBOSE = False
        self.addCleanup(setattr, MODULE, "VERBOSE", False)

    def _run_main_with_env(self, **overrides):
        env = {"OPENHANDS_API_KEY": "test-key"}
        env.update(overrides)
        with patch.dict(os.environ, env, clear=False):
            with patch.object(sys, "argv", ["keepalive", "--once"]):
                with self.assertRaises(SystemExit) as raised:
                    MODULE.main()
        self.assertEqual(raised.exception.code, 2)

    def test_empty_base_url_is_rejected(self):
        self._run_main_with_env(OPENHANDS_BASE_URL="")

    def test_non_http_base_url_is_rejected(self):
        self._run_main_with_env(OPENHANDS_BASE_URL="app.all-hands.dev")

    def test_uppercase_http_scheme_is_accepted(self):
        with patch.dict(
            os.environ,
            {
                "OPENHANDS_API_KEY": "test-key",
                "OPENHANDS_BASE_URL": "HTTPS://example.com",
            },
            clear=False,
        ):
            with patch.object(sys, "argv", ["keepalive", "--check-config"]):
                with patch("builtins.print"):
                    MODULE.main()

    def test_verbose_is_ignored_inside_github_actions(self):
        with patch.dict(
            os.environ,
            {
                "OPENHANDS_API_KEY": "test-key",
                "OPENHANDS_VERBOSE": "1",
                "GITHUB_ACTIONS": "true",
            },
            clear=False,
        ):
            with patch.object(sys, "argv", ["keepalive", "--check-config"]):
                with patch("builtins.print"):
                    MODULE.main()
        self.assertFalse(MODULE.VERBOSE)

    def test_verbose_is_kept_for_local_runs(self):
        with patch.dict(
            os.environ,
            {
                "OPENHANDS_API_KEY": "test-key",
                "OPENHANDS_VERBOSE": "1",
                "GITHUB_ACTIONS": "false",
            },
            clear=False,
        ):
            with patch.object(sys, "argv", ["keepalive", "--check-config"]):
                with patch("builtins.print"):
                    MODULE.main()
        self.assertTrue(MODULE.VERBOSE)

    def test_plain_http_remote_base_url_is_rejected(self):
        self._run_main_with_env(OPENHANDS_BASE_URL="http://example.com")

    def test_plain_http_loopback_base_url_is_accepted(self):
        with patch.dict(
            os.environ,
            {
                "OPENHANDS_API_KEY": "test-key",
                "OPENHANDS_BASE_URL": "http://127.0.0.1:8000",
            },
            clear=False,
        ):
            with patch.object(sys, "argv", ["keepalive", "--check-config"]):
                with patch("builtins.print"):
                    MODULE.main()

    def test_base_url_without_host_is_rejected(self):
        self._run_main_with_env(OPENHANDS_BASE_URL="https://")

    def test_invalid_base_url_port_is_rejected(self):
        self._run_main_with_env(OPENHANDS_BASE_URL="https://example.com:bad")

    def test_base_url_credentials_are_rejected(self):
        self._run_main_with_env(
            OPENHANDS_BASE_URL="https://user:secret@example.com"
        )

    def test_base_url_with_query_is_rejected(self):
        self._run_main_with_env(
            OPENHANDS_BASE_URL="https://example.com?token=1"
        )

    def test_base_url_with_fragment_is_rejected(self):
        self._run_main_with_env(
            OPENHANDS_BASE_URL="https://example.com#section"
        )

    def test_conversation_ids_are_deduplicated_case_insensitively(self):
        from types import SimpleNamespace

        args = SimpleNamespace(conversation_id=["ABC-123"])
        with patch.dict(
            os.environ,
            {"OPENHANDS_CONVERSATION_IDS": "abc-123, DEF-456"},
            clear=True,
        ):
            self.assertEqual(
                MODULE.resolve_conversation_ids(args),
                ["ABC-123", "DEF-456"],
            )

    def test_skip_ids_are_case_insensitive(self):
        with patch.dict(
            os.environ, {"OPENHANDS_SKIP_IDS": " ABC-123 , Def-456 "}
        ):
            self.assertEqual(
                MODULE.resolve_skip_ids(), {"abc-123", "def-456"}
            )

    def test_uppercase_skip_id_matches_a_lowercase_conversation(self):
        groups = MODULE.group_conversations_by_repository(
            [
                {
                    "id": "abc-123",
                    "selected_repository": "example-org/example-repo",
                    "sandbox_status": "RUNNING",
                }
            ],
            skip_ids={"ABC-123"},
        )
        self.assertEqual(groups, {})

    def test_invalid_skip_repository_is_rejected(self):
        self._run_main_with_env(OPENHANDS_SKIP_REPOSITORIES="owner/repo/extra")

    def test_valid_skip_repository_entries_are_accepted(self):
        self.assertEqual(
            MODULE.invalid_skip_repository_entries(
                " owner/repo/ , other/repo,"
            ),
            [],
        )

    def test_skip_repository_owner_wildcard_is_accepted(self):
        self.assertEqual(
            MODULE.invalid_skip_repository_entries("org/*, other/repo"),
            [],
        )

    def test_only_repository_invalid_entries_are_rejected(self):
        self.assertEqual(
            MODULE.invalid_only_repository_entries("owner/repo/extra, */repo"),
            ["owner/repo/extra", "*/repo"],
        )

    def test_only_repository_invalid_entry_aborts_main(self):
        self._run_main_with_env(OPENHANDS_ONLY_REPOSITORIES="owner/repo/extra")

    def test_skip_repository_partial_wildcard_is_rejected(self):
        self.assertEqual(
            MODULE.invalid_skip_repository_entries("org/re*po, */repo"),
            ["org/re*po", "*/repo"],
        )

    def test_skip_repository_entries_without_owner_are_rejected(self):
        self.assertEqual(
            MODULE.invalid_skip_repository_entries("owner/repo/extra,owner"),
            ["owner/repo/extra", "owner"],
        )

    def test_skip_repository_entries_with_inner_whitespace_are_rejected(self):
        self.assertEqual(
            MODULE.invalid_skip_repository_entries("owner /repo, owner/repo "),
            ["owner /repo"],
        )

    def test_zero_discover_limit_is_rejected(self):
        self._run_main_with_env(OPENHANDS_DISCOVER_LIMIT="0")

    def test_zero_discover_max_pages_is_rejected(self):
        self._run_main_with_env(OPENHANDS_DISCOVER_MAX_PAGES="0")

    def test_zero_poll_interval_is_rejected(self):
        self._run_main_with_env(OPENHANDS_POLL_INTERVAL="0")

    def test_negative_resume_cooldown_is_rejected(self):
        self._run_main_with_env(OPENHANDS_RESUME_COOLDOWN="-1")

    def test_zero_resume_wait_is_rejected(self):
        self._run_main_with_env(OPENHANDS_RESUME_WAIT_SECONDS="0")

    def test_zero_resume_poll_interval_is_rejected(self):
        self._run_main_with_env(OPENHANDS_RESUME_POLL_INTERVAL="0")

    def test_negative_run_budget_is_rejected(self):
        self._run_main_with_env(OPENHANDS_RUN_BUDGET_SECONDS="-1")

    def test_negative_repository_budget_is_rejected(self):
        self._run_main_with_env(OPENHANDS_REPOSITORY_BUDGET_SECONDS="-1")

    def test_repository_budget_cannot_exceed_run_budget(self):
        self._run_main_with_env(
            OPENHANDS_RUN_BUDGET_SECONDS="60",
            OPENHANDS_REPOSITORY_BUDGET_SECONDS="61",
        )

    def test_repository_budget_requires_once(self):
        with patch.dict(
            os.environ,
            {
                "OPENHANDS_API_KEY": "test-key",
                "OPENHANDS_REPOSITORY_BUDGET_SECONDS": "30",
            },
            clear=False,
        ):
            with patch.object(sys, "argv", ["keepalive"]):
                with self.assertRaises(SystemExit) as raised:
                    MODULE.main()
        self.assertEqual(raised.exception.code, 2)

    def test_non_numeric_integer_env_is_rejected(self):
        self._run_main_with_env(OPENHANDS_IDLE_TIMEOUT="fifteen minutes")

    def test_report_json_requires_once(self):
        with patch.dict(
            os.environ,
            {"OPENHANDS_API_KEY": "test-key", "OPENHANDS_REPORT_JSON": "report.json"},
            clear=False,
        ):
            with patch.object(sys, "argv", ["keepalive"]):
                with self.assertRaises(SystemExit) as raised:
                    MODULE.main()
        self.assertEqual(raised.exception.code, 2)


class ConfigCheckTests(unittest.TestCase):
    def test_check_config_prints_without_an_api_key(self):
        with patch.dict(os.environ, {}, clear=True):
            with patch.object(sys, "argv", ["keepalive", "--check-config"]):
                with patch("builtins.print") as printed:
                    MODULE.main()
        text = "\n".join(
            str(call.args[0]) for call in printed.call_args_list if call.args
        )
        self.assertIn("effective configuration", text)
        self.assertIn("api_key: missing", text)
        self.assertIn("nudge_threshold:", text)
        self.assertIn("seed_ids: 0", text)
        self.assertIn("skip_ids: 0", text)
        self.assertIn("skip_repositories: 0", text)
        self.assertIn("only_repositories: 0", text)
        self.assertIn("skip_title_prefixes: 4", text)


    def test_check_config_never_prints_configured_values(self):
        secrets = {
            "OPENHANDS_API_KEY": "super-secret-api-key",
            "OPENHANDS_CONVERSATION_IDS": "secret-seed-id",
            "OPENHANDS_SKIP_IDS": "secret-skip-id",
            "OPENHANDS_SKIP_REPOSITORIES": "secret-org/secret-repo",
            "OPENHANDS_ONLY_REPOSITORIES": "secret-org/only-repo",
            "OPENHANDS_SKIP_TITLE_PREFIXES": "secret-probe",
        }
        with patch.dict(os.environ, secrets, clear=True):
            with patch.object(sys, "argv", ["keepalive", "--check-config"]):
                with patch("builtins.print") as printed:
                    MODULE.main()
        text = "\n".join(
            str(call.args[0]) for call in printed.call_args_list if call.args
        )
        for value in secrets.values():
            self.assertNotIn(value, text)
        self.assertIn("api_key: set", text)
        self.assertIn("seed_ids: 1", text)
        self.assertIn("skip_ids: 1", text)
        self.assertIn("skip_repositories: 1", text)
        self.assertIn("only_repositories: 1", text)
        self.assertIn("skip_title_prefixes: 5", text)

    def test_check_config_counts_configured_lists(self):
        with patch.dict(
            os.environ,
            {
                "OPENHANDS_CONVERSATION_IDS": "seed-1,SEED-1,seed-2",
                "OPENHANDS_SKIP_IDS": "skip-1,SKIP-1",
                "OPENHANDS_SKIP_REPOSITORIES": "Org/One, org/two/",
                "OPENHANDS_SKIP_TITLE_PREFIXES": "probe-one,probe-two",
            },
            clear=True,
        ):
            with patch.object(sys, "argv", ["keepalive", "--check-config"]):
                with patch("builtins.print") as printed:
                    MODULE.main()
        text = "\n".join(
            str(call.args[0]) for call in printed.call_args_list if call.args
        )
        self.assertIn("seed_ids: 2", text)
        self.assertIn("skip_ids: 1", text)
        self.assertIn("skip_repositories: 2", text)
        self.assertIn("skip_title_prefixes: 6", text)


class FairRepositoryOrderTests(unittest.TestCase):
    def test_run_number_rotates_priority_without_changing_members(self):
        repositories = ["org/repo-c", "org/repo-a", "org/repo-b"]
        self.assertEqual(
            MODULE.fair_repository_order(repositories, run_number="0"),
            ["org/repo-a", "org/repo-b", "org/repo-c"],
        )
        self.assertEqual(
            MODULE.fair_repository_order(repositories, run_number="1"),
            ["org/repo-b", "org/repo-c", "org/repo-a"],
        )
        self.assertEqual(
            MODULE.fair_repository_order(repositories, run_number="2"),
            ["org/repo-c", "org/repo-a", "org/repo-b"],
        )

    def test_each_repository_gets_first_priority_within_one_full_rotation(self):
        repositories = ["org/repo-a", "org/repo-b", "org/repo-c", "org/repo-d"]
        first_repositories = [
            MODULE.fair_repository_order(repositories, run_number=seed)[0]
            for seed in range(len(repositories))
        ]
        self.assertEqual(set(first_repositories), set(repositories))

    def test_local_fallback_uses_fifteen_minute_bucket(self):
        repositories = ["org/repo-a", "org/repo-b", "org/repo-c"]
        first = MODULE.fair_repository_order(repositories, now=900 * 10)[0]
        next_bucket = MODULE.fair_repository_order(repositories, now=900 * 11)[0]
        self.assertNotEqual(first, next_bucket)

    def test_empty_and_single_repository_lists_are_stable(self):
        self.assertEqual(MODULE.fair_repository_order([]), [])
        self.assertEqual(
            MODULE.fair_repository_order(["org/repo-a"], run_number=99),
            ["org/repo-a"],
        )


class RecoveryIdempotencyTests(unittest.TestCase):
    def setUp(self):
        self.original_requests = MODULE.requests

    def tearDown(self):
        MODULE.requests = self.original_requests

    def test_recent_start_task_for_repository_blocks_replacement(self):
        MODULE.requests = FakeRequests({
            "items": [{
                "status": "WAITING_FOR_SANDBOX",
                "request": {"selected_repository": "akukuusisto/tradefoundry"},
            }]
        })
        self.assertTrue(
            MODULE.has_recent_start_task(
                "https://app.all-hands.dev",
                {},
                "akukuusisto/tradefoundry",
            )
        )

    def test_ready_start_task_is_also_treated_as_existing(self):
        MODULE.requests = FakeRequests({
            "items": [{
                "status": "READY",
                "app_conversation_id": "conv-1",
                "selected_repository": "akukuusisto/accounter",
            }]
        })
        self.assertTrue(
            MODULE.has_recent_start_task(
                "https://app.all-hands.dev",
                {},
                "akukuusisto/accounter",
            )
        )

    def test_unknown_in_progress_status_blocks_replacement(self):
        MODULE.requests = FakeRequests({
            "items": [{
                "status": "STARTING",
                "selected_repository": "akukuusisto/battleweave",
            }]
        })
        self.assertTrue(
            MODULE.has_recent_start_task(
                "https://app.all-hands.dev",
                {},
                "akukuusisto/battleweave",
            )
        )

    def test_terminal_start_task_does_not_block_replacement(self):
        MODULE.requests = FakeRequests({
            "items": [{
                "status": "ERROR",
                "selected_repository": "akukuusisto/battleweave",
            }]
        })
        self.assertFalse(
            MODULE.has_recent_start_task(
                "https://app.all-hands.dev",
                {},
                "akukuusisto/battleweave",
            )
        )

    def test_ready_without_conversation_does_not_block_replacement(self):
        MODULE.requests = FakeRequests({
            "items": [{
                "status": "READY",
                "selected_repository": "akukuusisto/battleweave",
            }]
        })
        self.assertFalse(
            MODULE.has_recent_start_task(
                "https://app.all-hands.dev",
                {},
                "akukuusisto/battleweave",
            )
        )

    def test_start_task_search_failure_fails_closed(self):
        MODULE.requests = FakeRequests(error=RuntimeError("network down"))
        self.assertTrue(
            MODULE.has_recent_start_task(
                "https://app.all-hands.dev",
                {},
                "akukuusisto/build-horizon-pilot",
            )
        )

    def test_start_task_repository_match_is_case_insensitive(self):
        MODULE.requests = FakeRequests({
            "items": [{
                "status": "WAITING_FOR_SANDBOX",
                "request": {"selected_repository": "Akukuusisto/TradeFoundry"},
            }]
        })
        self.assertTrue(
            MODULE.has_recent_start_task(
                "https://app.all-hands.dev",
                {},
                "akukuusisto/tradefoundry",
            )
        )


class RepositorySelectionTests(unittest.TestCase):
    def test_skip_repositories_resolves_optional_environment_secret(self):
        with patch.dict(
            "os.environ",
            {
                "OPENHANDS_SKIP_REPOSITORIES":
                    " example-org/skip-this-repo , ORG/example/ , , "
            },
        ):
            self.assertEqual(
                MODULE.resolve_skip_repositories(),
                {"example-org/skip-this-repo", "org/example"},
            )

    def test_only_repositories_resolves_optional_environment_secret(self):
        with patch.dict(
            "os.environ",
            {
                "OPENHANDS_ONLY_REPOSITORIES":
                    " Example-Org/One , other-org/*/ , , "
            },
        ):
            self.assertEqual(
                MODULE.resolve_only_repositories(),
                {"example-org/one", "other-org/*"},
            )

    def test_only_repositories_excludes_unlisted_repositories(self):
        excluded = set()
        groups = MODULE.group_conversations_by_repository(
            [
                {"id": "allowed", "selected_repository": "org/allowed"},
                {"id": "other", "selected_repository": "org/other"},
                {"id": "outside", "selected_repository": "other/allowed"},
            ],
            only_repositories={"ORG/ALLOWED"},
            excluded_repositories=excluded,
        )
        self.assertEqual(groups["org/allowed"][0]["id"], "allowed")
        self.assertEqual(
            excluded, {"org/other", "other/allowed"}
        )

    def test_skip_repository_wins_over_allowlist(self):
        excluded = set()
        groups = MODULE.group_conversations_by_repository(
            [
                {"id": "one", "selected_repository": "org/one"},
                {"id": "two", "selected_repository": "org/two"},
            ],
            only_repositories={"org/*"},
            skip_repositories={"org/one"},
            excluded_repositories=excluded,
        )
        self.assertEqual(set(groups), {"org/two"})
        self.assertEqual(excluded, {"org/one"})

    def test_only_repositories_owner_wildcard_keeps_the_whole_owner(self):
        excluded = set()
        groups = MODULE.group_conversations_by_repository(
            [
                {"id": "one", "selected_repository": "org/one"},
                {"id": "two", "selected_repository": "org/two"},
                {"id": "other", "selected_repository": "other/one"},
            ],
            only_repositories={"org/*"},
            excluded_repositories=excluded,
        )
        self.assertEqual(set(groups), {"org/one", "org/two"})
        self.assertEqual(excluded, {"other/one"})

    def test_skip_repository_owner_wildcard_excludes_every_repo_under_it(self):
        excluded = set()
        groups = MODULE.group_conversations_by_repository(
            [
                {
                    "id": "skip-a",
                    "selected_repository": "Example-Org/one",
                },
                {
                    "id": "skip-b",
                    "selected_repository": "example-org/two",
                },
                {
                    "id": "keep",
                    "selected_repository": "other-org/one",
                },
            ],
            skip_repositories={"EXAMPLE-ORG/*"},
            excluded_repositories=excluded,
        )
        self.assertEqual(
            excluded, {"example-org/one", "example-org/two"}
        )
        self.assertNotIn("example-org/one", groups)
        self.assertNotIn("example-org/two", groups)
        self.assertEqual(groups["other-org/one"][0]["id"], "keep")

    def test_skip_repository_wildcard_only_matches_a_whole_owner(self):
        self.assertTrue(
            MODULE.is_repository_skipped("Org/Repo", {"ORG/*"})
        )
        self.assertFalse(
            MODULE.is_repository_skipped("other/repo", {"org/*"})
        )
        self.assertFalse(
            MODULE.is_repository_skipped("org/repo", {"org/re*"})
        )

    def test_skip_repository_excludes_all_conversations_case_insensitively(self):
        excluded = set()
        groups = MODULE.group_conversations_by_repository(
            [
                {
                    "id": "excluded-old",
                    "selected_repository": "example-org/skip-this-repo",
                    "created_at": "2026-10-01T10:00:00Z",
                    "sandbox_status": "RUNNING",
                },
                {
                    "id": "excluded-new",
                    "selected_repository": "example-org/skip-this-repo",
                    "created_at": "2026-10-03T10:00:00Z",
                    "sandbox_status": "RUNNING",
                },
                {
                    "id": "kept",
                    "selected_repository": "example-org/keep-this-repo",
                    "created_at": "2026-10-02T10:00:00Z",
                    "sandbox_status": "PAUSED",
                },
            ],
            skip_repositories={" EXAMPLE-ORG/SKIP-THIS-REPO/ "},
            excluded_repositories=excluded,
        )
        self.assertEqual(excluded, {"example-org/skip-this-repo"})
        self.assertNotIn("example-org/skip-this-repo", groups)
        self.assertEqual(
            groups["example-org/keep-this-repo"][0]["id"], "kept"
        )

    def test_probe_conversations_are_excluded_from_repository_groups(self):
        excluded_probe_ids = set()
        groups = MODULE.group_conversations_by_repository([
            {
                "id": "probe",
                "selected_repository": "example-org/example-repo",
                "title": "zz env probe - smoke test",
                "created_at": "2026-10-15T08:00:00Z",
                "sandbox_status": "RUNNING",
                "execution_status": "running",
            },
            {
                "id": "real-agent",
                "selected_repository": "example-org/example-repo",
                "title": "example-repo: keepalive",
                "created_at": "2026-10-14T08:00:00Z",
                "sandbox_status": "RUNNING",
                "execution_status": "running",
            },
        ], excluded_probe_ids=excluded_probe_ids)
        self.assertEqual(list(groups), ["example-org/example-repo"])
        self.assertEqual(
            [item["id"] for item in groups["example-org/example-repo"]],
            ["real-agent"],
        )
        self.assertEqual(excluded_probe_ids, {"probe"})

    def test_probe_prefix_requires_a_word_boundary(self):
        groups = MODULE.group_conversations_by_repository([
            {
                "id": "not-a-probe",
                "selected_repository": "example-org/example-repo",
                "title": "zz env probes are useful",
                "created_at": "2026-10-15T08:00:00Z",
                "sandbox_status": "RUNNING",
            },
        ])
        self.assertEqual(
            [item["id"] for item in groups["example-org/example-repo"]],
            ["not-a-probe"],
        )

    def test_empty_probe_prefix_list_disables_filtering(self):
        groups = MODULE.group_conversations_by_repository(
            [
                {
                    "id": "probe",
                    "selected_repository": "example-org/example-repo",
                    "title": "zz env probe - smoke test",
                    "created_at": "2026-10-15T08:00:00Z",
                    "sandbox_status": "RUNNING",
                },
            ],
            skip_title_prefixes=(),
        )
        self.assertEqual(
            [item["id"] for item in groups["example-org/example-repo"]],
            ["probe"],
        )

    def test_custom_probe_prefixes_come_from_the_environment(self):
        with patch.dict(
            "os.environ",
            {"OPENHANDS_SKIP_TITLE_PREFIXES": "zz smoke, test harness"},
        ):
            groups = MODULE.group_conversations_by_repository([
                {
                    "id": "smoke",
                    "selected_repository": "example-org/example-repo",
                    "title": "zz smoke: api check",
                    "created_at": "2026-10-15T08:00:00Z",
                    "sandbox_status": "RUNNING",
                },
                {
                    "id": "harness",
                    "selected_repository": "example-org/example-repo",
                    "title": "test harness (temporary)",
                    "created_at": "2026-10-14T08:00:00Z",
                    "sandbox_status": "RUNNING",
                },
                {
                    "id": "real-agent",
                    "selected_repository": "example-org/example-repo",
                    "title": "example-repo: keepalive",
                    "created_at": "2026-10-13T08:00:00Z",
                    "sandbox_status": "RUNNING",
                },
            ])
        self.assertEqual(
            [item["id"] for item in groups["example-org/example-repo"]],
            ["real-agent"],
        )

    def test_main_succeeds_when_all_discovered_repositories_are_excluded(self):
        from types import SimpleNamespace

        args = SimpleNamespace(
            once=True,
            run_budget=0,
            base_url="https://app.all-hands.dev",
            idle_timeout=900,
            min_nudge_interval=900,
            max_stalled_nudges=4,
            verbose=False,
        )

        def collect_groups(*_args, excluded_repositories=None, **_kwargs):
            excluded_repositories.add("example-org/skip-this-repo")
            return {}, True

        with patch.dict("os.environ", {"OPENHANDS_API_KEY": "test-key"}):
            with patch.object(MODULE, "parse_args", return_value=args):
                with patch.object(MODULE, "resolve_conversation_ids", return_value=[]):
                    with patch.object(MODULE, "resolve_skip_ids", return_value=set()):
                        with patch.object(
                            MODULE,
                            "resolve_skip_repositories",
                            return_value={"example-org/skip-this-repo"},
                        ):
                            with patch.object(
                                MODULE,
                                "collect_conversation_groups",
                                side_effect=collect_groups,
                            ):
                                with patch.object(MODULE, "write_step_summary") as summary:
                                    MODULE.main()
        summary.assert_called_once_with([], 1, 0)

    def test_incomplete_discovery_with_only_excluded_repos_fails_on_risk(self):
        from types import SimpleNamespace

        args = SimpleNamespace(
            once=True,
            run_budget=0,
            base_url="https://app.all-hands.dev",
            idle_timeout=900,
            min_nudge_interval=900,
            max_stalled_nudges=4,
            verbose=False,
            discover=True,
            fail_on_risk=True,
        )

        def collect_groups(*_args, excluded_repositories=None, **_kwargs):
            excluded_repositories.add("example-org/skip-this-repo")
            return {}, False

        with patch.dict("os.environ", {"OPENHANDS_API_KEY": "test-key"}):
            with patch.object(MODULE, "parse_args", return_value=args):
                with patch.object(MODULE, "resolve_conversation_ids", return_value=[]):
                    with patch.object(MODULE, "resolve_skip_ids", return_value=set()):
                        with patch.object(
                            MODULE,
                            "resolve_skip_repositories",
                            return_value={"example-org/skip-this-repo"},
                        ):
                            with patch.object(
                                MODULE,
                                "collect_conversation_groups",
                                side_effect=collect_groups,
                            ):
                                with patch.object(MODULE, "write_step_summary") as summary:
                                    with self.assertRaises(SystemExit) as raised:
                                        MODULE.main()
        self.assertEqual(raised.exception.code, 4)
        summary.assert_called_once_with(
            [("", "", "discovery-incomplete")], 1, 0
        )

    def test_main_succeeds_when_only_probes_remain(self):
        from types import SimpleNamespace

        args = SimpleNamespace(
            once=True,
            run_budget=0,
            base_url="https://app.all-hands.dev",
            idle_timeout=900,
            min_nudge_interval=900,
            max_stalled_nudges=4,
            verbose=False,
        )

        def collect_groups(*_args, excluded_probe_ids=None, **_kwargs):
            excluded_probe_ids.add("probe")
            return {}, True

        with patch.dict("os.environ", {"OPENHANDS_API_KEY": "test-key"}):
            with patch.object(MODULE, "parse_args", return_value=args):
                with patch.object(MODULE, "resolve_conversation_ids", return_value=[]):
                    with patch.object(MODULE, "resolve_skip_ids", return_value=set()):
                        with patch.object(
                            MODULE,
                            "resolve_skip_repositories",
                            return_value=set(),
                        ):
                            with patch.object(
                                MODULE,
                                "collect_conversation_groups",
                                side_effect=collect_groups,
                            ):
                                with patch.object(MODULE, "write_step_summary") as summary:
                                    MODULE.main()
        summary.assert_called_once_with([], 0, 1)

    def test_only_newest_conversation_is_canonical_per_repository(self):
        groups = MODULE.group_conversations_by_repository([
            {"id":"old","selected_repository":"akukuusisto/tradefoundry","created_at":"2026-10-01T10:00:00Z","sandbox_status":"RUNNING"},
            {"id":"new","selected_repository":"akukuusisto/tradefoundry","created_at":"2026-10-03T10:00:00Z","sandbox_status":"RUNNING"},
            {"id":"other","selected_repository":"akukuusisto/accounter","created_at":"2026-10-02T10:00:00Z","sandbox_status":"PAUSED"},
        ])
        latest = MODULE.select_latest_per_repository(groups)
        self.assertEqual(latest["akukuusisto/tradefoundry"]["id"], "new")
        self.assertEqual(latest["akukuusisto/accounter"]["id"], "other")

    def test_case_variant_repositories_share_one_canonical_group(self):
        groups = MODULE.group_conversations_by_repository([
            {"id": "old", "selected_repository": "Akukuusisto/TradeFoundry",
             "created_at": "2026-10-01T10:00:00Z", "sandbox_status": "RUNNING"},
            {"id": "new", "selected_repository": "akukuusisto/tradefoundry",
             "created_at": "2026-10-03T10:00:00Z", "sandbox_status": "RUNNING"},
        ])
        self.assertEqual(list(groups), ["akukuusisto/tradefoundry"])
        self.assertEqual(
            [candidate["id"] for candidate in groups["akukuusisto/tradefoundry"]],
            ["new", "old"],
        )
        latest = MODULE.select_latest_per_repository(groups)
        self.assertEqual(latest["akukuusisto/tradefoundry"]["id"], "new")

    def test_newest_error_prefers_older_usable_conversation(self):
        groups = MODULE.group_conversations_by_repository([
            {"id": "older-running", "selected_repository": "org/example",
             "created_at": "2026-10-01T10:00:00Z", "sandbox_status": "RUNNING"},
            {"id": "newer-error", "selected_repository": "org/example",
             "created_at": "2026-10-03T10:00:00Z", "sandbox_status": "ERROR"},
        ])
        selected = MODULE.select_latest_per_repository(groups)
        self.assertEqual(selected["org/example"]["id"], "older-running")

    def test_created_at_not_updated_at_defines_newest(self):
        groups = MODULE.group_conversations_by_repository([
            {"id":"older-created","selected_repository":"akukuusisto/accounter","created_at":"2026-10-01T10:00:00Z","updated_at":"2026-10-03T10:00:00Z","sandbox_status":"RUNNING"},
            {"id":"newer-created","selected_repository":"akukuusisto/accounter","created_at":"2026-10-02T10:00:00Z","updated_at":"2026-10-02T10:30:00Z","sandbox_status":"RUNNING"},
        ])
        latest = MODULE.select_latest_per_repository(groups)
        self.assertEqual(latest["akukuusisto/accounter"]["id"], "newer-created")

    def test_missing_latest_keeps_older_candidate_available_for_fallback(self):
        groups = MODULE.group_conversations_by_repository([
            {"id":"old","selected_repository":"akukuusisto/build-horizon-pilot","created_at":"2026-10-01T10:00:00Z","sandbox_status":"RUNNING"},
            {"id":"new","selected_repository":"akukuusisto/build-horizon-pilot","created_at":"2026-10-03T10:00:00Z","sandbox_status":"MISSING"},
        ])
        candidates = groups["akukuusisto/build-horizon-pilot"]
        self.assertEqual(candidates[0]["id"], "new")
        self.assertEqual(candidates[1]["id"], "old")

    def test_known_missing_older_conversations_are_skipped(self):
        groups = MODULE.group_conversations_by_repository([
            {"id":"oldest","selected_repository":"akukuusisto/ridekernel-explore","created_at":"2026-10-01T10:00:00Z","sandbox_status":"MISSING"},
            {"id":"older","selected_repository":"akukuusisto/ridekernel-explore","created_at":"2026-10-02T10:00:00Z","sandbox_status":"PAUSED"},
            {"id":"new","selected_repository":"akukuusisto/ridekernel-explore","created_at":"2026-10-03T10:00:00Z","sandbox_status":"MISSING"},
        ])
        candidates = groups["akukuusisto/ridekernel-explore"]
        reusable = next(c["id"] for c in candidates[1:] if c["sandbox_status"] != "MISSING")
        self.assertEqual(reusable, "older")


class NudgeRecoveryTests(unittest.TestCase):
    def _args(self, **overrides):
        from types import SimpleNamespace
        values = dict(
            dry_run=False,
            nudge="continue",
            nudge_mode="loop",
            no_done_check=True,
            resume_cooldown=900,
            resume_wait_seconds=90,
            resume_poll_interval=5,
            idle_timeout=900,
            min_nudge_interval=900,
            max_stalled_nudges=4,
            run_budget=420,
            fail_on_attention=False,
            verbose=False,
        )
        values.update(overrides)
        return SimpleNamespace(**values)

    def test_send_nudge_function_exists_and_supports_dry_run(self):
        self.assertTrue(callable(MODULE.send_nudge))
        self.assertEqual(
            MODULE.send_nudge(
                "https://app.all-hands.dev",
                {},
                "conversation-1",
                "continue",
                True,
            ),
            MODULE.NUDGE_SENT,
        )

    def _classify_nudge_failure(self, result):
        conversation = {
            "sandbox_status": "RUNNING",
            "execution_status": "finished",
            "updated_at": "2026-10-01T10:00:00Z",
            "title": "idle agent",
            "sandbox_id": "sandbox-1",
        }
        with patch.object(MODULE, "get_conversation", return_value=conversation):
            with patch.object(
                MODULE,
                "latest_activity_ts",
                return_value=MODULE.time.time() - 3600,
            ):
                with patch.object(MODULE, "send_nudge", return_value=result):
                    return MODULE.check_conversation(
                        "https://app.all-hands.dev",
                        {},
                        "conversation-1",
                        self._args(),
                        {
                            "nudges": {},
                            "last_resume": {},
                            "new_conversations": set(),
                        },
                    )

    def test_transient_nudge_failure_is_in_progress_not_risk(self):
        outcome = self._classify_nudge_failure(MODULE.NUDGE_TRANSIENT)
        self.assertEqual(outcome, "nudge-retry")
        self.assertTrue(
            MODULE.outcome_matches(outcome, MODULE.IN_PROGRESS_OUTCOMES)
        )
        self.assertFalse(MODULE.outcome_matches(outcome, MODULE.AT_RISK_OUTCOMES))

    def test_permanent_nudge_failure_is_at_risk(self):
        outcome = self._classify_nudge_failure(MODULE.NUDGE_PERMANENT)
        self.assertEqual(outcome, "nudge-failed")
        self.assertTrue(MODULE.outcome_matches(outcome, MODULE.AT_RISK_OUTCOMES))
        self.assertFalse(
            MODULE.outcome_matches(outcome, MODULE.IN_PROGRESS_OUTCOMES)
        )

    def test_sandbox_error_still_gets_nudged(self):
        original_get = MODULE.get_conversation
        original_activity = MODULE.latest_activity_ts
        original_nudge = MODULE.send_nudge
        try:
            MODULE.get_conversation = lambda *args: {
                "sandbox_status": "ERROR",
                "execution_status": "error",
                "updated_at": "2026-10-01T10:00:00Z",
                "title": "failed agent",
                "sandbox_id": "sandbox-1",
            }
            MODULE.latest_activity_ts = lambda *args: MODULE.time.time() - 3600
            calls = []
            MODULE.send_nudge = lambda *args: calls.append(args) or MODULE.NUDGE_SENT

            outcome = MODULE.check_conversation(
                "https://app.all-hands.dev",
                {},
                "conversation-1",
                self._args(),
                {"nudges": {}, "last_resume": {}, "new_conversations": set()},
            )

            self.assertEqual(outcome, "nudged")
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][2], "conversation-1")
        finally:
            MODULE.get_conversation = original_get
            MODULE.latest_activity_ts = original_activity
            MODULE.send_nudge = original_nudge

    def test_unrecognized_execution_status_is_at_risk(self):
        original_get = MODULE.get_conversation
        original_activity = MODULE.latest_activity_ts
        try:
            MODULE.get_conversation = lambda *args: {
                "sandbox_status": "RUNNING",
                "execution_status": "mystery",
                "updated_at": "2026-10-01T10:00:00Z",
                "title": "agent",
                "sandbox_id": "sandbox-1",
            }
            MODULE.latest_activity_ts = lambda *args: MODULE.time.time() - 3600
            outcome = MODULE.check_conversation(
                "https://app.all-hands.dev",
                {},
                "conversation-1",
                self._args(),
                {"nudges": {}, "last_resume": {}, "new_conversations": set()},
            )
        finally:
            MODULE.get_conversation = original_get
            MODULE.latest_activity_ts = original_activity
        self.assertEqual(outcome, "idle-unknown")
        self.assertTrue(MODULE.outcome_matches(outcome, MODULE.AT_RISK_OUTCOMES))

    def test_sandbox_error_nudged_when_idle_time_unknown(self):
        """ERROR/error with unmeasurable idle must still be nudged (not idle-unknown)."""
        original_get = MODULE.get_conversation
        original_activity = MODULE.latest_activity_ts
        original_nudge = MODULE.send_nudge
        try:
            MODULE.get_conversation = lambda *args: {
                "sandbox_status": "ERROR",
                "execution_status": "error",
                "updated_at": "",
                "title": "failed agent",
                "sandbox_id": "sandbox-1",
            }
            MODULE.latest_activity_ts = lambda *args: 0.0
            calls = []
            MODULE.send_nudge = lambda *args: calls.append(args) or MODULE.NUDGE_SENT

            outcome = MODULE.check_conversation(
                "https://app.all-hands.dev",
                {},
                "conversation-1",
                self._args(),
                {"nudges": {}, "last_resume": {}, "new_conversations": set()},
            )

            self.assertEqual(outcome, "nudged")
            self.assertEqual(len(calls), 1)
        finally:
            MODULE.get_conversation = original_get
            MODULE.latest_activity_ts = original_activity
            MODULE.send_nudge = original_nudge

    def test_finished_nudged_when_idle_time_unknown(self):
        original_get = MODULE.get_conversation
        original_activity = MODULE.latest_activity_ts
        original_nudge = MODULE.send_nudge
        try:
            MODULE.get_conversation = lambda *args: {
                "sandbox_status": "RUNNING",
                "execution_status": "finished",
                "updated_at": "",
                "title": "finished agent",
                "sandbox_id": "sandbox-2",
            }
            MODULE.latest_activity_ts = lambda *args: 0.0
            calls = []
            MODULE.send_nudge = lambda *args: calls.append(args) or MODULE.NUDGE_SENT

            outcome = MODULE.check_conversation(
                "https://app.all-hands.dev",
                {},
                "conversation-2",
                self._args(),
                {"nudges": {}, "last_resume": {}, "new_conversations": set()},
            )

            self.assertEqual(outcome, "nudged")
            self.assertEqual(len(calls), 1)
        finally:
            MODULE.get_conversation = original_get
            MODULE.latest_activity_ts = original_activity
            MODULE.send_nudge = original_nudge

    def test_running_sandbox_with_paused_execution_is_nudged(self):
        """A live sandbox with a paused execution is stopped, not healthy/unknown."""
        original_get = MODULE.get_conversation
        original_activity = MODULE.latest_activity_ts
        original_nudge = MODULE.send_nudge
        try:
            MODULE.get_conversation = lambda *args: {
                "sandbox_status": "RUNNING",
                "execution_status": "paused",
                "updated_at": "2026-10-01T10:00:00Z",
                "title": "paused agent",
                "sandbox_id": "sandbox-paused-exec",
            }
            MODULE.latest_activity_ts = lambda *args: MODULE.time.time() - 3600
            calls = []
            MODULE.send_nudge = lambda *args: calls.append(args) or MODULE.NUDGE_SENT

            outcome = MODULE.check_conversation(
                "https://app.all-hands.dev",
                {},
                "conversation-paused-exec",
                self._args(),
                {"nudges": {}, "last_resume": {}, "new_conversations": set()},
            )

            self.assertEqual(outcome, "nudged")
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][2], "conversation-paused-exec")
        finally:
            MODULE.get_conversation = original_get
            MODULE.latest_activity_ts = original_activity
            MODULE.send_nudge = original_nudge

    def test_sandbox_missing_does_not_nudge(self):
        original_get = MODULE.get_conversation
        original_events = MODULE.fetch_recent_events
        original_nudge = MODULE.send_nudge
        try:
            MODULE.get_conversation = lambda *args: {
                "sandbox_status": "MISSING",
                "execution_status": "error",
            }
            MODULE.fetch_recent_events = lambda *args, **kwargs: []
            def fail_nudge(*args, **kwargs):
                self.fail("MISSING sandbox must not receive a nudge")
            MODULE.send_nudge = fail_nudge

            outcome = MODULE.check_conversation(
                "https://app.all-hands.dev",
                {},
                "conversation-1",
                self._args(),
                {"nudges": {}, "last_resume": {}, "new_conversations": set()},
            )

            self.assertEqual(outcome, "sandbox-missing")
        finally:
            MODULE.get_conversation = original_get
            MODULE.fetch_recent_events = original_events
            MODULE.send_nudge = original_nudge

    def test_missing_sandbox_fallback_waits_for_resumed_paused_conversation(self):
        original_resume = MODULE.try_resume
        original_wait = MODULE.wait_for_resumed_sandbox
        original_check = MODULE.check_conversation
        try:
            calls = []
            MODULE.try_resume = lambda *args: calls.append("resume") or MODULE.RESUME_OK
            MODULE.wait_for_resumed_sandbox = (
                lambda *args, **kwargs: calls.append("wait") or MODULE.WAIT_RUNNING
            )
            MODULE.check_conversation = lambda *args: calls.append("check") or "nudged"

            from types import SimpleNamespace
            args = SimpleNamespace(
                dry_run=False,
                discover_limit=50,
                nudge="continue",
                resume_wait_seconds=90,
                resume_poll_interval=5,
            )
            state = {"nudges": {}, "last_resume": {}, "new_conversations": set()}
            candidates = [
                {"id": "canonical", "sandbox_status": "MISSING"},
                {"id": "older", "sandbox_status": "PAUSED", "sandbox_id": "sandbox-older"},
            ]

            cid, outcome = MODULE.recover_repository_after_loss(
                "https://app.all-hands.dev", {}, "akukuusisto/battleweave",
                candidates, args, state,
            )

            self.assertEqual(cid, "older")
            self.assertEqual(outcome, "nudged")
            self.assertEqual(calls, ["resume", "wait", "check"])
        finally:
            MODULE.try_resume = original_resume
            MODULE.wait_for_resumed_sandbox = original_wait
            MODULE.check_conversation = original_check

    def test_fallback_skips_missing_candidate_and_reuses_running_one(self):
        original_resume = MODULE.try_resume
        original_check = MODULE.check_conversation
        try:
            checked = []
            MODULE.try_resume = lambda *args: self.fail(
                "a running fallback must not be resumed"
            )
            MODULE.check_conversation = (
                lambda *args: checked.append(args[2]) or "nudged"
            )
            state = {"nudges": {}, "last_resume": {}, "new_conversations": set()}
            candidates = [
                {"id": "canonical", "sandbox_status": "MISSING"},
                {"id": "dead-older", "sandbox_status": "MISSING"},
                {"id": "running-older", "sandbox_status": "RUNNING"},
            ]

            cid, outcome = MODULE.recover_repository_after_loss(
                "https://app.all-hands.dev",
                {},
                "akukuusisto/battleweave",
                candidates,
                keepalive_args(),
                state,
            )

            self.assertEqual((cid, outcome), ("running-older", "nudged"))
            self.assertEqual(checked, ["running-older"])
        finally:
            MODULE.try_resume = original_resume
            MODULE.check_conversation = original_check

    def test_fallback_continues_after_recovery_outcome(self):
        original_resume = MODULE.try_resume
        original_check = MODULE.check_conversation
        try:
            checked = []

            def fake_check(base_url, headers, cid, args, state):
                checked.append(cid)
                return "not-found" if cid == "broken-older" else "nudged"

            MODULE.try_resume = lambda *args: self.fail(
                "a running fallback must not be resumed"
            )
            MODULE.check_conversation = fake_check
            state = {"nudges": {}, "last_resume": {}, "new_conversations": set()}
            candidates = [
                {"id": "canonical", "sandbox_status": "MISSING"},
                {"id": "broken-older", "sandbox_status": "RUNNING"},
                {"id": "healthy-older", "sandbox_status": "RUNNING"},
            ]

            cid, outcome = MODULE.recover_repository_after_loss(
                "https://app.all-hands.dev",
                {},
                "akukuusisto/battleweave",
                candidates,
                keepalive_args(),
                state,
            )

            self.assertEqual((cid, outcome), ("healthy-older", "nudged"))
            self.assertEqual(checked, ["broken-older", "healthy-older"])
        finally:
            MODULE.try_resume = original_resume
            MODULE.check_conversation = original_check

    def test_fallback_replaces_when_every_candidate_needs_recovery(self):
        original_resume = MODULE.try_resume
        original_check = MODULE.check_conversation
        original_recent = MODULE.has_recent_start_task
        original_start = MODULE.start_conversation
        try:
            checked = []
            MODULE.try_resume = lambda *args: self.fail(
                "a running fallback must not be resumed"
            )
            MODULE.check_conversation = (
                lambda *args: checked.append(args[2]) or "not-found"
            )
            MODULE.has_recent_start_task = lambda *args, **kwargs: False
            MODULE.start_conversation = lambda *args, **kwargs: "new"
            state = {"nudges": {}, "last_resume": {}, "new_conversations": set()}
            candidates = [
                {"id": "canonical", "sandbox_status": "MISSING"},
                {"id": "broken-older", "sandbox_status": "RUNNING"},
                {"id": "also-broken", "sandbox_status": "RUNNING"},
            ]

            cid, outcome = MODULE.recover_repository_after_loss(
                "https://app.all-hands.dev",
                {},
                "akukuusisto/battleweave",
                candidates,
                keepalive_args(),
                state,
            )

            self.assertEqual((cid, outcome), ("new", "sandbox-replaced"))
            self.assertEqual(checked, ["broken-older", "also-broken"])
            self.assertEqual(state["new_conversations"], {"new"})
        finally:
            MODULE.try_resume = original_resume
            MODULE.check_conversation = original_check
            MODULE.has_recent_start_task = original_recent
            MODULE.start_conversation = original_start

    def test_fallback_resume_respects_cooldown(self):
        original_resume = MODULE.try_resume
        original_recent = MODULE.has_recent_start_task
        try:
            calls = []
            MODULE.try_resume = (
                lambda *args: calls.append("resume") or MODULE.RESUME_OK
            )
            MODULE.has_recent_start_task = lambda *args, **kwargs: True
            from types import SimpleNamespace
            args = SimpleNamespace(
                dry_run=False,
                discover_limit=50,
                nudge="continue",
                resume_cooldown=900,
                resume_wait_seconds=90,
                resume_poll_interval=5,
            )
            key = MODULE.retry_state_key("older")
            state = {
                "nudges": {},
                "last_resume": {key: MODULE.time.time() - 10},
                "new_conversations": set(),
            }
            candidates = [
                {"id": "canonical", "sandbox_status": "MISSING"},
                {"id": "older", "sandbox_status": "PAUSED", "sandbox_id": "sandbox-older"},
            ]

            cid, outcome = MODULE.recover_repository_after_loss(
                "https://app.all-hands.dev", {}, "akukuusisto/battleweave",
                candidates, args, state,
            )

            self.assertEqual((cid, outcome), ("", "replacement-start-skipped"))
            self.assertEqual(calls, [])
            self.assertIn(key, state["resume_keep"])
        finally:
            MODULE.try_resume = original_resume
            MODULE.has_recent_start_task = original_recent

    def test_fallback_cooldown_does_not_start_a_replacement(self):
        original_recent = MODULE.has_recent_start_task
        original_start = MODULE.start_conversation
        try:
            MODULE.has_recent_start_task = lambda *args, **kwargs: False
            MODULE.start_conversation = lambda *args, **kwargs: self.fail(
                "cooldown must wait instead of replacing the conversation"
            )
            from types import SimpleNamespace
            args = SimpleNamespace(
                dry_run=False,
                discover_limit=50,
                nudge="continue",
                resume_cooldown=900,
                resume_wait_seconds=90,
                resume_poll_interval=5,
            )
            key = MODULE.retry_state_key("older")
            state = {
                "nudges": {},
                "last_resume": {key: MODULE.time.time() - 10},
                "new_conversations": set(),
            }
            candidates = [
                {"id": "canonical", "sandbox_status": "MISSING"},
                {"id": "older", "sandbox_status": "PAUSED", "sandbox_id": "sandbox-older"},
            ]

            cid, outcome = MODULE.recover_repository_after_loss(
                "https://app.all-hands.dev", {}, "akukuusisto/battleweave",
                candidates, args, state,
            )

            self.assertEqual((cid, outcome), ("", "paused"))
            self.assertIn(key, state["resume_keep"])
        finally:
            MODULE.has_recent_start_task = original_recent
            MODULE.start_conversation = original_start

    def test_fallback_resume_records_cooldown_after_transient_failure(self):
        original_resume = MODULE.try_resume
        original_recent = MODULE.has_recent_start_task
        original_start = MODULE.start_conversation
        try:
            calls = []
            MODULE.try_resume = (
                lambda *args: calls.append("resume") or MODULE.RESUME_TRANSIENT
            )
            MODULE.has_recent_start_task = lambda *args, **kwargs: False
            MODULE.start_conversation = lambda *args, **kwargs: self.fail(
                "a transient fallback resume must not start a replacement"
            )
            from types import SimpleNamespace
            args = SimpleNamespace(
                dry_run=False,
                discover_limit=50,
                nudge="continue",
                resume_cooldown=900,
                resume_wait_seconds=90,
                resume_poll_interval=5,
            )
            key = MODULE.retry_state_key("older")
            state = {"nudges": {}, "last_resume": {}, "new_conversations": set()}
            candidates = [
                {"id": "canonical", "sandbox_status": "MISSING"},
                {"id": "older", "sandbox_status": "PAUSED", "sandbox_id": "sandbox-older"},
            ]

            cid, outcome = MODULE.recover_repository_after_loss(
                "https://app.all-hands.dev", {}, "akukuusisto/battleweave",
                candidates, args, state,
            )

            self.assertEqual((cid, outcome), ("", "resume-retry"))
            self.assertEqual(calls, ["resume"])
            self.assertGreater(state["last_resume"][key], 0)
            self.assertIn(key, state["resume_keep"])
        finally:
            MODULE.try_resume = original_resume
            MODULE.has_recent_start_task = original_recent
            MODULE.start_conversation = original_start

    def test_fallback_permanent_resume_failure_starts_replacement(self):
        original_resume = MODULE.try_resume
        original_recent = MODULE.has_recent_start_task
        original_start = MODULE.start_conversation
        try:
            calls = []
            MODULE.try_resume = (
                lambda *args: calls.append("resume") or MODULE.RESUME_PERMANENT
            )
            MODULE.has_recent_start_task = lambda *args, **kwargs: False
            MODULE.start_conversation = lambda *args, **kwargs: "new"
            state = {"nudges": {}, "last_resume": {}, "new_conversations": set()}
            candidates = [
                {"id": "canonical", "sandbox_status": "MISSING"},
                {
                    "id": "older",
                    "sandbox_status": "PAUSED",
                    "sandbox_id": "sandbox-older",
                },
            ]

            cid, outcome = MODULE.recover_repository_after_loss(
                "https://app.all-hands.dev",
                {},
                "akukuusisto/battleweave",
                candidates,
                keepalive_args(),
                state,
            )

            self.assertEqual((cid, outcome), ("new", "sandbox-replaced"))
            self.assertEqual(calls, ["resume"])
            self.assertEqual(state["new_conversations"], {"new"})
        finally:
            MODULE.try_resume = original_resume
            MODULE.has_recent_start_task = original_recent
            MODULE.start_conversation = original_start

    def test_fallback_gone_resume_starts_replacement_without_cooldown(self):
        original_resume = MODULE.try_resume
        original_recent = MODULE.has_recent_start_task
        original_start = MODULE.start_conversation
        try:
            MODULE.try_resume = lambda *args: MODULE.RESUME_GONE
            MODULE.has_recent_start_task = lambda *args, **kwargs: False
            MODULE.start_conversation = lambda *args, **kwargs: "new"
            state = {"nudges": {}, "last_resume": {}, "new_conversations": set()}
            candidates = [
                {"id": "canonical", "sandbox_status": "MISSING"},
                {
                    "id": "older",
                    "sandbox_status": "PAUSED",
                    "sandbox_id": "sandbox-older",
                },
            ]

            cid, outcome = MODULE.recover_repository_after_loss(
                "https://app.all-hands.dev",
                {},
                "akukuusisto/battleweave",
                candidates,
                keepalive_args(),
                state,
            )

            self.assertEqual((cid, outcome), ("new", "sandbox-replaced"))
            self.assertEqual(state["last_resume"], {})
            self.assertEqual(state["new_conversations"], {"new"})
        finally:
            MODULE.try_resume = original_resume
            MODULE.has_recent_start_task = original_recent
            MODULE.start_conversation = original_start

    def test_fallback_resume_timeout_reports_resuming_without_replacement(self):
        original_resume = MODULE.try_resume
        original_wait = MODULE.wait_for_resumed_sandbox
        original_recent = MODULE.has_recent_start_task
        original_start = MODULE.start_conversation
        try:
            MODULE.try_resume = lambda *args: MODULE.RESUME_OK
            MODULE.wait_for_resumed_sandbox = lambda *args, **kwargs: MODULE.WAIT_TIMEOUT
            MODULE.has_recent_start_task = lambda *args, **kwargs: False
            MODULE.start_conversation = lambda *args, **kwargs: self.fail(
                "a starting fallback sandbox must not be replaced"
            )
            from types import SimpleNamespace
            args = SimpleNamespace(
                dry_run=False,
                discover_limit=50,
                nudge="continue",
                resume_cooldown=900,
                resume_wait_seconds=90,
                resume_poll_interval=5,
            )
            state = {"nudges": {}, "last_resume": {}, "new_conversations": set()}
            candidates = [
                {"id": "canonical", "sandbox_status": "MISSING"},
                {"id": "older", "sandbox_status": "PAUSED", "sandbox_id": "sandbox-older"},
            ]

            cid, outcome = MODULE.recover_repository_after_loss(
                "https://app.all-hands.dev", {}, "akukuusisto/battleweave",
                candidates, args, state,
            )

            self.assertEqual((cid, outcome), ("", "resuming"))
        finally:
            MODULE.try_resume = original_resume
            MODULE.wait_for_resumed_sandbox = original_wait
            MODULE.has_recent_start_task = original_recent
            MODULE.start_conversation = original_start

    def test_fallback_resume_wait_missing_allows_replacement(self):
        original_resume = MODULE.try_resume
        original_wait = MODULE.wait_for_resumed_sandbox
        original_recent = MODULE.has_recent_start_task
        original_start = MODULE.start_conversation
        try:
            MODULE.try_resume = lambda *args: MODULE.RESUME_OK
            MODULE.wait_for_resumed_sandbox = (
                lambda *args, **kwargs: MODULE.WAIT_MISSING
            )
            MODULE.has_recent_start_task = lambda *args, **kwargs: False
            MODULE.start_conversation = lambda *args, **kwargs: "new"
            from types import SimpleNamespace
            args = SimpleNamespace(
                dry_run=False,
                discover_limit=50,
                nudge="continue",
                resume_cooldown=900,
                resume_wait_seconds=90,
                resume_poll_interval=5,
            )
            state = {"nudges": {}, "last_resume": {}, "new_conversations": set()}
            candidates = [
                {"id": "canonical", "sandbox_status": "MISSING"},
                {"id": "older", "sandbox_status": "PAUSED", "sandbox_id": "sandbox-older"},
            ]

            cid, outcome = MODULE.recover_repository_after_loss(
                "https://app.all-hands.dev", {}, "akukuusisto/battleweave",
                candidates, args, state,
            )

            self.assertEqual((cid, outcome), ("new", "sandbox-replaced"))
            self.assertEqual(state["new_conversations"], {"new"})
        finally:
            MODULE.try_resume = original_resume
            MODULE.wait_for_resumed_sandbox = original_wait
            MODULE.has_recent_start_task = original_recent
            MODULE.start_conversation = original_start

    def test_fallback_resume_wait_budget_reports_budget_exhausted(self):
        original_resume = MODULE.try_resume
        original_wait = MODULE.wait_for_resumed_sandbox
        original_start = MODULE.start_conversation
        try:
            MODULE.try_resume = lambda *args: MODULE.RESUME_OK
            MODULE.wait_for_resumed_sandbox = lambda *args, **kwargs: MODULE.WAIT_BUDGET
            MODULE.start_conversation = lambda *args, **kwargs: self.fail(
                "an exhausted run budget must not start a replacement"
            )
            state = {"nudges": {}, "last_resume": {}, "new_conversations": set()}
            candidates = [
                {"id": "canonical", "sandbox_status": "MISSING"},
                {
                    "id": "older",
                    "sandbox_status": "PAUSED",
                    "sandbox_id": "sandbox-older",
                },
            ]

            cid, outcome = MODULE.recover_repository_after_loss(
                "https://app.all-hands.dev",
                {},
                "akukuusisto/battleweave",
                candidates,
                keepalive_args(),
                state,
            )

            self.assertEqual((cid, outcome), ("", "budget-exhausted"))
            self.assertEqual(state["new_conversations"], set())
        finally:
            MODULE.try_resume = original_resume
            MODULE.wait_for_resumed_sandbox = original_wait
            MODULE.start_conversation = original_start

    def test_fallback_resume_wait_error_reports_failed_without_replacement(self):
        original_resume = MODULE.try_resume
        original_wait = MODULE.wait_for_resumed_sandbox
        original_recent = MODULE.has_recent_start_task
        original_start = MODULE.start_conversation
        try:
            MODULE.try_resume = lambda *args: MODULE.RESUME_OK
            MODULE.has_recent_start_task = lambda *args, **kwargs: False
            MODULE.start_conversation = lambda *args, **kwargs: self.fail(
                "a failed fallback resume must not be replaced silently"
            )
            from types import SimpleNamespace
            args = SimpleNamespace(
                dry_run=False,
                discover_limit=50,
                nudge="continue",
                resume_cooldown=900,
                resume_wait_seconds=90,
                resume_poll_interval=5,
            )
            for wait_status in (MODULE.WAIT_ERROR, MODULE.WAIT_PERMANENT):
                with self.subTest(wait_status=wait_status):
                    MODULE.wait_for_resumed_sandbox = (
                        lambda *args, **kwargs: wait_status
                    )
                    state = {
                        "nudges": {},
                        "last_resume": {},
                        "new_conversations": set(),
                    }
                    candidates = [
                        {"id": "canonical", "sandbox_status": "MISSING"},
                        {
                            "id": "older",
                            "sandbox_status": "PAUSED",
                            "sandbox_id": "sandbox-older",
                        },
                    ]

                    cid, outcome = MODULE.recover_repository_after_loss(
                        "https://app.all-hands.dev", {},
                        "akukuusisto/battleweave", candidates, args, state,
                    )

                    self.assertEqual((cid, outcome), ("", "resume-failed"))
        finally:
            MODULE.try_resume = original_resume
            MODULE.wait_for_resumed_sandbox = original_wait
            MODULE.has_recent_start_task = original_recent
            MODULE.start_conversation = original_start

    def test_recovery_stops_when_run_budget_is_exhausted(self):
        original_budget = MODULE.budget_exhausted
        original_start = MODULE.start_conversation
        try:
            calls = []
            MODULE.budget_exhausted = lambda: True
            MODULE.start_conversation = (
                lambda *args, **kwargs: calls.append("start") or "new"
            )
            cid, outcome = MODULE.recover_repository_after_loss(
                "https://app.all-hands.dev",
                {},
                "akukuusisto/battleweave",
                [{"id": "canonical", "sandbox_status": "MISSING"}],
                keepalive_args(),
                {"nudges": {}, "last_resume": {}, "new_conversations": set()},
            )
            self.assertEqual((cid, outcome), ("", "budget-exhausted"))
            self.assertEqual(calls, [])
        finally:
            MODULE.budget_exhausted = original_budget
            MODULE.start_conversation = original_start

    def test_recovery_stops_before_start_when_budget_runs_out(self):
        original_budget = MODULE.budget_exhausted
        original_start = MODULE.start_conversation
        try:
            states = iter([False, True])
            calls = []
            MODULE.budget_exhausted = lambda: next(states, True)
            MODULE.start_conversation = (
                lambda *args, **kwargs: calls.append("start") or "new"
            )
            cid, outcome = MODULE.recover_repository_after_loss(
                "https://app.all-hands.dev",
                {},
                "akukuusisto/battleweave",
                [{"id": "canonical", "sandbox_status": "MISSING"}],
                keepalive_args(),
                {"nudges": {}, "last_resume": {}, "new_conversations": set()},
            )
            self.assertEqual((cid, outcome), ("", "budget-exhausted"))
            self.assertEqual(calls, [])
        finally:
            MODULE.budget_exhausted = original_budget
            MODULE.start_conversation = original_start

    def test_start_conversation_reports_budget_exhaustion(self):
        original_budget = MODULE.budget_exhausted
        try:
            MODULE.budget_exhausted = lambda: True
            with patch.object(MODULE.requests, "post") as post:
                result = MODULE.start_conversation(
                    "https://app.all-hands.dev",
                    {},
                    "akukuusisto/battleweave",
                    "continue",
                    False,
                )
            self.assertEqual(result, "budget-exhausted")
            post.assert_not_called()
        finally:
            MODULE.budget_exhausted = original_budget

    def test_recovery_maps_start_budget_exhaustion(self):
        original_budget = MODULE.budget_exhausted
        original_start = MODULE.start_conversation
        original_recent = MODULE.has_recent_start_task
        try:
            MODULE.budget_exhausted = lambda: False
            MODULE.start_conversation = lambda *args, **kwargs: "budget-exhausted"
            MODULE.has_recent_start_task = lambda *args, **kwargs: False
            state = {"nudges": {}, "last_resume": {}, "new_conversations": set()}
            cid, outcome = MODULE.recover_repository_after_loss(
                "https://app.all-hands.dev",
                {},
                "akukuusisto/battleweave",
                [{"id": "canonical", "sandbox_status": "MISSING"}],
                keepalive_args(),
                state,
            )
            self.assertEqual((cid, outcome), ("", "budget-exhausted"))
            self.assertEqual(state["new_conversations"], set())
        finally:
            MODULE.budget_exhausted = original_budget
            MODULE.start_conversation = original_start
            MODULE.has_recent_start_task = original_recent

    def test_recovery_stops_between_candidates_when_budget_runs_out(self):
        original_budget = MODULE.budget_exhausted
        try:
            states = iter([False, True])
            MODULE.budget_exhausted = lambda: next(states, True)
            cid, outcome = MODULE.recover_repository_after_loss(
                "https://app.all-hands.dev",
                {},
                "akukuusisto/battleweave",
                [
                    {"id": "canonical", "sandbox_status": "MISSING"},
                    {"id": "older", "sandbox_status": "RUNNING"},
                ],
                keepalive_args(),
                {"nudges": {}, "last_resume": {}, "new_conversations": set()},
            )
            self.assertEqual((cid, outcome), ("", "budget-exhausted"))
        finally:
            MODULE.budget_exhausted = original_budget


def keepalive_args(**overrides):
    from types import SimpleNamespace
    values = dict(
        dry_run=False,
        nudge="continue",
        nudge_mode="loop",
        no_done_check=False,
        resume_cooldown=900,
        resume_wait_seconds=90,
        resume_poll_interval=5,
        idle_timeout=900,
        min_nudge_interval=900,
        max_stalled_nudges=4,
        run_budget=420,
        fail_on_attention=False,
        verbose=False,
        title_sync=True,
        discover_limit=50,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def user_event(text="nudge", timestamp="2026-10-07T10:00:00Z"):
    return {
        "source": "user",
        "llm_message": {"content": [{"type": "text", "text": text}]},
        "timestamp": timestamp,
    }


def agent_event(text="tyo jatkuu", timestamp="2026-10-07T10:00:00Z"):
    return {
        "source": "agent",
        "llm_message": {"content": [{"type": "text", "text": text}]},
        "timestamp": timestamp,
    }


class LoopContinuityTests(unittest.TestCase):
    """Loop-moodissa ei ole lopetustokenia: conversation ei kuole hiljaa."""

    def test_loop_mode_never_stops_on_loop_stop_message(self):
        self.assertFalse(MODULE.is_stop_message([agent_event("LOOP-STOP")], "loop"))

    def test_loop_mode_does_not_stop_on_done_either(self):
        self.assertFalse(MODULE.is_stop_message([agent_event("DONE")], "loop"))

    def test_task_mode_still_stops_on_done(self):
        self.assertTrue(MODULE.is_stop_message([agent_event("DONE")], "task"))

    def test_task_mode_stops_only_on_exact_done(self):
        self.assertFalse(MODULE.is_stop_message([agent_event("DONE!")], "task"))

    def test_loop_nudge_prefers_a_new_feature_before_research(self):
        text = MODULE.DEFAULT_NUDGE_LOOP
        lowered = text.lower()
        self.assertNotIn("LOOP-STOP", text)
        self.assertIn("PR", text)
        self.assertIn("mergaa", text)
        self.assertIn("uusi feature", lowered)
        self.assertIn("tutki se", lowered)
        # uusi feature -ohje on ennen tutkimusohjetta
        self.assertLess(lowered.index("uusi feature"), lowered.index("tutki se"))

    def test_loop_nudge_reviews_open_prs_and_merges_unblocked_ready_prs(self):
        text = MODULE.DEFAULT_NUDGE_LOOP
        lowered = text.lower()
        self.assertIn("kaikki avoimet pr:t", lowered)
        self.assertIn("katselmoi diff", lowered)
        self.assertIn("korjaa agentin ratkaistavissa olevat puutteet", lowered)
        self.assertIn("mergaa pr", lowered)
        self.assertIn("required checks", lowered)
        self.assertIn("branch protection", lowered)
        self.assertIn("human-only", lowered)
        self.assertIn("ihmisblokkeri", lowered)
        self.assertIn("tutkimus-/suositus-pr", lowered)
        self.assertIn("älä koskaan tee suoria committeja", lowered)

    def test_legacy_stop_token_is_logged_but_not_treated_as_stop(self):
        events = [agent_event("LOOP-STOP")]
        self.assertTrue(MODULE.latest_agent_is_stop_token(events))
        self.assertFalse(MODULE.is_stop_message(events, "loop"))

    def test_latest_agent_is_stop_token_ignores_user_messages(self):
        events = [
            agent_event("tyo jatkuu", timestamp="2026-10-07T10:00:00Z"),
            user_event(timestamp="2026-10-07T10:01:00Z"),
        ]
        self.assertFalse(MODULE.latest_agent_is_stop_token(events))

    def test_trailing_user_messages_counts_unanswered_nudges(self):
        events = [
            agent_event("vastaus", timestamp="2026-10-07T10:00:00Z"),
            user_event(timestamp="2026-10-07T10:01:00Z"),
            user_event(timestamp="2026-10-07T10:02:00Z"),
        ]
        self.assertEqual(MODULE.count_trailing_user_messages(events), 2)

    def test_trailing_user_messages_is_zero_after_agent_reply(self):
        self.assertEqual(MODULE.count_trailing_user_messages([agent_event()]), 0)


class CanonicalSelectionTests(unittest.TestCase):
    """Kanoninen valinta konvergoi: kuollut sandbox ei jumita repositoriota."""

    def _groups(self, items):
        return MODULE.group_conversations_by_repository(items)

    def test_missing_newest_is_not_canonical(self):
        groups = self._groups([
            {"id": "dead", "selected_repository": "org/one", "created_at": "2026-10-03T10:00:00Z", "sandbox_status": "MISSING"},
            {"id": "alive", "selected_repository": "org/one", "created_at": "2026-10-01T10:00:00Z", "sandbox_status": "RUNNING"},
        ])
        selected = MODULE.select_latest_per_repository(groups)
        self.assertEqual(selected["org/one"]["id"], "alive")

    def test_newest_is_canonical_when_every_sandbox_is_missing(self):
        groups = self._groups([
            {"id": "dead-new", "selected_repository": "org/two", "created_at": "2026-10-03T10:00:00Z", "sandbox_status": "MISSING"},
            {"id": "dead-old", "selected_repository": "org/two", "created_at": "2026-10-01T10:00:00Z", "sandbox_status": "MISSING"},
        ])
        selected = MODULE.select_latest_per_repository(groups)
        self.assertEqual(selected["org/two"]["id"], "dead-new")

    def test_order_candidates_puts_canonical_first(self):
        canonical = {"id": "alive", "sandbox_status": "RUNNING"}
        candidates = [
            {"id": "dead", "sandbox_status": "MISSING"},
            {"id": "alive", "sandbox_status": "RUNNING"},
            {"id": "older", "sandbox_status": "PAUSED"},
        ]
        ordered = MODULE.order_candidates(canonical, candidates)
        self.assertEqual([c["id"] for c in ordered], ["alive", "dead", "older"])


class NudgeHygieneTests(unittest.TestCase):
    """Nudgeja ei laheteta liian tiheaan eika jumiutuneelle conversationille."""

    def _run(
        self,
        conversation,
        args=None,
        events=None,
        resume=False,
        resume_result=None,
        activity_offset=3600,
        last_resume_offset=None,
    ):
        original_get = MODULE.get_conversation
        original_activity = MODULE.latest_activity_ts
        original_nudge = MODULE.send_nudge
        original_events = MODULE.fetch_recent_events
        original_resume = MODULE.try_resume
        original_wait = MODULE.wait_for_resumed_sandbox
        try:
            MODULE.get_conversation = lambda *a: conversation
            if activity_offset is None:
                # updated_at ja event-timestampit puuttuvat kokonaan
                MODULE.latest_activity_ts = lambda *a: 0.0
            else:
                MODULE.latest_activity_ts = (
                    lambda *a: MODULE.time.time() - activity_offset
                )
            calls = []
            MODULE.send_nudge = lambda *a: calls.append(a) or MODULE.NUDGE_SENT
            MODULE.fetch_recent_events = lambda *a, **k: events
            MODULE.try_resume = lambda *a: (
                resume_result
                if resume_result is not None
                else (MODULE.RESUME_OK if resume else MODULE.RESUME_PERMANENT)
            )
            # Oikea odotus kest\u00e4\u00e4 resume_wait_seconds; sen semantiikka on
            # katettu ResumeRecoveryTests-luokassa. T\u00e4ss\u00e4 riitt\u00e4\u00e4 ett\u00e4
            # resume ei vaadi nudgea samalla kierroksella.
            MODULE.wait_for_resumed_sandbox = lambda *a, **k: MODULE.WAIT_RUNNING
            state = {"nudges": {}, "last_resume": {}, "new_conversations": set()}
            if last_resume_offset is not None:
                state["last_resume"][MODULE.retry_state_key("conversation-1")] = (
                    MODULE.time.time() - last_resume_offset
                )
            outcome = MODULE.check_conversation(
                "https://app.all-hands.dev",
                {},
                "conversation-1",
                args or keepalive_args(),
                state,
            )
            return outcome, calls
        finally:
            MODULE.get_conversation = original_get
            MODULE.latest_activity_ts = original_activity
            MODULE.send_nudge = original_nudge
            MODULE.fetch_recent_events = original_events
            MODULE.try_resume = original_resume
            MODULE.wait_for_resumed_sandbox = original_wait

    def _conversation(self, **overrides):
        values = {
            "sandbox_status": "RUNNING",
            "execution_status": "finished",
            "updated_at": "2026-10-01T10:00:00Z",
            "title": "agent",
            "sandbox_id": "sandbox-1",
        }
        values.update(overrides)
        return values

    def test_nudge_threshold_respects_min_nudge_interval(self):
        outcome, calls = self._run(
            self._conversation(),
            args=keepalive_args(idle_timeout=900, min_nudge_interval=1800),
            events=[],
            activity_offset=1000,
        )
        self.assertEqual(outcome, "idle-wait")
        self.assertEqual(calls, [])

    def test_idle_above_min_interval_still_nudges(self):
        outcome, calls = self._run(self._conversation(), events=[agent_event()])
        self.assertEqual(outcome, "nudged")
        self.assertEqual(len(calls), 1)

    def test_unanswered_nudges_escalate_to_stalled(self):
        events = [
            user_event(timestamp=f"2026-10-07T10:0{minute}:00Z")
            for minute in (1, 2, 3, 4)
        ]
        outcome, calls = self._run(self._conversation(), events=events)
        self.assertEqual(outcome, "stalled")
        self.assertEqual(calls, [])

    def test_few_unanswered_nudges_still_nudge(self):
        events = [
            user_event(timestamp=f"2026-10-07T10:0{minute}:00Z")
            for minute in (1, 2)
        ]
        outcome, calls = self._run(self._conversation(), events=events)
        self.assertEqual(outcome, "nudged")
        self.assertEqual(len(calls), 1)

    def test_nudge_after_two_unanswered_uses_stalled_text(self):
        events = [
            user_event(timestamp=f"2026-10-07T10:0{minute}:00Z")
            for minute in (1, 2)
        ]
        outcome, calls = self._run(self._conversation(), events=events)
        self.assertEqual(outcome, "nudged")
        self.assertEqual(calls[0][3], MODULE.DEFAULT_NUDGE_STALLED)

    def test_stalled_nudge_override_is_used(self):
        events = [
            user_event(timestamp=f"2026-10-07T10:0{minute}:00Z")
            for minute in (1, 2)
        ]
        outcome, calls = self._run(
            self._conversation(),
            args=keepalive_args(stalled_nudge="custom stalled nudge"),
            events=events,
        )
        self.assertEqual(outcome, "nudged")
        self.assertEqual(calls[0][3], "custom stalled nudge")

    def test_one_unanswered_nudge_uses_normal_text(self):
        outcome, calls = self._run(
            self._conversation(), events=[user_event()]
        )
        self.assertEqual(outcome, "nudged")
        self.assertEqual(calls[0][3], "continue")

    def test_task_mode_uses_normal_text_after_two_unanswered_nudges(self):
        events = [
            user_event(timestamp=f"2026-10-07T10:0{minute}:00Z")
            for minute in (1, 2)
        ]
        outcome, calls = self._run(
            self._conversation(),
            args=keepalive_args(nudge_mode="task"),
            events=events,
        )
        self.assertEqual(outcome, "nudged")
        self.assertEqual(calls[0][3], "continue")

    def test_paused_resume_that_reports_gone_is_recoverable(self):
        outcome, calls = self._run(
            self._conversation(sandbox_status="PAUSED", execution_status=None),
            resume_result=MODULE.RESUME_GONE,
        )
        self.assertEqual(outcome, "sandbox-missing")
        self.assertEqual(calls, [])

    def test_paused_resume_nudges_right_away_when_already_past_the_threshold(self):
        # Resume nollaa activity-aikaleiman, mutta conversation oli jo yli
        # idle-rajan: nudge lähtee samalla kierroksella.
        outcome, calls = self._run(
            self._conversation(sandbox_status="PAUSED", execution_status=None),
            events=[agent_event()],
            resume=True,
        )
        self.assertEqual(outcome, "resumed->nudged")
        self.assertEqual(len(calls), 1)

    def test_paused_resume_below_the_threshold_waits_for_the_next_pass(self):
        outcome, calls = self._run(
            self._conversation(sandbox_status="PAUSED", execution_status=None),
            events=[agent_event()],
            resume=True,
            activity_offset=100,
        )
        self.assertEqual(outcome, "resumed")
        self.assertEqual(calls, [])

    def test_paused_resume_that_never_answers_is_still_replaced(self):
        events = [
            user_event(timestamp=f"2026-10-07T10:0{minute}:00Z")
            for minute in (1, 2, 3, 4)
        ]
        outcome, calls = self._run(
            self._conversation(sandbox_status="PAUSED", execution_status=None),
            events=events,
            resume=True,
        )
        self.assertEqual(outcome, "resumed->stalled")
        self.assertEqual(calls, [])

    def test_paused_resume_failure_is_reported_without_nudging(self):
        outcome, calls = self._run(
            self._conversation(sandbox_status="PAUSED", execution_status=None),
            events=[agent_event()],
            resume=False,
        )
        self.assertEqual(outcome, "resume-failed")
        self.assertEqual(calls, [])

    def test_transient_resume_failure_is_in_progress(self):
        conversation = self._conversation(
            sandbox_status="PAUSED", execution_status=None
        )
        with patch.object(MODULE, "get_conversation", return_value=conversation):
            with patch.object(
                MODULE,
                "latest_activity_ts",
                return_value=MODULE.time.time() - 3600,
            ):
                with patch.object(
                    MODULE, "try_resume", return_value=MODULE.RESUME_TRANSIENT
                ):
                    outcome = MODULE.check_conversation(
                        "https://app.all-hands.dev",
                        {},
                        "conversation-1",
                        keepalive_args(),
                        {
                            "nudges": {},
                            "last_resume": {},
                            "new_conversations": set(),
                        },
                    )
        self.assertEqual(outcome, "resume-retry")
        self.assertTrue(
            MODULE.outcome_matches(outcome, MODULE.IN_PROGRESS_OUTCOMES)
        )
        self.assertFalse(MODULE.outcome_matches(outcome, MODULE.AT_RISK_OUTCOMES))

    def test_old_starting_sandbox_is_a_recovery_outcome(self):
        conversation = self._conversation(
            sandbox_status="STARTING",
            execution_status=None,
            created_at="2026-10-01T10:00:00Z",
            updated_at="2026-10-01T10:00:00Z",
        )
        outcome, calls = self._run(conversation, events=[])
        self.assertEqual(outcome, "starting-stuck")
        self.assertTrue(MODULE.outcome_matches(outcome, MODULE.RECOVERY_OUTCOMES))
        self.assertEqual(calls, [])

    def test_old_conversation_with_recent_starting_transition_is_not_replaced(self):
        conversation = self._conversation(
            sandbox_status="STARTING",
            execution_status=None,
            created_at="2026-10-01T10:00:00Z",
            updated_at=MODULE.datetime.datetime.now(MODULE.datetime.timezone.utc).isoformat(),
        )
        outcome, calls = self._run(conversation, events=[])
        self.assertEqual(outcome, "starting")
        self.assertEqual(calls, [])

    def test_paused_with_unmeasurable_idle_is_still_nudged(self):
        # Resume on juuri tehty (cooldown voimassa), joten PAUSED-tilaa ei
        # yriteta resumeta uudelleen vaan se kasitellaan idle-timeoutina.
        outcome, calls = self._run(
            self._conversation(
                sandbox_status="PAUSED",
                execution_status=None,
                updated_at="",
            ),
            events=[agent_event()],
            resume=False,
            activity_offset=None,
            last_resume_offset=0,
        )
        self.assertEqual(outcome, "nudged")
        self.assertEqual(len(calls), 1)

    def test_paused_dry_run_still_reports_what_would_happen(self):
        # Resume-cooldown voimassa -> dry-run nayttaa minka nudgen lahettaisi.
        outcome, calls = self._run(
            self._conversation(sandbox_status="PAUSED", execution_status=None),
            args=keepalive_args(dry_run=True),
            events=[agent_event()],
            resume=True,
            last_resume_offset=0,
        )
        self.assertEqual(outcome, "dry-nudge")
        self.assertEqual(len(calls), 1)


class _FailingPageRequests:
    """Palauttaa ensimm\u00e4isen sivun ja kaatuu sen j\u00e4lkeen."""

    def __init__(self, first_page, fail_on_call=2):
        self.first_page = first_page
        self.fail_on_call = fail_on_call
        self.calls = 0

    def get(self, *args, **kwargs):
        self.calls += 1
        if self.calls >= self.fail_on_call:
            raise RuntimeError("page fetch failed")
        return FakeResponse(self.first_page)


class _TransientStatusRequests:
    """Fail with a transient status a few times, then return a page."""

    def __init__(self, payload, failures=1, status=503, retry_after="0"):
        self.payload = payload
        self.failures = failures
        self.status = status
        self.retry_after = retry_after
        self.calls = 0

    def get(self, *args, **kwargs):
        self.calls += 1
        if self.calls <= self.failures:
            response = FakeResponse({})
            response.status_code = self.status
            response.headers = {"Retry-After": self.retry_after}
            return response
        return FakeResponse(self.payload)


class _TransientNetworkRequests:
    """Raise a connection error a few times, then return a page."""

    def __init__(self, payload, failures=1):
        self.payload = payload
        self.failures = failures
        self.calls = 0

    def get(self, *args, **kwargs):
        self.calls += 1
        if self.calls <= self.failures:
            raise requests.ConnectionError("blip")
        return FakeResponse(self.payload)


class GetConversationRetryTests(unittest.TestCase):
    def tearDown(self):
        MODULE.set_budget_deadline(0.0)

    def test_transient_status_is_retried(self):
        original = MODULE.requests
        original_sleep = MODULE.time.sleep
        try:
            fake = _TransientStatusRequests([{"id": "conversation-1"}])
            MODULE.requests = fake
            MODULE.time.sleep = lambda *a: None
            conversation = MODULE.get_conversation(
                "https://app.all-hands.dev", {}, "conversation-1"
            )
        finally:
            MODULE.requests = original
            MODULE.time.sleep = original_sleep
        self.assertEqual(conversation["id"], "conversation-1")
        self.assertEqual(fake.calls, 2)

    def test_network_error_is_retried(self):
        original = MODULE.requests
        original_sleep = MODULE.time.sleep
        try:
            fake = _TransientNetworkRequests([{"id": "conversation-1"}])
            MODULE.requests = fake
            MODULE.time.sleep = lambda *a: None
            conversation = MODULE.get_conversation(
                "https://app.all-hands.dev", {}, "conversation-1"
            )
        finally:
            MODULE.requests = original
            MODULE.time.sleep = original_sleep
        self.assertEqual(conversation["id"], "conversation-1")
        self.assertEqual(fake.calls, 2)

    def test_wrapped_list_response_is_accepted(self):
        original = MODULE.requests
        try:
            MODULE.requests = FakeRequests({"items": [{"id": "conversation-1"}]})
            conversation = MODULE.get_conversation(
                "https://app.all-hands.dev", {}, "conversation-1"
            )
        finally:
            MODULE.requests = original
        self.assertEqual(conversation["id"], "conversation-1")

    def test_single_object_response_is_accepted(self):
        original = MODULE.requests
        try:
            MODULE.requests = FakeRequests({"id": "conversation-1"})
            conversation = MODULE.get_conversation(
                "https://app.all-hands.dev", {}, "conversation-1"
            )
        finally:
            MODULE.requests = original
        self.assertEqual(conversation["id"], "conversation-1")

    def test_not_found_is_not_retried(self):
        original = MODULE.requests
        try:
            fake = _NotFoundRequests()
            MODULE.requests = fake
            with self.assertRaises(MODULE.ConversationNotFound):
                MODULE.get_conversation(
                    "https://app.all-hands.dev", {}, "conversation-1"
                )
        finally:
            MODULE.requests = original
        self.assertEqual(fake.calls, 1)

    def test_archived_status_is_not_found_and_not_retried(self):
        original = MODULE.requests
        try:
            fake = _GoneRequests(410)
            MODULE.requests = fake
            with self.assertRaises(MODULE.ConversationNotFound):
                MODULE.get_conversation(
                    "https://app.all-hands.dev", {}, "conversation-1"
                )
        finally:
            MODULE.requests = original
        self.assertEqual(fake.calls, 1)

    def test_archived_http_error_is_not_found(self):
        original = MODULE.requests
        try:
            fake = _PermanentHttpRequests(status=410)
            MODULE.requests = fake
            with self.assertRaises(MODULE.ConversationNotFound):
                MODULE.get_conversation(
                    "https://app.all-hands.dev", {}, "conversation-1"
                )
        finally:
            MODULE.requests = original
        self.assertEqual(fake.calls, 1)

    def test_exhausted_budget_skips_the_request(self):
        MODULE.set_budget_deadline(MODULE.time.monotonic() - 1)
        original = MODULE.requests
        try:
            fake = _TransientStatusRequests([{"source": "agent", "text": "x"}])
            MODULE.requests = fake
            events = MODULE.fetch_recent_events(
                "https://app.all-hands.dev", {}, "conversation-1"
            )
        finally:
            MODULE.requests = original
        self.assertIsNone(events)
        self.assertEqual(fake.calls, 0)

    def test_permanent_error_is_not_retried(self):
        original = MODULE.requests
        try:
            fake = _PermanentHttpRequests(status=401)
            MODULE.requests = fake
            with self.assertRaises(requests.HTTPError):
                MODULE.get_conversation(
                    "https://app.all-hands.dev", {}, "conversation-1"
                )
        finally:
            MODULE.requests = original
        self.assertEqual(fake.calls, 1)


class EventHistoryRetryTests(unittest.TestCase):
    def tearDown(self):
        MODULE.set_budget_deadline(0.0)

    def test_transient_status_is_retried(self):
        original = MODULE.requests
        original_sleep = MODULE.time.sleep
        try:
            fake = _TransientStatusRequests([{"source": "agent", "text": "x"}])
            MODULE.requests = fake
            MODULE.time.sleep = lambda *a: None
            events = MODULE.fetch_recent_events(
                "https://app.all-hands.dev", {}, "conversation-1"
            )
        finally:
            MODULE.requests = original
            MODULE.time.sleep = original_sleep
        self.assertEqual(events, [{"source": "agent", "text": "x"}])
        self.assertEqual(fake.calls, 2)

    def test_network_error_is_retried(self):
        original = MODULE.requests
        original_sleep = MODULE.time.sleep
        try:
            fake = _TransientNetworkRequests([{"source": "user", "text": "x"}])
            MODULE.requests = fake
            MODULE.time.sleep = lambda *a: None
            events = MODULE.fetch_recent_events(
                "https://app.all-hands.dev", {}, "conversation-1"
            )
        finally:
            MODULE.requests = original
            MODULE.time.sleep = original_sleep
        self.assertEqual(events, [{"source": "user", "text": "x"}])
        self.assertEqual(fake.calls, 2)

    def test_permanent_error_is_not_retried(self):
        original = MODULE.requests
        try:
            fake = _PermanentHttpRequests(status=401)
            MODULE.requests = fake
            events = MODULE.fetch_recent_events(
                "https://app.all-hands.dev", {}, "conversation-1"
            )
        finally:
            MODULE.requests = original
        self.assertIsNone(events)
        self.assertEqual(fake.calls, 1)


class _NotFoundRequests:
    def __init__(self):
        self.calls = 0

    def get(self, *args, **kwargs):
        self.calls += 1
        response = FakeResponse({})
        response.status_code = 404
        return response


class _GoneRequests:
    def __init__(self, status=410):
        self.status = status
        self.calls = 0

    def get(self, *args, **kwargs):
        self.calls += 1
        response = FakeResponse({})
        response.status_code = self.status
        return response


class _PermanentHttpRequests:
    """Return a permanent HTTP failure and count attempts."""

    def __init__(self, status=401):
        self.status = status
        self.calls = 0

    def get(self, *args, **kwargs):
        self.calls += 1
        response = type("Response", (), {"status_code": self.status, "headers": {}})()
        raise requests.HTTPError("permanent", response=response)


class _PagedRequests:
    def __init__(self, pages):
        self.pages = pages
        self.calls = 0

    def get(self, *args, **kwargs):
        self.calls += 1
        page_id = kwargs.get("params", {}).get("page_id")
        return FakeResponse(self.pages[page_id])


class DiscoveryRobustnessTests(unittest.TestCase):
    def tearDown(self):
        MODULE.set_budget_deadline(0.0)

    def test_partial_results_survive_a_failing_page(self):
        original = MODULE.requests
        try:
            MODULE.requests = _FailingPageRequests({
                "items": [{"id": "keep-1", "selected_repository": "org/one"}],
                "next_page_id": "page-2",
            })
            items = MODULE.discover_conversations(
                "https://app.all-hands.dev", {}, limit=1, max_pages=5
            )
        finally:
            MODULE.requests = original
        self.assertEqual([item["id"] for item in items], ["keep-1"])
        self.assertFalse(items.complete)

    def test_discovery_deduplicates_ids_case_insensitively(self):
        original = MODULE.requests
        try:
            MODULE.requests = _PagedRequests({
                None: {
                    "items": [{"id": "ABC-123", "selected_repository": "org/one"}],
                    "next_page_id": "page-2",
                },
                "page-2": {
                    "items": [{"id": "abc-123", "selected_repository": "org/one"}],
                },
            })
            items = MODULE.discover_conversations(
                "https://app.all-hands.dev", {}, limit=1, max_pages=5
            )
        finally:
            MODULE.requests = original
        self.assertEqual([item["id"] for item in items], ["ABC-123"])
        self.assertTrue(items.complete)

    def test_discovery_stops_on_a_page_cycle(self):
        original = MODULE.requests
        try:
            fake = _PagedRequests({
                None: {
                    "items": [{"id": "one", "selected_repository": "org/one"}],
                    "next_page_id": "a",
                },
                "a": {
                    "items": [{"id": "two", "selected_repository": "org/two"}],
                    "next_page_id": "b",
                },
                "b": {
                    "items": [{"id": "three", "selected_repository": "org/three"}],
                    "next_page_id": "a",
                },
            })
            MODULE.requests = fake
            items = MODULE.discover_conversations(
                "https://app.all-hands.dev", {}, limit=1, max_pages=100
            )
        finally:
            MODULE.requests = original
        self.assertEqual([item["id"] for item in items], ["one", "two", "three"])
        self.assertFalse(items.complete)
        self.assertEqual(fake.calls, 3)

    def test_complete_listing_is_marked_complete(self):
        original = MODULE.requests
        try:
            MODULE.requests = _FailingPageRequests(
                {"items": [{"id": "one", "selected_repository": "org/one"}]},
                fail_on_call=99,
            )
            items = MODULE.discover_conversations(
                "https://app.all-hands.dev", {}, limit=1, max_pages=5
            )
        finally:
            MODULE.requests = original
        self.assertEqual([item["id"] for item in items], ["one"])
        self.assertTrue(items.complete)

    def test_transient_discovery_status_is_retried(self):
        original = MODULE.requests
        original_sleep = MODULE.time.sleep
        try:
            fake = _TransientStatusRequests({
                "items": [{"id": "keep-1", "selected_repository": "org/one"}],
            })
            MODULE.requests = fake
            MODULE.time.sleep = lambda *a: None
            items = MODULE.discover_conversations(
                "https://app.all-hands.dev", {}, limit=1, max_pages=5
            )
        finally:
            MODULE.requests = original
            MODULE.time.sleep = original_sleep
        self.assertEqual([item["id"] for item in items], ["keep-1"])
        self.assertTrue(items.complete)
        self.assertEqual(fake.calls, 2)

    def test_transient_discovery_network_error_is_retried(self):
        original = MODULE.requests
        original_sleep = MODULE.time.sleep
        try:
            fake = _TransientNetworkRequests({
                "items": [{"id": "keep-1", "selected_repository": "org/one"}],
            })
            MODULE.requests = fake
            MODULE.time.sleep = lambda *a: None
            items = MODULE.discover_conversations(
                "https://app.all-hands.dev", {}, limit=1, max_pages=5
            )
        finally:
            MODULE.requests = original
            MODULE.time.sleep = original_sleep
        self.assertEqual([item["id"] for item in items], ["keep-1"])
        self.assertTrue(items.complete)
        self.assertEqual(fake.calls, 2)

    def test_transient_discovery_does_not_retry_past_the_budget(self):
        original = MODULE.requests
        original_sleep = MODULE.time.sleep
        try:
            fake = _TransientStatusRequests(
                {}, failures=1, status=503, retry_after="30"
            )
            MODULE.requests = fake
            MODULE.time.sleep = lambda *a: None
            MODULE.set_budget_deadline(MODULE.time.monotonic() + 5.0)
            items = MODULE.discover_conversations(
                "https://app.all-hands.dev", {}, limit=1, max_pages=5
            )
        finally:
            MODULE.requests = original
            MODULE.time.sleep = original_sleep
            MODULE.set_budget_deadline(0.0)
        self.assertEqual(items, [])
        self.assertFalse(items.complete)
        self.assertEqual(fake.calls, 1)

    def test_permanent_discovery_error_is_not_retried(self):
        original = MODULE.requests
        try:
            fake = _PermanentHttpRequests(status=401)
            MODULE.requests = fake
            items = MODULE.discover_conversations(
                "https://app.all-hands.dev", {}, limit=1, max_pages=5
            )
        finally:
            MODULE.requests = original
        self.assertEqual(items, [])
        self.assertFalse(items.complete)
        self.assertEqual(fake.calls, 1)

    def test_main_fails_when_discovery_is_incomplete(self):
        from types import SimpleNamespace

        args = SimpleNamespace(
            once=True,
            run_budget=0,
            base_url="https://app.all-hands.dev",
            idle_timeout=900,
            min_nudge_interval=900,
            max_stalled_nudges=4,
            retry_alert_after=4,
            state_file="",
            dry_run=False,
            discover=True,
            discover_limit=50,
            discover_max_pages=100,
            fail_on_attention=False,
            fail_on_risk=True,
            nudge_mode="loop",
            verbose=False,
        )
        conversation = {
            "id": "conversation-1",
            "selected_repository": "org/one",
            "created_at": "2026-10-14T08:00:00Z",
            "sandbox_status": "RUNNING",
        }
        with patch.dict("os.environ", {"OPENHANDS_API_KEY": "test-key"}):
            with patch.object(MODULE, "parse_args", return_value=args):
                with patch.object(MODULE, "resolve_conversation_ids", return_value=[]):
                    with patch.object(MODULE, "resolve_skip_ids", return_value=set()):
                        with patch.object(
                            MODULE, "resolve_skip_repositories", return_value=set()
                        ):
                            with patch.object(
                                MODULE, "resolve_skip_title_prefixes", return_value=()
                            ):
                                with patch.object(
                                    MODULE,
                                    "collect_conversation_groups",
                                    return_value=({"org/one": [conversation]}, False),
                                ):
                                    with patch.object(
                                        MODULE,
                                        "check_conversation",
                                        return_value="running",
                                    ):
                                        with patch.object(
                                            MODULE,
                                            "load_state",
                                            return_value=({}, {}),
                                        ):
                                            with patch.object(MODULE, "save_state"):
                                                with patch.object(
                                                    MODULE, "write_step_summary"
                                                ) as summary:
                                                    with self.assertRaises(
                                                        SystemExit
                                                    ) as raised:
                                                        MODULE.main()
        self.assertEqual(raised.exception.code, 4)
        rows = summary.call_args.args[0]
        self.assertIn(("", "", "discovery-incomplete"), rows)

    def test_main_fails_when_attention_is_required(self):
        from types import SimpleNamespace

        args = SimpleNamespace(
            once=True,
            run_budget=0,
            base_url="https://app.all-hands.dev",
            idle_timeout=900,
            min_nudge_interval=900,
            max_stalled_nudges=4,
            retry_alert_after=4,
            state_file="",
            dry_run=False,
            discover=False,
            discover_limit=50,
            discover_max_pages=100,
            fail_on_attention=True,
            fail_on_risk=False,
            nudge_mode="loop",
            verbose=False,
        )
        conversation = {
            "id": "conversation-1",
            "selected_repository": "org/one",
            "created_at": "2026-10-14T08:00:00Z",
            "sandbox_status": "RUNNING",
        }
        with patch.dict("os.environ", {"OPENHANDS_API_KEY": "test-key"}):
            with patch.object(MODULE, "parse_args", return_value=args):
                with patch.object(MODULE, "resolve_conversation_ids", return_value=[]):
                    with patch.object(MODULE, "resolve_skip_ids", return_value=set()):
                        with patch.object(
                            MODULE, "resolve_skip_repositories", return_value=set()
                        ):
                            with patch.object(
                                MODULE, "resolve_skip_title_prefixes", return_value=()
                            ):
                                with patch.object(
                                    MODULE,
                                    "collect_conversation_groups",
                                    return_value=({"org/one": [conversation]}, True),
                                ):
                                    with patch.object(
                                        MODULE,
                                        "check_conversation",
                                        return_value="confirmation",
                                    ):
                                        with patch.object(
                                            MODULE,
                                            "load_state",
                                            return_value=({}, {}),
                                        ):
                                            with patch.object(
                                                MODULE,
                                                "save_state",
                                                return_value=None,
                                            ):
                                                with patch.object(
                                                    MODULE, "write_step_summary"
                                                ) as summary:
                                                    with self.assertRaises(
                                                        SystemExit
                                                    ) as raised:
                                                        MODULE.main()
        self.assertEqual(raised.exception.code, 3)
        rows = summary.call_args.args[0]
        self.assertIn(("org/one", "conversation-1", "confirmation"), rows)

    def test_main_fails_when_state_cannot_be_saved(self):
        from types import SimpleNamespace

        args = SimpleNamespace(
            once=True,
            run_budget=0,
            base_url="https://app.all-hands.dev",
            idle_timeout=900,
            min_nudge_interval=900,
            max_stalled_nudges=4,
            retry_alert_after=4,
            state_file="state.json",
            dry_run=False,
            discover=False,
            discover_limit=50,
            discover_max_pages=100,
            fail_on_attention=False,
            fail_on_risk=True,
            nudge_mode="loop",
            verbose=False,
        )
        conversation = {
            "id": "conversation-1",
            "selected_repository": "org/one",
            "created_at": "2026-10-14T08:00:00Z",
            "sandbox_status": "RUNNING",
        }
        with patch.dict("os.environ", {"OPENHANDS_API_KEY": "test-key"}):
            with patch.object(MODULE, "parse_args", return_value=args):
                with patch.object(MODULE, "resolve_conversation_ids", return_value=[]):
                    with patch.object(MODULE, "resolve_skip_ids", return_value=set()):
                        with patch.object(
                            MODULE, "resolve_skip_repositories", return_value=set()
                        ):
                            with patch.object(
                                MODULE, "resolve_skip_title_prefixes", return_value=()
                            ):
                                with patch.object(
                                    MODULE,
                                    "collect_conversation_groups",
                                    return_value=({"org/one": [conversation]}, True),
                                ):
                                    with patch.object(
                                        MODULE,
                                        "check_conversation",
                                        return_value="running",
                                    ):
                                        with patch.object(
                                            MODULE,
                                            "load_state",
                                            return_value=({}, {}),
                                        ):
                                            with patch.object(
                                                MODULE,
                                                "save_state",
                                                return_value="OSError",
                                            ):
                                                with patch.object(
                                                    MODULE, "write_step_summary"
                                                ) as summary:
                                                    with self.assertRaises(
                                                        SystemExit
                                                    ) as raised:
                                                        MODULE.main()
        self.assertEqual(raised.exception.code, 4)
        rows = summary.call_args.args[0]
        self.assertIn(("", "", "state-error"), rows)

    def test_discovery_stops_when_budget_is_exhausted(self):
        original = MODULE.requests
        try:
            MODULE.requests = _FailingPageRequests({}, fail_on_call=1)
            MODULE.set_budget_deadline(MODULE.time.monotonic() - 1)
            items = MODULE.discover_conversations(
                "https://app.all-hands.dev", {}, limit=1, max_pages=5
            )
        finally:
            MODULE.requests = original
        self.assertEqual(items, [])
        self.assertFalse(items.complete)


class SeedCollectionTests(unittest.TestCase):
    def test_skipped_seed_is_not_fetched(self):
        original = MODULE.get_conversation
        calls = []
        try:
            MODULE.get_conversation = lambda *args: calls.append(args) or {
                "id": "conversation-1",
                "selected_repository": "example-org/example-repo",
            }
            groups, complete = MODULE.collect_conversation_groups(
                "https://app.all-hands.dev",
                {},
                keepalive_args(discover=False),
                ["conversation-1"],
                {"conversation-1"},
            )
        finally:
            MODULE.get_conversation = original
        self.assertEqual(groups, {})
        self.assertFalse(complete)
        self.assertEqual(calls, [])

    def test_malformed_seed_lookup_does_not_crash_the_run(self):
        original = MODULE.get_conversation
        try:
            MODULE.get_conversation = lambda *args: (_ for _ in ()).throw(
                ValueError("bad json")
            )
            groups, complete = MODULE.collect_conversation_groups(
                "https://app.all-hands.dev",
                {},
                keepalive_args(discover=False),
                ["conversation-1"],
                set(),
            )
        finally:
            MODULE.get_conversation = original
        self.assertEqual(groups, {})
        self.assertFalse(complete)


class BudgetTests(unittest.TestCase):
    def tearDown(self):
        MODULE.set_budget_deadline(0.0)
        MODULE.clear_repository_deadline()

    def test_expired_budget_is_detected(self):
        MODULE.set_budget_deadline(MODULE.time.monotonic() - 1)
        self.assertTrue(MODULE.budget_exhausted())
        self.assertEqual(MODULE.budget_remaining(), 0.0)

    def test_without_budget_nothing_expires(self):
        MODULE.set_budget_deadline(0.0)
        self.assertFalse(MODULE.budget_exhausted())

    def test_repository_budget_is_the_tighter_deadline(self):
        with patch.object(MODULE.time, "monotonic", return_value=100.0):
            MODULE.set_budget_deadline(200.0)
            MODULE.set_repository_deadline(10)
        with patch.object(MODULE.time, "monotonic", return_value=105.0):
            self.assertFalse(MODULE.budget_exhausted())
            self.assertEqual(MODULE.budget_remaining(), 5.0)
        with patch.object(MODULE.time, "monotonic", return_value=111.0):
            self.assertTrue(MODULE.budget_exhausted())
            self.assertEqual(MODULE.budget_remaining(), 0.0)

    def test_once_check_starts_a_repository_deadline(self):
        args = SimpleNamespace(once=True, repository_budget=5)
        with patch.object(MODULE, "set_repository_deadline") as setter:
            with patch.object(MODULE, "budget_exhausted", return_value=True):
                outcome = MODULE.check_conversation("", {}, "cid", args, {})
        self.assertEqual(outcome, "budget-exhausted")
        setter.assert_called_once_with(5)

    def test_expired_repository_budget_does_not_skip_the_next_repository(self):
        args = SimpleNamespace(
            once=True,
            run_budget=0,
            repository_budget=1,
            base_url="https://app.all-hands.dev",
            idle_timeout=900,
            min_nudge_interval=900,
            max_stalled_nudges=4,
            retry_alert_after=4,
            state_file="",
            report_json="",
            dry_run=True,
            discover=False,
            discover_limit=50,
            discover_max_pages=100,
            fail_on_attention=False,
            fail_on_risk=False,
            nudge_mode="loop",
            nudge="continue",
            title_sync=True,
            verbose=False,
        )
        conversations = {
            "org/one": [{"id": "one", "selected_repository": "org/one"}],
            "org/two": [{"id": "two", "selected_repository": "org/two"}],
        }
        calls = []

        def expire_and_return(base_url, headers, cid, args, state):
            calls.append(cid)
            MODULE._REPOSITORY_BUDGET_DEADLINE = MODULE.time.monotonic() - 1
            return "running"

        MODULE.set_budget_deadline(0.0)
        try:
            with patch.dict("os.environ", {"OPENHANDS_API_KEY": "test-key"}):
                with patch.object(MODULE, "parse_args", return_value=args):
                    with patch.object(MODULE, "resolve_conversation_ids", return_value=[]):
                        with patch.object(MODULE, "resolve_skip_ids", return_value=set()):
                            with patch.object(
                                MODULE, "resolve_skip_repositories", return_value=set()
                            ):
                                with patch.object(
                                    MODULE, "resolve_only_repositories", return_value=set()
                                ):
                                    with patch.object(
                                        MODULE,
                                        "resolve_skip_title_prefixes",
                                        return_value=(),
                                    ):
                                        with patch.object(
                                            MODULE,
                                            "collect_conversation_groups",
                                            return_value=(conversations, True),
                                        ):
                                            with patch.object(
                                                MODULE,
                                                "check_conversation",
                                                side_effect=expire_and_return,
                                            ):
                                                with patch.object(
                                                    MODULE,
                                                    "load_state",
                                                    return_value=({}, {}),
                                                ):
                                                    with patch.object(
                                                        MODULE, "write_step_summary"
                                                    ):
                                                        MODULE.main()
        finally:
            MODULE.set_budget_deadline(0.0)
            MODULE.clear_repository_deadline()
        self.assertEqual(len(calls), 2)
        self.assertEqual(set(calls), {"one", "two"})

    def test_continuous_check_clears_a_stale_repository_deadline(self):
        args = SimpleNamespace(once=False, repository_budget=5)
        with patch.object(MODULE, "clear_repository_deadline") as clearer:
            with patch.object(MODULE, "budget_exhausted", return_value=True):
                outcome = MODULE.check_conversation("", {}, "cid", args, {})
        self.assertEqual(outcome, "budget-exhausted")
        clearer.assert_called_once_with()


class StepSummaryRedactionTests(unittest.TestCase):
    """Julkinen repo: summary ei sisalla repositorion nimea eika koko UUID:ta."""

    def test_summary_hides_repository_names_and_full_ids(self):
        import os
        import tempfile

        MODULE._REPO_LABELS.clear()
        handle, path = tempfile.mkstemp(suffix=".md")
        os.close(handle)
        original = os.environ.get("GITHUB_STEP_SUMMARY")
        os.environ["GITHUB_STEP_SUMMARY"] = path
        try:
            MODULE.write_step_summary([
                ("org/secret-project", "12345678-aaaa-bbbb-cccc-dddddddddddd", "nudged"),
                ("org/other", "abcdef01-aaaa-bbbb-cccc-dddddddddddd", "confirmation"),
            ])
        finally:
            if original is None:
                os.environ.pop("GITHUB_STEP_SUMMARY", None)
            else:
                os.environ["GITHUB_STEP_SUMMARY"] = original
        with open(path, encoding="utf-8") as fh:
            summary = fh.read()
        os.unlink(path)

        self.assertNotIn("secret-project", summary)
        self.assertNotIn("12345678-aaaa", summary)
        self.assertIn("repo#1", summary)
        self.assertIn("12345678", summary)
        self.assertIn("Needs human (1)", summary)
        self.assertIn("At risk (0)", summary)

    def test_successfully_recovered_outcome_is_not_currently_at_risk(self):
        import os
        import tempfile

        MODULE._REPO_LABELS.clear()
        handle, path = tempfile.mkstemp(suffix=".md")
        os.close(handle)
        original = os.environ.get("GITHUB_STEP_SUMMARY")
        os.environ["GITHUB_STEP_SUMMARY"] = path
        try:
            MODULE.write_step_summary(
                [("org/one", "deadbeef", "stalled->sandbox-replaced")]
            )
        finally:
            if original is None:
                os.environ.pop("GITHUB_STEP_SUMMARY", None)
            else:
                os.environ["GITHUB_STEP_SUMMARY"] = original
        with open(path, encoding="utf-8") as fh:
            summary = fh.read()
        os.unlink(path)
        self.assertIn("At risk (0)", summary)
        self.assertIn("Recovered (1)", summary)
        self.assertIn("stalled->sandbox-replaced", summary)

    def test_in_progress_and_needs_human_chains_are_not_recovered(self):
        import os
        import tempfile

        MODULE._REPO_LABELS.clear()
        handle, path = tempfile.mkstemp(suffix=".md")
        os.close(handle)
        original = os.environ.get("GITHUB_STEP_SUMMARY")
        os.environ["GITHUB_STEP_SUMMARY"] = path
        try:
            MODULE.write_step_summary([
                ("org/one", "deadbeef", "resumed->nudge-retry"),
                ("org/two", "cafebabe", "resumed->confirmation"),
            ])
        finally:
            if original is None:
                os.environ.pop("GITHUB_STEP_SUMMARY", None)
            else:
                os.environ["GITHUB_STEP_SUMMARY"] = original
        with open(path, encoding="utf-8") as fh:
            summary = fh.read()
        os.unlink(path)
        self.assertIn("Recovered (0)", summary)
        self.assertIn("In progress (1)", summary)
        self.assertIn("Needs human (1)", summary)

    def test_summary_records_repository_durations(self):
        import os
        import tempfile

        MODULE._REPO_LABELS.clear()
        handle, path = tempfile.mkstemp(suffix=".md")
        os.close(handle)
        original = os.environ.get("GITHUB_STEP_SUMMARY")
        os.environ["GITHUB_STEP_SUMMARY"] = path
        try:
            MODULE.write_step_summary(
                [("org/one", "deadbeef", "nudged")],
                durations={"org/one": 12.345},
            )
        finally:
            if original is None:
                os.environ.pop("GITHUB_STEP_SUMMARY", None)
            else:
                os.environ["GITHUB_STEP_SUMMARY"] = original
        with open(path, encoding="utf-8") as fh:
            summary = fh.read()
        os.unlink(path)
        self.assertIn("Duration", summary)
        self.assertIn("12.3s", summary)

    def test_summary_records_repository_api_calls(self):
        import os
        import tempfile

        MODULE._REPO_LABELS.clear()
        handle, path = tempfile.mkstemp(suffix=".md")
        os.close(handle)
        original = os.environ.get("GITHUB_STEP_SUMMARY")
        os.environ["GITHUB_STEP_SUMMARY"] = path
        try:
            MODULE.write_step_summary(
                [("org/one", "deadbeef", "nudged")],
                durations={"org/one": 12.345},
                api_calls={"org/one": 9},
            )
        finally:
            if original is None:
                os.environ.pop("GITHUB_STEP_SUMMARY", None)
            else:
                os.environ["GITHUB_STEP_SUMMARY"] = original
        with open(path, encoding="utf-8") as fh:
            summary = fh.read()
        os.unlink(path)
        self.assertIn("API calls", summary)
        self.assertIn("9", summary)

    def test_stalled_conversation_shows_up_at_risk(self):
        import os
        import tempfile

        MODULE._REPO_LABELS.clear()
        handle, path = tempfile.mkstemp(suffix=".md")
        os.close(handle)
        original = os.environ.get("GITHUB_STEP_SUMMARY")
        os.environ["GITHUB_STEP_SUMMARY"] = path
        try:
            MODULE.write_step_summary([("org/one", "deadbeef", "stalled")])
        finally:
            if original is None:
                os.environ.pop("GITHUB_STEP_SUMMARY", None)
            else:
                os.environ["GITHUB_STEP_SUMMARY"] = original
        with open(path, encoding="utf-8") as fh:
            summary = fh.read()
        os.unlink(path)
        self.assertIn("Status: `at-risk`", summary)
        self.assertIn("At risk (1)", summary)


class JsonReportTests(unittest.TestCase):
    def test_api_call_counter_increments(self):
        MODULE.reset_api_calls()
        with patch.object(MODULE.requests, "get", return_value=object()):
            MODULE._api_get("https://example.invalid")
        self.assertEqual(MODULE.API_CALLS, 1)

    def test_report_includes_per_repository_api_calls(self):
        MODULE._REPO_LABELS.clear()
        original_calls = MODULE.API_CALLS
        MODULE.API_CALLS = 10
        try:
            with tempfile.TemporaryDirectory() as tmp:
                path = os.path.join(tmp, "report.json")
                error = MODULE.write_json_report(
                    [("org/one", "deadbeef", "nudged")],
                    path,
                    api_calls={"org/one": 7},
                )
                self.assertIsNone(error)
                with open(path, encoding="utf-8") as fh:
                    data = json.load(fh)
        finally:
            MODULE.API_CALLS = original_calls
        self.assertEqual(data["results"][0]["api_calls"], 7)
        self.assertEqual(data["api_calls_unattributed"], 3)

    def test_report_is_redacted_and_has_summary(self):
        MODULE._REPO_LABELS.clear()
        MODULE.reset_api_calls()
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "report.json")
            error = MODULE.write_json_report(
                [
                    ("org/secret-project", "12345678-aaaa-bbbb-cccc-dddddddddddd", "nudged"),
                    ("org/other", "abcdef01-aaaa-bbbb-cccc-dddddddddddd", "confirmation"),
                    ("org/third", "deadbeef", "discovery-incomplete"),
                ],
                path,
                dry_run=True,
            )
            self.assertIsNone(error)
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)

        rendered = json.dumps(data)
        self.assertEqual(data["schema_version"], 1)
        self.assertEqual(data["api_calls"], 0)
        self.assertIsNone(data["api_calls_unattributed"])
        self.assertIsNone(data["discovery_complete"])
        self.assertEqual(
            data["budget"], {"run_seconds": 0, "repository_seconds": 0}
        )
        self.assertIsNone(data["results"][0]["duration_seconds"])
        self.assertEqual(data["run_id"], os.getenv("GITHUB_RUN_ID", ""))
        self.assertTrue(data["dry_run"])
        self.assertEqual(data["summary"]["total"], 3)
        self.assertEqual(data["summary"]["needs_human"], 1)
        self.assertEqual(data["summary"]["at_risk"], 1)
        self.assertEqual(data["summary"]["in_progress"], 0)
        self.assertEqual(data["summary"]["status"], "at-risk")
        self.assertEqual(data["run_attempt"], os.getenv("GITHUB_RUN_ATTEMPT", ""))
        self.assertEqual(data["results"][0]["conversation"], "12345678")
        self.assertNotIn("secret-project", rendered)
        self.assertIn("repo#1", rendered)
        self.assertNotIn("12345678-aaaa", rendered)

    def test_report_records_configured_budgets(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "report.json")
            self.assertIsNone(
                MODULE.write_json_report(
                    [], path, run_budget=780, repository_budget=180
                )
            )
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        self.assertEqual(
            data["budget"], {"run_seconds": 780, "repository_seconds": 180}
        )

    def test_report_records_repository_durations(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "report.json")
            self.assertIsNone(
                MODULE.write_json_report(
                    [("org/one", "deadbeef", "nudged")],
                    path,
                    durations={"org/one": 12.345},
                )
            )
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        self.assertEqual(data["results"][0]["duration_seconds"], 12.345)

    def test_report_records_excluded_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "report.json")
            error = MODULE.write_json_report(
                [],
                path,
                excluded_repositories=2,
                excluded_probes=1,
            )
            self.assertIsNone(error)
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        self.assertEqual(data["summary"]["excluded_repositories"], 2)
        self.assertEqual(data["summary"]["excluded_probes"], 1)

    def test_run_status_precedence(self):
        self.assertEqual(MODULE.run_status([]), "empty")
        self.assertEqual(
            MODULE.run_status([("org/one", "deadbeef", "nudged")]), "ok"
        )
        self.assertEqual(
            MODULE.run_status([("org/one", "deadbeef", "paused")]),
            "in-progress",
        )
        self.assertEqual(
            MODULE.run_status([("org/one", "deadbeef", "confirmation")]),
            "needs-human",
        )
        self.assertEqual(
            MODULE.run_status(
                [
                    ("org/one", "deadbeef", "confirmation"),
                    ("org/two", "cafebabe", "stalled"),
                ]
            ),
            "at-risk",
        )

    def test_report_records_discovery_completeness(self):
        with tempfile.TemporaryDirectory() as tmp:
            complete_path = os.path.join(tmp, "complete.json")
            incomplete_path = os.path.join(tmp, "incomplete.json")
            self.assertIsNone(
                MODULE.write_json_report(
                    [], complete_path, discovery_complete=True
                )
            )
            self.assertIsNone(
                MODULE.write_json_report(
                    [], incomplete_path, discovery_complete=False
                )
            )
            with open(complete_path, encoding="utf-8") as fh:
                complete = json.load(fh)
            with open(incomplete_path, encoding="utf-8") as fh:
                incomplete = json.load(fh)

        self.assertTrue(complete["discovery_complete"])
        self.assertFalse(incomplete["discovery_complete"])

    def test_report_status_ok_and_in_progress(self):
        with tempfile.TemporaryDirectory() as tmp:
            ok_path = os.path.join(tmp, "ok.json")
            self.assertIsNone(
                MODULE.write_json_report(
                    [("org/one", "deadbeef", "nudged")], ok_path
                )
            )
            with open(ok_path, encoding="utf-8") as fh:
                ok_data = json.load(fh)

            wait_path = os.path.join(tmp, "wait.json")
            self.assertIsNone(
                MODULE.write_json_report(
                    [("org/one", "deadbeef", "paused")], wait_path
                )
            )
            with open(wait_path, encoding="utf-8") as fh:
                wait_data = json.load(fh)

        self.assertEqual(ok_data["summary"]["status"], "ok")
        self.assertEqual(ok_data["summary"]["in_progress"], 0)
        self.assertEqual(wait_data["summary"]["status"], "in-progress")
        self.assertEqual(wait_data["summary"]["in_progress"], 1)

    def test_report_write_error_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            error = MODULE.write_json_report(
                [("org/one", "deadbeef", "nudged")],
                os.path.join(tmp, "missing", "report.json"),
            )
        self.assertEqual(error, "report-error")

    def test_empty_report_path_is_a_noop(self):
        self.assertIsNone(MODULE.write_json_report([], ""))


class OutcomeMatchingTests(unittest.TestCase):
    def test_nudge_failure_is_not_recovery_but_final_state_is_used(self):
        self.assertFalse(
            MODULE.outcome_matches("nudge-failed", MODULE.RECOVERY_OUTCOMES)
        )
        self.assertIn("nudge-failed", MODULE.AT_RISK_OUTCOMES)
        self.assertEqual(MODULE.final_outcome("nudge-failed"), "nudge-failed")
        self.assertEqual(MODULE.final_outcome("sandbox-missing->running"), "running")
        self.assertEqual(MODULE.final_outcome("sandbox-missing->replacement-failed"),
                         "replacement-failed")

    def test_safe_error_label_never_exposes_exception_text(self):
        error = RuntimeError("private repository name, URL, and response body")
        self.assertEqual(MODULE.safe_error_label(error), "RuntimeError")
        response = type("Response", (), {"status_code": 503, "text": "private payload"})()
        http_error = type("HTTPError", (RuntimeError,), {"response": response})(
            "private URL and payload"
        )
        self.assertEqual(MODULE.safe_error_label(http_error), "HTTP 503")

    def test_combined_outcome_matches_each_part(self):
        self.assertTrue(
            MODULE.outcome_matches("stalled->sandbox-replaced", MODULE.AT_RISK_OUTCOMES)
        )
        self.assertTrue(
            MODULE.outcome_matches("stalled", MODULE.RECOVERY_OUTCOMES)
        )
        self.assertFalse(MODULE.outcome_matches("nudged", MODULE.AT_RISK_OUTCOMES))

    def test_running_fallback_is_not_terminal(self):
        self.assertFalse(
            MODULE.outcome_matches("sandbox-missing->running", MODULE.TERMINAL_OUTCOMES)
        )

    def test_replaced_fallback_is_terminal(self):
        self.assertTrue(
            MODULE.outcome_matches(
                "stalled->sandbox-replaced", MODULE.TERMINAL_OUTCOMES
            )
        )


class _StubResponse:
    def __init__(self, status_code, text="", headers=None):
        self.status_code = status_code
        self.text = text
        self.headers = headers or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _NudgeRequests:
    """app send-message -> app_status, runtime /events ja /run -> 204."""

    def __init__(
        self, app_status, app_headers=None, run_status=204, run_error=None,
        events_status=204,
    ):
        self.app_status = app_status
        self.app_headers = app_headers or {}
        self.run_status = run_status
        self.run_error = run_error
        self.events_status = events_status
        self.urls = []

    def post(self, url, **kwargs):
        self.urls.append(url)
        if url.endswith("/send-message"):
            return _StubResponse(self.app_status, "Sandbox is STARTING", self.app_headers)
        if url.endswith("/run"):
            if self.run_error:
                raise self.run_error
            return _StubResponse(self.run_status, "run")
        return _StubResponse(self.events_status, "events")

    def get(self, *args, **kwargs):
        return _StubResponse(200, "{}")


class SendNudgeFallbackTests(unittest.TestCase):
    conversation = {
        "conversation_url": "https://runtime.example/api",
        "session_api_key": "session-key",
    }

    def _send(self, app_status, app_headers=None, run_status=204, run_error=None):
        original = MODULE.requests
        try:
            fake = _NudgeRequests(app_status, app_headers, run_status, run_error)
            MODULE.requests = fake
            ok = MODULE.send_nudge(
                "https://app.all-hands.dev",
                {},
                "conversation-1",
                "text",
                False,
                self.conversation,
            )
            return ok, fake.urls
        finally:
            MODULE.requests = original

    def test_budget_exhausted_does_not_post(self):
        original_budget = MODULE.budget_exhausted
        original = MODULE.requests
        try:
            MODULE.budget_exhausted = lambda: True
            fake = _NudgeRequests(200)
            MODULE.requests = fake
            ok = MODULE.send_nudge(
                "https://app.all-hands.dev",
                {},
                "conversation-1",
                "text",
                False,
                self.conversation,
            )
        finally:
            MODULE.budget_exhausted = original_budget
            MODULE.requests = original
        self.assertEqual(ok, MODULE.NUDGE_TRANSIENT)
        self.assertEqual(fake.urls, [])

    def test_conflict_falls_back_to_runtime_events(self):
        ok, urls = self._send(409)
        self.assertEqual(ok, MODULE.NUDGE_SENT)
        self.assertTrue(any(url.endswith("/events") for url in urls))

    def test_client_error_with_runtime_falls_back(self):
        # The runtime session key is an independent credential; a rejected app
        # request can still be delivered through the runtime API.
        ok, urls = self._send(400)
        self.assertEqual(ok, MODULE.NUDGE_SENT)
        self.assertTrue(any(url.endswith("/events") for url in urls))

    def test_runtime_run_conflict_is_still_sent(self):
        ok, urls = self._send(409, run_status=409)
        self.assertEqual(ok, MODULE.NUDGE_SENT)
        self.assertTrue(any(url.endswith("/run") for url in urls))

    def test_runtime_run_server_error_is_transient(self):
        ok, urls = self._send(409, run_status=503)
        self.assertEqual(ok, MODULE.NUDGE_TRANSIENT)
        self.assertTrue(any(url.endswith("/run") for url in urls))

    def test_runtime_run_client_error_is_permanent(self):
        ok, _ = self._send(409, run_status=400)
        self.assertEqual(ok, MODULE.NUDGE_PERMANENT)

    def test_runtime_run_network_error_is_transient(self):
        ok, _ = self._send(409, run_error=RuntimeError("ReadTimeout"))
        self.assertEqual(ok, MODULE.NUDGE_TRANSIENT)

    def test_success_does_not_call_the_runtime_api(self):
        original = MODULE.requests
        try:
            fake = _NudgeRequests(200)
            MODULE.requests = fake
            ok = MODULE.send_nudge(
                "https://app.all-hands.dev",
                {},
                "conversation-1",
                "text",
                False,
                self.conversation,
            )
        finally:
            MODULE.requests = original
        self.assertEqual(ok, MODULE.NUDGE_SENT)
        self.assertFalse(any(url.endswith("/events") for url in fake.urls))

    def test_retry_after_header_is_respected(self):
        self.assertEqual(MODULE.parse_retry_after({"Retry-After": "5"}), 5.0)
        self.assertEqual(MODULE.parse_retry_after({"Retry-After": "999"}), 30.0)
        self.assertEqual(MODULE.parse_retry_after(None), 2.0)

    def test_transient_failure_is_retried_once(self):
        original = MODULE.requests
        original_sleep = MODULE.time.sleep
        try:
            fake = _NudgeRequests(503)
            MODULE.requests = fake
            MODULE.time.sleep = lambda *a: None
            ok = MODULE.send_nudge(
                "https://app.all-hands.dev",
                {},
                "conversation-1",
                "text",
                False,
                self.conversation,
            )
        finally:
            MODULE.requests = original
            MODULE.time.sleep = original_sleep
        apps = [url for url in fake.urls if url.endswith("/send-message")]
        self.assertEqual(len(apps), 2)
        self.assertEqual(ok, MODULE.NUDGE_SENT)

    def test_transient_failure_without_runtime_is_retried_next_pass(self):
        original = MODULE.requests
        original_sleep = MODULE.time.sleep
        try:
            fake = _NudgeRequests(503)
            MODULE.requests = fake
            MODULE.time.sleep = lambda *a: None
            result = MODULE.send_nudge(
                "https://app.all-hands.dev",
                {},
                "conversation-1",
                "text",
                False,
                {},
            )
        finally:
            MODULE.requests = original
            MODULE.time.sleep = original_sleep
        self.assertEqual(result, MODULE.NUDGE_TRANSIENT)

    def test_permanent_failure_without_runtime_is_not_retried(self):
        original = MODULE.requests
        try:
            fake = _NudgeRequests(400)
            MODULE.requests = fake
            result = MODULE.send_nudge(
                "https://app.all-hands.dev",
                {},
                "conversation-1",
                "text",
                False,
                {},
            )
        finally:
            MODULE.requests = original
        apps = [url for url in fake.urls if url.endswith("/send-message")]
        self.assertEqual(len(apps), 1)
        self.assertEqual(result, MODULE.NUDGE_PERMANENT)

    def test_network_error_without_runtime_is_transient(self):
        class TimeoutRequests:
            def post(self, *args, **kwargs):
                raise RuntimeError("ReadTimeout")

        original = MODULE.requests
        try:
            MODULE.requests = TimeoutRequests()
            result = MODULE.send_nudge(
                "https://app.all-hands.dev",
                {},
                "conversation-1",
                "text",
                False,
                {},
            )
        finally:
            MODULE.requests = original
        self.assertEqual(result, MODULE.NUDGE_TRANSIENT)


class _ResumeRequests:
    def __init__(self, status_code):
        self.status_code = status_code

    def post(self, *args, **kwargs):
        return _StubResponse(self.status_code)


class StartConversationPollingTests(unittest.TestCase):
    def test_transient_create_error_is_retried(self):
        class TransientResponse:
            status_code = 503
            headers = {}

        with patch.object(
            MODULE.requests,
            "post",
            side_effect=[
                TransientResponse(),
                FakeResponse({"id": "task-1", "status": "WORKING"}),
            ],
        ), patch.object(
            MODULE.requests,
            "get",
            return_value=FakeResponse(
                [
                    {
                        "id": "task-1",
                        "status": "READY",
                        "app_conversation_id": "conv-1",
                    }
                ]
            ),
        ), patch.object(
            MODULE.time, "sleep", return_value=None
        ), patch.object(
            MODULE, "budget_exhausted", return_value=False
        ), patch.object(
            MODULE, "has_recent_start_task", return_value=False
        ):
            result = MODULE.start_conversation(
                "https://app.all-hands.dev",
                {},
                "akukuusisto/battleweave",
                "continue",
                False,
                poll_attempts=1,
            )
        self.assertEqual(result, "conv-1")

    def test_exhausted_transient_create_returns_none(self):
        class TransientResponse:
            status_code = 503
            headers = {}

            def raise_for_status(self):
                raise MODULE.requests.HTTPError("503", response=self)

        with patch.object(
            MODULE.requests,
            "post",
            return_value=TransientResponse(),
        ), patch.object(
            MODULE.time, "sleep", return_value=None
        ), patch.object(
            MODULE, "budget_exhausted", return_value=False
        ), patch.object(
            MODULE, "has_recent_start_task", return_value=False
        ):
            result = MODULE.start_conversation(
                "https://app.all-hands.dev",
                {},
                "akukuusisto/battleweave",
                "continue",
                False,
                poll_attempts=1,
            )
        self.assertIsNone(result)

    def test_budget_exhausted_transient_create_returns_none(self):
        class TransientResponse:
            status_code = 503
            headers = {}

            def raise_for_status(self):
                raise MODULE.requests.HTTPError("503", response=self)

        with patch.object(
            MODULE.requests,
            "post",
            return_value=TransientResponse(),
        ), patch.object(
            MODULE.time, "sleep", return_value=None
        ), patch.object(
            MODULE, "budget_exhausted", side_effect=[False, True]
        ):
            result = MODULE.start_conversation(
                "https://app.all-hands.dev",
                {},
                "akukuusisto/battleweave",
                "continue",
                False,
                poll_attempts=1,
            )
        self.assertIsNone(result)

    def test_transient_poll_error_is_retried(self):
        class TransientResponse:
            status_code = 503
            headers = {}

            def raise_for_status(self):
                raise MODULE.requests.HTTPError("503", response=self)

        with patch.object(
            MODULE.requests,
            "post",
            return_value=FakeResponse({"id": "task-1", "status": "WORKING"}),
        ), patch.object(
            MODULE.requests,
            "get",
            side_effect=[
                TransientResponse(),
                FakeResponse(
                    [
                        {
                            "id": "task-1",
                            "status": "READY",
                            "app_conversation_id": "conv-1",
                        }
                    ]
                ),
            ],
        ), patch.object(
            MODULE.time, "sleep", return_value=None
        ), patch.object(
            MODULE, "budget_exhausted", return_value=False
        ):
            result = MODULE.start_conversation(
                "https://app.all-hands.dev",
                {},
                "akukuusisto/battleweave",
                "continue",
                False,
                poll_attempts=1,
            )
        self.assertEqual(result, "conv-1")

    def test_recent_start_task_blocks_create_retry(self):
        class TransientResponse:
            status_code = 503
            headers = {}

            def raise_for_status(self):
                raise MODULE.requests.HTTPError("503", response=self)

        with patch.object(
            MODULE.requests,
            "post",
            return_value=TransientResponse(),
        ), patch.object(
            MODULE.time, "sleep", return_value=None
        ), patch.object(
            MODULE, "budget_exhausted", return_value=False
        ), patch.object(
            MODULE, "has_recent_start_task", return_value=True
        ) as recent:
            result = MODULE.start_conversation(
                "https://app.all-hands.dev",
                {},
                "akukuusisto/battleweave",
                "continue",
                False,
                poll_attempts=1,
            )
        self.assertEqual(result, "replacement-start-skipped")
        self.assertEqual(recent.call_count, 1)

    def test_unrelated_start_task_cannot_complete_the_poll(self):
        with patch.object(
            MODULE.requests,
            "post",
            return_value=FakeResponse({"id": "task-1", "status": "WORKING"}),
        ), patch.object(
            MODULE.requests,
            "get",
            return_value=FakeResponse(
                [
                    {
                        "id": "other",
                        "status": "READY",
                        "app_conversation_id": "conv-other",
                    }
                ]
            ),
        ), patch.object(
            MODULE.time, "sleep", return_value=None
        ), patch.object(
            MODULE, "budget_exhausted", return_value=False
        ):
            result = MODULE.start_conversation(
                "https://app.all-hands.dev",
                {},
                "akukuusisto/battleweave",
                "continue",
                False,
                poll_attempts=1,
            )
        self.assertIsNone(result)

    def test_poll_uses_the_requested_start_task(self):
        with patch.object(
            MODULE.requests,
            "post",
            return_value=FakeResponse({"id": "task-1", "status": "WORKING"}),
        ), patch.object(
            MODULE.requests,
            "get",
            return_value=FakeResponse(
                [
                    {"id": "other", "status": "ERROR"},
                    {
                        "id": "task-1",
                        "status": "READY",
                        "app_conversation_id": "conv-1",
                    },
                ]
            ),
        ), patch.object(
            MODULE.time, "sleep", return_value=None
        ), patch.object(
            MODULE, "budget_exhausted", return_value=False
        ):
            result = MODULE.start_conversation(
                "https://app.all-hands.dev",
                {},
                "akukuusisto/battleweave",
                "continue",
                False,
                poll_attempts=1,
            )
        self.assertEqual(result, "conv-1")


class MalformedResponseTests(unittest.TestCase):
    def test_start_conversation_survives_malformed_json(self):
        class BadJsonResponse:
            def raise_for_status(self):
                return None

            def json(self):
                raise ValueError("bad json")

        with patch.object(
            MODULE.requests, "post", return_value=BadJsonResponse()
        ):
            result = MODULE.start_conversation(
                "https://app.all-hands.dev",
                {},
                "akukuusisto/battleweave",
                "continue",
                False,
            )
        self.assertIsNone(result)

    def test_resume_wait_treats_malformed_response_as_transient(self):
        original_get = MODULE.get_conversation
        original_budget = MODULE.budget_exhausted
        try:
            def broken(*args, **kwargs):
                raise ValueError("bad json")

            MODULE.get_conversation = broken
            MODULE.budget_exhausted = lambda: False
            result = MODULE.wait_for_resumed_sandbox(
                "https://app.all-hands.dev",
                {},
                "conversation-1",
                "sandbox-1",
                timeout=0,
                interval=1,
            )
            self.assertEqual(result, MODULE.WAIT_TIMEOUT)
        finally:
            MODULE.get_conversation = original_get
            MODULE.budget_exhausted = original_budget


class TryResumeTests(unittest.TestCase):
    def _resume(self, status_code):
        original = MODULE.requests
        try:
            MODULE.requests = _ResumeRequests(status_code)
            return MODULE.try_resume(
                "https://app.all-hands.dev", {}, "sandbox-1", False
            )
        finally:
            MODULE.requests = original

    def test_budget_exhausted_does_not_post(self):
        original_budget = MODULE.budget_exhausted
        original = MODULE.requests
        try:
            MODULE.budget_exhausted = lambda: True
            MODULE.requests = _ResumeRequests(200)
            result = MODULE.try_resume(
                "https://app.all-hands.dev", {}, "sandbox-1", False
            )
        finally:
            MODULE.budget_exhausted = original_budget
            MODULE.requests = original
        self.assertEqual(result, MODULE.RESUME_TRANSIENT)

    def test_success_is_ok(self):
        self.assertEqual(self._resume(200), MODULE.RESUME_OK)

    def test_conflict_is_transient(self):
        self.assertEqual(self._resume(409), MODULE.RESUME_TRANSIENT)

    def test_retryable_server_error_is_transient(self):
        self.assertEqual(self._resume(503), MODULE.RESUME_TRANSIENT)

    def test_client_error_is_permanent(self):
        self.assertEqual(self._resume(400), MODULE.RESUME_PERMANENT)

    def test_gone_sandbox_is_gone(self):
        self.assertEqual(self._resume(404), MODULE.RESUME_GONE)
        self.assertEqual(self._resume(410), MODULE.RESUME_GONE)

    def test_network_error_is_transient(self):
        class TimeoutRequests:
            def post(self, *args, **kwargs):
                raise RuntimeError("ReadTimeout")

        original = MODULE.requests
        try:
            MODULE.requests = TimeoutRequests()
            result = MODULE.try_resume(
                "https://app.all-hands.dev", {}, "sandbox-1", False
            )
        finally:
            MODULE.requests = original
        self.assertEqual(result, MODULE.RESUME_TRANSIENT)


class ArchivedConversationTests(unittest.TestCase):
    """Arkistoitu conversation (HTTP 410/404) on menetetty, ei tilap\u00e4inen virhe.

    OpenHands vastaa arkistoituun conversationiin
    {"detail": "Conversation is archived. The sandbox no longer exists."}
    eik\u00e4 nudge voi koskaan menn\u00e4 l\u00e4pi. Repositorio pit\u00e4\u00e4 saada uusi
    conversation sen sijaan ett\u00e4 se j\u00e4isi ikuisesti kuolleeksi.
    """

    conversation = {
        "conversation_url": "",
        "session_api_key": "",
        "sandbox_status": "ERROR",
        "execution_status": None,
        "updated_at": "2026-10-01T10:00:00Z",
        "title": "archived agent",
        "sandbox_id": "sandbox-1",
    }

    def _send_with(self, status_code):
        original = MODULE.requests
        fake = _NudgeRequests(status_code)
        MODULE.requests = fake
        try:
            with self.assertRaises(MODULE.ConversationNotFound):
                MODULE.send_nudge(
                    "https://app.all-hands.dev",
                    {},
                    "conversation-1",
                    "text",
                    False,
                    self.conversation,
                )
        finally:
            MODULE.requests = original
        return fake

    def test_archived_conversation_is_reported_as_gone(self):
        fake = self._send_with(410)
        # Arkistoituun conversationiin ei yritet\u00e4 runtime-fallbackia.
        self.assertFalse(any(url.endswith("/events") for url in fake.urls))

    def test_deleted_conversation_is_reported_as_gone(self):
        self._send_with(404)

    def test_runtime_events_gone_is_reported_as_gone(self):
        original = MODULE.requests
        fake = _NudgeRequests(500, events_status=410)
        MODULE.requests = fake
        conversation = dict(self.conversation)
        conversation["conversation_url"] = "https://runtime.example/api"
        conversation["session_api_key"] = "session-key"
        try:
            with self.assertRaises(MODULE.ConversationNotFound):
                MODULE.send_nudge(
                    "https://app.all-hands.dev",
                    {},
                    "conversation-1",
                    "text",
                    False,
                    conversation,
                )
        finally:
            MODULE.requests = original
        self.assertFalse(any(url.endswith("/run") for url in fake.urls))

    def test_a_starting_sandbox_falls_back_to_runtime(self):
        # 409 ei ole menetetty conversation: nudgea yritet\u00e4\u00e4n runtime-API:n kautta.
        original = MODULE.requests
        fake = _NudgeRequests(409)
        MODULE.requests = fake
        try:
            conversation = dict(self.conversation)
            conversation["conversation_url"] = "https://runtime.example/api"
            conversation["session_api_key"] = "session-key"
            ok = MODULE.send_nudge(
                "https://app.all-hands.dev",
                {},
                "conversation-1",
                "text",
                False,
                conversation,
            )
        finally:
            MODULE.requests = original
        self.assertEqual(ok, MODULE.NUDGE_SENT)

    def test_check_conversation_turns_a_gone_conversation_into_recovery(self):
        original_get = MODULE.get_conversation
        original_activity = MODULE.latest_activity_ts
        original_events = MODULE.fetch_recent_events
        original_nudge = MODULE.send_nudge
        try:
            MODULE.get_conversation = lambda *a, **k: dict(self.conversation)
            MODULE.latest_activity_ts = lambda *a: MODULE.time.time() - 3600
            MODULE.fetch_recent_events = lambda *a, **k: []

            def raise_gone(*a, **k):
                raise MODULE.ConversationNotFound("conversation-1")

            MODULE.send_nudge = raise_gone
            outcome = MODULE.check_conversation(
                "https://app.all-hands.dev",
                {},
                "conversation-1",
                keepalive_args(),
                {"nudges": {}, "last_resume": {}, "new_conversations": set()},
            )
        finally:
            MODULE.get_conversation = original_get
            MODULE.latest_activity_ts = original_activity
            MODULE.fetch_recent_events = original_events
            MODULE.send_nudge = original_nudge
        # "not-found" kuuluu palautettaviin outcomeihin, joten main() korvaa
        # conversationin uudella sen sijaan ett\u00e4 repo j\u00e4isi kuolleeksi.
        self.assertEqual(outcome, "not-found")
        self.assertTrue(MODULE.outcome_matches(outcome, MODULE.RECOVERY_OUTCOMES))


class _TitleRequests:
    """Tallentaa PATCH-payloadit otsikon synkronointia varten."""

    def __init__(self, status_code=200, error=None):
        self.status_code = status_code
        self.error = error
        self.payloads = []

    def patch(self, url, **kwargs):
        if self.error:
            raise self.error
        self.payloads.append(kwargs.get("json"))
        return _StubResponse(self.status_code, "ok")


class TitleSyncTests(unittest.TestCase):
    """Jokainen hallittu conversation nimetään repositorion nimellä.

    Omistaja ("akukuusisto/") jätetään pois, koska se on UI:ssa pelkkää
    kohinaa: otsikko alkaa aina pelkällä repositorion nimellä.
    """

    def test_desired_title_prefixes_the_repository_without_the_owner(self):
        self.assertEqual(
            MODULE.desired_conversation_title(
                "BuildHorizon", "org/build-horizon-pilot"
            ),
            "build-horizon-pilot: BuildHorizon",
        )

    def test_desired_title_never_contains_the_owner(self):
        title = MODULE.desired_conversation_title("agent", "akukuusisto/toolbox")
        self.assertEqual(title, "toolbox: agent")
        self.assertNotIn("/", title)

    def test_legacy_title_with_owner_is_migrated(self):
        # Vanha "owner/repo: ..." -otsikko siivotaan kertaalleen puhtaaksi.
        self.assertEqual(
            MODULE.desired_conversation_title(
                "org/toolbox: jatka looppia", "org/toolbox"
            ),
            "toolbox: jatka looppia",
        )

    def test_desired_title_is_none_when_already_prefixed(self):
        self.assertIsNone(
            MODULE.desired_conversation_title(
                "toolbox: jatka looppia", "org/toolbox"
            )
        )

    def test_desired_title_strips_emoji_and_repeated_repo_name(self):
        self.assertEqual(
            MODULE.desired_conversation_title(
                "\U0001f527 Toolbox: Continue the loop", "org/toolbox"
            ),
            "toolbox: Continue the loop",
        )

    def test_desired_title_uses_default_suffix_for_empty_title(self):
        self.assertEqual(
            MODULE.desired_conversation_title("", "org/toolbox"),
            "toolbox: keepalive",
        )

    def test_desired_title_is_none_without_repository(self):
        self.assertIsNone(MODULE.desired_conversation_title("anything", ""))

    def _sync(self, current_title, args=None, fake=None):
        original = MODULE.requests
        try:
            fake = fake or _TitleRequests()
            MODULE.requests = fake
            changed = MODULE.sync_conversation_title(
                "https://app.all-hands.dev",
                {},
                "conversation-1",
                "org/toolbox",
                current_title,
                args or keepalive_args(),
            )
            return changed, fake.payloads
        finally:
            MODULE.requests = original

    def test_sync_skips_the_api_when_the_title_is_already_fine(self):
        changed, payloads = self._sync("toolbox: keepalive")
        self.assertFalse(changed)
        self.assertEqual(payloads, [])

    def test_sync_does_not_patch_after_budget_exhausted(self):
        original_budget = MODULE.budget_exhausted
        try:
            MODULE.budget_exhausted = lambda: True
            changed, payloads = self._sync("old title")
        finally:
            MODULE.budget_exhausted = original_budget
        self.assertFalse(changed)
        self.assertEqual(payloads, [])

    def test_sync_patches_only_the_title_field(self):
        changed, payloads = self._sync("Toolbox: jatka looppia")
        self.assertTrue(changed)
        self.assertEqual(payloads, [{"title": "toolbox: jatka looppia"}])

    def test_sync_writes_nothing_in_dry_run(self):
        changed, payloads = self._sync(
            "Toolbox: jatka looppia", args=keepalive_args(dry_run=True)
        )
        self.assertFalse(changed)
        self.assertEqual(payloads, [])

    def test_sync_can_be_disabled(self):
        changed, payloads = self._sync(
            "Toolbox: jatka loppia", args=keepalive_args(title_sync=False)
        )
        self.assertFalse(changed)
        self.assertEqual(payloads, [])

    def test_sync_reports_failure_without_raising(self):
        changed, payloads = self._sync(
            "Toolbox: jatka looppia", fake=_TitleRequests(status_code=403)
        )
        self.assertFalse(changed)
        self.assertEqual(payloads, [{"title": "toolbox: jatka looppia"}])

    def test_sync_survives_a_network_error(self):
        changed, _ = self._sync(
            "Toolbox: jatka looppia", fake=_TitleRequests(error=RuntimeError("down"))
        )
        self.assertFalse(changed)

    def test_check_conversation_syncs_the_title_it_manages(self):
        original_get = MODULE.get_conversation
        original_activity = MODULE.latest_activity_ts
        original_requests = MODULE.requests
        fake = _TitleRequests()
        try:
            MODULE.requests = fake
            MODULE.get_conversation = lambda *a: {
                "sandbox_status": "RUNNING",
                "execution_status": "running",
                "updated_at": "2026-10-07T10:00:00Z",
                "title": "Toolbox loop",
                "selected_repository": "org/toolbox",
                "sandbox_id": "sandbox-1",
            }
            MODULE.latest_activity_ts = lambda *a: MODULE.time.time()
            outcome = MODULE.check_conversation(
                "https://app.all-hands.dev",
                {},
                "conversation-1",
                keepalive_args(),
                {"nudges": {}, "last_resume": {}, "new_conversations": set()},
            )
        finally:
            MODULE.get_conversation = original_get
            MODULE.latest_activity_ts = original_activity
            MODULE.requests = original_requests
        self.assertEqual(outcome, "running")
        # repo-nimi siivotaan pois otsikon alusta, ettei se toistu, eikä
        # omistajaa koskaan kirjoiteta otsikkoon.
        self.assertEqual(fake.payloads, [{"title": "toolbox: loop"}])


class LatestActivityTimestampTests(unittest.TestCase):
    def setUp(self):
        self.original_fetch = MODULE.fetch_recent_events

    def tearDown(self):
        MODULE.fetch_recent_events = self.original_fetch

    def test_event_history_wins_over_newer_updated_at_after_resume(self):
        events = [
            user_event(timestamp="2026-10-17T06:30:00Z"),
            agent_event(timestamp="2026-10-17T06:40:00Z"),
        ]
        MODULE.fetch_recent_events = lambda *a, **k: events
        updated_ts = MODULE.parse_updated_at("2026-10-17T07:00:00Z")

        actual = MODULE.latest_activity_ts("https://app.all-hands.dev", {}, "conversation-1", updated_ts)

        self.assertEqual(actual, MODULE.parse_updated_at("2026-10-17T06:40:00Z"))

    def test_updated_at_is_fallback_when_event_history_has_no_timestamps(self):
        MODULE.fetch_recent_events = lambda *a, **k: [{"source": "agent", "llm_message": {"content": "hello"}}]
        updated_ts = MODULE.parse_updated_at("2026-10-17T07:00:00Z")

        actual = MODULE.latest_activity_ts("https://app.all-hands.dev", {}, "conversation-1", updated_ts)

        self.assertEqual(actual, updated_ts)

    def test_updated_at_is_fallback_when_event_lookup_fails(self):
        MODULE.fetch_recent_events = lambda *a, **k: None
        updated_ts = MODULE.parse_updated_at("2026-10-17T07:00:00Z")

        actual = MODULE.latest_activity_ts("https://app.all-hands.dev", {}, "conversation-1", updated_ts)

        self.assertEqual(actual, updated_ts)


class ResumeRecoveryTests(unittest.TestCase):
    """Resume on asynkroninen: nudgea ei laheteta ennen kuin sandbox on RUNNING."""

    def _args(self, **overrides):
        from types import SimpleNamespace
        values = dict(
            dry_run=False,
            nudge="continue",
            nudge_mode="loop",
            no_done_check=True,
            resume_cooldown=900,
            resume_wait_seconds=90,
            resume_poll_interval=1,
            idle_timeout=900,
            min_nudge_interval=900,
            max_stalled_nudges=4,
            run_budget=420,
            fail_on_attention=False,
            verbose=False,
            title_sync=True,
        )
        values.update(overrides)
        return SimpleNamespace(**values)

    def _conversation(self, status):
        return {
            "sandbox_status": status,
            "execution_status": None,
            "updated_at": "2026-10-01T10:00:00Z",
            "title": "resumed agent",
            "sandbox_id": "sandbox-1",
        }

    def _run(self, args, statuses, resume=True, activity_offset=3600):
        original_get = MODULE.get_conversation
        original_activity = MODULE.latest_activity_ts
        original_resume = MODULE.try_resume
        original_nudge = MODULE.send_nudge
        original_sleep = MODULE.time.sleep
        try:
            statuses_iter = iter(statuses)
            MODULE.get_conversation = lambda *a, **k: self._conversation(
                next(statuses_iter)
            )
            MODULE.latest_activity_ts = (
                lambda *a: MODULE.time.time() - activity_offset
            )
            MODULE.try_resume = lambda *a: MODULE.RESUME_OK if resume else MODULE.RESUME_PERMANENT
            calls = []
            MODULE.send_nudge = lambda *a: calls.append(a) or MODULE.NUDGE_SENT
            MODULE.time.sleep = lambda *a: None
            outcome = MODULE.check_conversation(
                "https://app.all-hands.dev",
                {},
                "conversation-1",
                args,
                {"nudges": {}, "last_resume": {}, "new_conversations": set()},
            )
            return outcome, calls
        finally:
            MODULE.get_conversation = original_get
            MODULE.latest_activity_ts = original_activity
            MODULE.try_resume = original_resume
            MODULE.send_nudge = original_nudge
            MODULE.time.sleep = original_sleep

    def test_paused_sandbox_waits_until_running_before_nudging(self):
        outcome, calls = self._run(
            self._args(), ["PAUSED", "STARTING", "RUNNING"]
        )
        self.assertEqual(outcome, "resumed->nudged")
        self.assertEqual(len(calls), 1)

    def test_resume_below_threshold_waits_without_early_nudge(self):
        # Preserve the 900s idle threshold using event history after resume.
        outcome, calls = self._run(
            self._args(),
            ["PAUSED", "STARTING", "RUNNING"],
            activity_offset=899,
        )
        self.assertEqual(outcome, "resumed")
        self.assertEqual(calls, [])

    def test_resume_nudges_after_fifteen_minutes_idle(self):
        # A resumed agent that has been idle longer than 900s should be nudged
        # in the same pass, not left running until a later scheduled run.
        outcome, calls = self._run(
            self._args(),
            ["PAUSED", "STARTING", "RUNNING"],
            activity_offset=901,
        )
        self.assertEqual(outcome, "resumed->nudged")
        self.assertEqual(len(calls), 1)

    def test_resume_does_not_bypass_minimum_nudge_interval(self):
        # Resume must not bypass the configured 900s idle threshold.
        outcome, calls = self._run(
            self._args(),
            ["PAUSED", "STARTING", "RUNNING"],
            activity_offset=800,
        )
        self.assertEqual(outcome, "resumed")
        self.assertEqual(calls, [])

    def test_resume_still_waits_when_original_idle_is_far_below_threshold(self):
        outcome, calls = self._run(
            self._args(),
            ["PAUSED", "STARTING", "RUNNING"],
            activity_offset=100,
        )
        self.assertEqual(outcome, "resumed")
        self.assertEqual(calls, [])

    def test_nudge_is_sent_only_after_the_sandbox_is_running(self):
        original_get = MODULE.get_conversation
        original_activity = MODULE.latest_activity_ts
        original_resume = MODULE.try_resume
        original_nudge = MODULE.send_nudge
        original_sleep = MODULE.time.sleep
        try:
            seen = []
            statuses = iter(["PAUSED", "STARTING", "RUNNING"])

            def fake_get(*a, **k):
                seen.append(next(statuses))
                return self._conversation(seen[-1])

            MODULE.get_conversation = fake_get
            MODULE.latest_activity_ts = lambda *a: MODULE.time.time() - 3600
            MODULE.try_resume = lambda *a: MODULE.RESUME_OK
            nudged_when = []
            MODULE.send_nudge = lambda *a: nudged_when.append(list(seen)) or MODULE.NUDGE_SENT
            MODULE.time.sleep = lambda *a: None
            outcome = MODULE.check_conversation(
                "https://app.all-hands.dev",
                {},
                "conversation-1",
                self._args(),
                {"nudges": {}, "last_resume": {}, "new_conversations": set()},
            )
        finally:
            MODULE.get_conversation = original_get
            MODULE.latest_activity_ts = original_activity
            MODULE.try_resume = original_resume
            MODULE.send_nudge = original_nudge
            MODULE.time.sleep = original_sleep
        self.assertEqual(outcome, "resumed->nudged")
        # Nudge lähti vasta kun sandbox oli RUNNING, ei vielä STARTING-tilassa.
        self.assertEqual(nudged_when, [["PAUSED", "STARTING", "RUNNING"]])

    def test_paused_sandbox_that_never_becomes_ready_reports_resuming(self):
        outcome, calls = self._run(
            self._args(resume_wait_seconds=0), ["PAUSED", "STARTING"]
        )
        self.assertEqual(outcome, "resuming")
        self.assertEqual(calls, [])

    def test_budget_exhaustion_before_lookup_skips_the_request(self):
        original_budget = MODULE.budget_exhausted
        original_get = MODULE.get_conversation
        calls = []
        try:
            MODULE.budget_exhausted = lambda: True
            MODULE.get_conversation = lambda *a: calls.append(a) or {}
            outcome = MODULE.check_conversation(
                "https://app.all-hands.dev",
                {},
                "conversation-1",
                self._args(),
                {"nudges": {}, "last_resume": {}, "new_conversations": set()},
            )
        finally:
            MODULE.budget_exhausted = original_budget
            MODULE.get_conversation = original_get
        self.assertEqual(outcome, "budget-exhausted")
        self.assertEqual(calls, [])

    def test_budget_exhaustion_before_nudge_is_not_in_progress(self):
        original_budget = MODULE.budget_exhausted
        try:
            MODULE.budget_exhausted = lambda: True
            outcome, calls = self._run(self._args(), ["RUNNING"])
            self.assertEqual(outcome, "budget-exhausted")
            self.assertEqual(calls, [])
        finally:
            MODULE.budget_exhausted = original_budget

    def test_resume_wait_budget_exhaustion_is_not_in_progress(self):
        original_budget = MODULE.budget_exhausted
        try:
            MODULE.budget_exhausted = lambda: True
            outcome, calls = self._run(
                self._args(resume_wait_seconds=0), ["PAUSED", "STARTING"]
            )
            self.assertEqual(outcome, "budget-exhausted")
            self.assertEqual(calls, [])
        finally:
            MODULE.budget_exhausted = original_budget

    def test_resume_wait_error_is_reported_as_resume_failed(self):
        outcome, calls = self._run(self._args(), ["PAUSED", "ERROR"])
        self.assertEqual(outcome, "resume-failed")
        self.assertEqual(calls, [])

    def test_resume_wait_missing_conversation_triggers_recovery(self):
        outcome, calls = self._run(self._args(), ["PAUSED", "MISSING"])
        self.assertEqual(outcome, "not-found")
        self.assertEqual(calls, [])

    def test_failed_resume_reports_failure_without_nudging(self):
        outcome, calls = self._run(self._args(), ["PAUSED"], resume=False)
        self.assertEqual(outcome, "resume-failed")
        self.assertEqual(calls, [])

    def test_dry_run_resume_is_not_waited_on(self):
        outcome, calls = self._run(self._args(dry_run=True), ["PAUSED"])
        self.assertEqual(outcome, "resumed")
        self.assertEqual(calls, [])

    def test_wait_reports_error_when_the_sandbox_errors(self):
        original_get = MODULE.get_conversation
        original_sleep = MODULE.time.sleep
        try:
            MODULE.get_conversation = lambda *a, **k: self._conversation("ERROR")
            MODULE.time.sleep = lambda *a: None
            ready = MODULE.wait_for_resumed_sandbox(
                "https://app.all-hands.dev", {}, "conversation-1", "sandbox-1"
            )
        finally:
            MODULE.get_conversation = original_get
            MODULE.time.sleep = original_sleep
        self.assertEqual(ready, MODULE.WAIT_ERROR)

    def test_wait_returns_running_once_ready(self):
        original_get = MODULE.get_conversation
        original_sleep = MODULE.time.sleep
        statuses = iter(["STARTING", "RUNNING"])
        try:
            MODULE.get_conversation = lambda *a, **k: self._conversation(next(statuses))
            MODULE.time.sleep = lambda *a: None
            ready = MODULE.wait_for_resumed_sandbox(
                "https://app.all-hands.dev", {}, "conversation-1", "sandbox-1"
            )
        finally:
            MODULE.get_conversation = original_get
            MODULE.time.sleep = original_sleep
        self.assertEqual(ready, MODULE.WAIT_RUNNING)

    def test_wait_retries_a_transient_error(self):
        original_get = MODULE.get_conversation
        original_sleep = MODULE.time.sleep
        calls = []

        def flaky(*args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                raise MODULE.requests.ConnectionError("blip")
            return self._conversation("RUNNING")

        try:
            MODULE.get_conversation = flaky
            MODULE.time.sleep = lambda *a: None
            ready = MODULE.wait_for_resumed_sandbox(
                "https://app.all-hands.dev",
                {},
                "conversation-1",
                "sandbox-1",
                timeout=5,
            )
        finally:
            MODULE.get_conversation = original_get
            MODULE.time.sleep = original_sleep
        self.assertEqual(ready, MODULE.WAIT_RUNNING)
        self.assertEqual(len(calls), 2)

    def test_wait_stops_on_a_permanent_error(self):
        original_get = MODULE.get_conversation
        original_sleep = MODULE.time.sleep
        calls = []

        def unauthorized(*args, **kwargs):
            calls.append(1)
            response = type("Response", (), {"status_code": 401})()
            raise MODULE.requests.HTTPError("unauthorized", response=response)

        try:
            MODULE.get_conversation = unauthorized
            MODULE.time.sleep = lambda *a: None
            ready = MODULE.wait_for_resumed_sandbox(
                "https://app.all-hands.dev",
                {},
                "conversation-1",
                "sandbox-1",
                timeout=5,
            )
        finally:
            MODULE.get_conversation = original_get
            MODULE.time.sleep = original_sleep
        self.assertEqual(ready, MODULE.WAIT_PERMANENT)
        self.assertEqual(len(calls), 1)

    def test_wait_stops_when_run_budget_is_exhausted(self):
        original_get = MODULE.get_conversation
        original_sleep = MODULE.time.sleep
        calls = []
        MODULE.set_budget_deadline(MODULE.time.monotonic() - 1)
        try:
            MODULE.get_conversation = (
                lambda *a, **k: calls.append(1) or self._conversation("STARTING")
            )
            MODULE.time.sleep = lambda *a: self.fail("budget-exhausted wait slept")
            ready = MODULE.wait_for_resumed_sandbox(
                "https://app.all-hands.dev",
                {},
                "conversation-1",
                "sandbox-1",
                timeout=90,
            )
        finally:
            MODULE.get_conversation = original_get
            MODULE.time.sleep = original_sleep
            MODULE.set_budget_deadline(0.0)
        self.assertEqual(ready, MODULE.WAIT_BUDGET)
        self.assertEqual(calls, [])


class RetryStreakTests(unittest.TestCase):
    def test_state_key_is_case_insensitive(self):
        self.assertEqual(
            MODULE.retry_state_key("ABC-123"),
            MODULE.retry_state_key("abc-123"),
        )

    def test_incomplete_discovery_keeps_all_streaks(self):
        key = MODULE.retry_state_key("conv")
        streaks = {key: {"outcome": "nudge-retry", "count": 3}}
        MODULE.prune_retry_streaks(
            streaks, [("org/one", "other", "nudged")], complete=False
        )
        self.assertEqual(streaks, {key: {"outcome": "nudge-retry", "count": 3}})

    def test_complete_discovery_prunes_unseen_streaks(self):
        key = MODULE.retry_state_key("conv")
        streaks = {key: {"outcome": "nudge-retry", "count": 3}}
        MODULE.prune_retry_streaks(
            streaks, [("org/one", "other", "nudged")], complete=True
        )
        self.assertEqual(streaks, {})

    def test_streak_increments_only_for_the_same_retry(self):
        key = MODULE.retry_state_key("conv")
        streaks = {}
        MODULE.update_retry_streak(streaks, "conv", "nudge-retry")
        MODULE.update_retry_streak(streaks, "conv", "nudge-retry")
        self.assertEqual(streaks[key], {"outcome": "nudge-retry", "count": 2})

        MODULE.update_retry_streak(streaks, "conv", "resume-retry")
        self.assertEqual(streaks[key], {"outcome": "resume-retry", "count": 1})

        MODULE.update_retry_streak(streaks, "conv", "running")
        self.assertNotIn(key, streaks)

    def test_budget_exhaustion_preserves_a_retry_streak(self):
        key = MODULE.retry_state_key("conv")
        streaks = {key: {"outcome": "nudge-retry", "count": 3}}
        MODULE.update_retry_streak(streaks, "conv", "budget-exhausted")
        self.assertEqual(streaks[key], {"outcome": "nudge-retry", "count": 3})

    def test_cooldown_pause_preserves_a_resuming_streak(self):
        key = MODULE.retry_state_key("conv")
        streaks = {key: {"outcome": "resuming", "count": 2}}
        MODULE.update_retry_streak(streaks, "conv", "paused")
        self.assertEqual(streaks[key], {"outcome": "resuming", "count": 2})

    def test_cooldown_pause_preserves_a_resume_retry_streak(self):
        key = MODULE.retry_state_key("conv")
        streaks = {key: {"outcome": "resume-retry", "count": 2}}
        MODULE.update_retry_streak(streaks, "conv", "paused")
        self.assertEqual(streaks[key], {"outcome": "resume-retry", "count": 2})

    def test_pause_clears_an_unrelated_retry_streak(self):
        key = MODULE.retry_state_key("conv")
        streaks = {key: {"outcome": "nudge-retry", "count": 2}}
        MODULE.update_retry_streak(streaks, "conv", "paused")
        self.assertNotIn(key, streaks)

    def test_streak_is_cleared_by_a_healthy_outcome(self):
        key = MODULE.retry_state_key("conv")
        streaks = {key: {"outcome": "nudge-retry", "count": 3}}
        MODULE.update_retry_streak(streaks, "conv", "resumed->nudged")
        self.assertEqual(streaks, {})

    def test_threshold_turns_a_retry_into_an_at_risk_outcome(self):
        key = MODULE.retry_state_key("conv")
        streaks = {key: {"outcome": "nudge-retry", "count": 3}}
        results = [("org/repo", "conv", "nudge-retry")]
        escalated = MODULE.escalate_stuck_retries(results, streaks, 3)
        self.assertEqual(escalated, [("org/repo", "conv", "nudge-retry-stuck")])
        self.assertIn(
            MODULE.final_outcome(escalated[0][2]), MODULE.AT_RISK_OUTCOMES
        )

    def test_repeated_resuming_escalates_to_a_recoverable_risk(self):
        key = MODULE.retry_state_key("conv")
        streaks = {key: {"outcome": "resuming", "count": 3}}
        results = [("org/repo", "conv", "resuming")]
        escalated = MODULE.escalate_stuck_retries(results, streaks, 3)
        self.assertEqual(escalated, [("org/repo", "conv", "resuming-stuck")])
        self.assertIn(
            MODULE.final_outcome(escalated[0][2]), MODULE.AT_RISK_OUTCOMES
        )
        self.assertIn(
            MODULE.final_outcome(escalated[0][2]), MODULE.RECOVERY_OUTCOMES
        )

    def test_threshold_keeps_an_early_retry_in_progress(self):
        key = MODULE.retry_state_key("conv")
        streaks = {key: {"outcome": "nudge-retry", "count": 2}}
        results = [("org/repo", "conv", "nudge-retry")]
        escalated = MODULE.escalate_stuck_retries(results, streaks, 3)
        self.assertEqual(escalated, results)

    def test_resumed_retry_escalates_with_the_prefix_intact(self):
        key = MODULE.retry_state_key("conv")
        streaks = {key: {"outcome": "nudge-retry", "count": 3}}
        results = [("org/repo", "conv", "resumed->nudge-retry")]
        escalated = MODULE.escalate_stuck_retries(results, streaks, 3)
        self.assertEqual(
            escalated, [("org/repo", "conv", "resumed->nudge-retry-stuck")]
        )
        self.assertEqual(MODULE.final_outcome(escalated[0][2]), "nudge-retry-stuck")

    def test_stale_conversation_streak_is_pruned(self):
        old_key = MODULE.retry_state_key("old")
        current_key = MODULE.retry_state_key("current")
        streaks = {
            old_key: {"outcome": "nudge-retry", "count": 3},
            current_key: {"outcome": "resume-retry", "count": 1},
        }
        MODULE.prune_retry_streaks(streaks, [("org/repo", "current", "resume-retry")])
        self.assertEqual(
            streaks, {current_key: {"outcome": "resume-retry", "count": 1}}
        )

    def test_budget_exhausted_run_keeps_all_streaks(self):
        key = MODULE.retry_state_key("conv")
        streaks = {key: {"outcome": "nudge-retry", "count": 3}}
        MODULE.prune_retry_streaks(
            streaks,
            [
                ("org/skipped", "", "budget-exhausted"),
                ("org/checked", "other", "running"),
            ],
        )
        self.assertEqual(streaks, {key: {"outcome": "nudge-retry", "count": 3}})

    def test_empty_run_keeps_all_streaks(self):
        key = MODULE.retry_state_key("conv")
        streaks = {key: {"outcome": "nudge-retry", "count": 3}}
        MODULE.prune_retry_streaks(streaks, [])
        self.assertEqual(streaks, {key: {"outcome": "nudge-retry", "count": 3}})

    def test_state_file_round_trip(self):
        streaks = {
            MODULE.retry_state_key("conv"): {
                "outcome": "resume-retry",
                "count": 2,
            }
        }
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = str(pathlib.Path(tmp_dir) / "state.json")
            MODULE.save_state(path, streaks, {})
            self.assertEqual(MODULE.load_state(path), (streaks, {}))

    def test_state_save_failure_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = pathlib.Path(tmp_dir) / "state.json"
            path.mkdir()
            error = MODULE.save_state(str(path), {}, {})
        self.assertTrue(error)

    def test_state_round_trip_keeps_resume_times(self):
        key = MODULE.retry_state_key("conv")
        streaks = {key: {"outcome": "resume-retry", "count": 2}}
        resume_times = {key: 1234.5}
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = str(pathlib.Path(tmp_dir) / "state.json")
            MODULE.save_state(path, streaks, resume_times)
            self.assertEqual(MODULE.load_state(path), (streaks, resume_times))

    def test_version_one_state_loads_streaks_without_resume_times(self):
        key = MODULE.retry_state_key("conv")
        payload = {
            "version": 1,
            "retry_streaks": {key: {"outcome": "nudge-retry", "count": 3}},
        }
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = pathlib.Path(tmp_dir) / "state.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            self.assertEqual(
                MODULE.load_state(str(path)),
                ({key: {"outcome": "nudge-retry", "count": 3}}, {}),
            )

    def test_resume_times_are_pruned_for_unchecked_conversations(self):
        old_key = MODULE.retry_state_key("old")
        current_key = MODULE.retry_state_key("current")
        resume_times = {old_key: 1.0, current_key: 2.0}
        MODULE.prune_resume_times(
            resume_times, [("org/repo", "current", "resumed")]
        )
        self.assertEqual(resume_times, {current_key: 2.0})

    def test_prune_resume_times_keeps_explicit_keys(self):
        old_key = MODULE.retry_state_key("fallback")
        current_key = MODULE.retry_state_key("current")
        resume_times = {old_key: 1.0, current_key: 2.0}
        MODULE.prune_resume_times(
            resume_times,
            [("org/repo", "current", "running")],
            keep={old_key},
        )
        self.assertEqual(resume_times, {old_key: 1.0, current_key: 2.0})

    def test_budget_and_incomplete_runs_keep_resume_times(self):
        key = MODULE.retry_state_key("conv")
        for complete, results in (
            (True, [("org/skipped", "", "budget-exhausted")]),
            (False, [("org/checked", "other", "running")]),
            (True, []),
        ):
            with self.subTest(complete=complete, results=results):
                resume_times = {key: 1.0}
                MODULE.prune_resume_times(resume_times, results, complete)
                self.assertEqual(resume_times, {key: 1.0})

    def test_state_file_does_not_contain_raw_resume_id(self):
        conversation_id = "3f0e2f0e-raw-conversation-id"
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = pathlib.Path(tmp_dir) / "state.json"
            MODULE.save_state(
                str(path), {}, {MODULE.retry_state_key(conversation_id): 1.0}
            )
            self.assertNotIn(conversation_id, path.read_text(encoding="utf-8"))

    def test_unknown_state_version_is_reported(self):
        payload = {"version": 99, "retry_streaks": {}}
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = pathlib.Path(tmp_dir) / "state.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaises(MODULE.StateFileError):
                MODULE.load_state(str(path))

    def test_state_file_does_not_contain_raw_conversation_id(self):
        conversation_id = "3f0e2f0e-raw-conversation-id"
        streaks = {}
        MODULE.update_retry_streak(streaks, conversation_id, "nudge-retry")
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = pathlib.Path(tmp_dir) / "state.json"
            MODULE.save_state(str(path), streaks, {})
            self.assertNotIn(conversation_id, path.read_text(encoding="utf-8"))

    def test_missing_state_file_is_ignored(self):
        self.assertEqual(MODULE.load_state(""), ({}, {}))
        with tempfile.TemporaryDirectory() as tmp_dir:
            missing = str(pathlib.Path(tmp_dir) / "missing.json")
            self.assertEqual(MODULE.load_state(missing), ({}, {}))

    def test_corrupt_state_file_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            corrupt = pathlib.Path(tmp_dir) / "corrupt.json"
            corrupt.write_text("{not json", encoding="utf-8")
            with self.assertRaises(MODULE.StateFileError):
                MODULE.load_state(str(corrupt))

    def test_non_finite_retry_count_is_ignored(self):
        payload = (
            '{"version": 2, "retry_streaks": '
            '{"abc": {"outcome": "resuming", "count": 1e999}}}'
        )
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = pathlib.Path(tmp_dir) / "state.json"
            path.write_text(payload, encoding="utf-8")
            streaks, resume_times = MODULE.load_state(str(path))
        self.assertEqual(streaks, {})
        self.assertEqual(resume_times, {})


class ContinuousModeTests(unittest.TestCase):
    def test_continuous_mode_recovers_a_lost_canonical(self):
        from types import SimpleNamespace

        class StopContinuous(Exception):
            pass

        args = SimpleNamespace(
            once=False,
            dry_run=False,
            discover=False,
            run_budget=0,
            base_url="https://app.all-hands.dev",
            idle_timeout=900,
            min_nudge_interval=900,
            max_stalled_nudges=4,
            interval=1,
            verbose=False,
            nudge="continue",
            nudge_mode="loop",
        )
        groups = {
            "org/repo": [
                {
                    "id": "canonical",
                    "selected_repository": "org/repo",
                    "sandbox_status": "RUNNING",
                }
            ]
        }
        outcomes = iter(["sandbox-missing", "nudged"])

        with patch.dict("os.environ", {"OPENHANDS_API_KEY": "test-key"}):
            with patch.object(MODULE, "parse_args", return_value=args):
                with patch.object(MODULE, "resolve_conversation_ids", return_value=[]):
                    with patch.object(MODULE, "resolve_skip_ids", return_value=set()):
                        with patch.object(
                            MODULE, "resolve_skip_repositories", return_value=set()
                        ):
                            with patch.object(
                                MODULE, "resolve_skip_title_prefixes", return_value=()
                            ):
                                with patch.object(
                                    MODULE,
                                    "collect_conversation_groups",
                                    return_value=(groups, True),
                                ):
                                    with patch.object(
                                        MODULE, "register_repository_labels"
                                    ):
                                        with patch.object(
                                            MODULE,
                                            "check_conversation",
                                            side_effect=lambda *a, **k: next(outcomes),
                                        ) as check:
                                            with patch.object(
                                                MODULE,
                                                "recover_repository_after_loss",
                                                return_value=("new", "sandbox-replaced"),
                                            ) as recover:
                                                with patch.object(
                                                    MODULE.time,
                                                    "sleep",
                                                    side_effect=StopContinuous,
                                                ):
                                                    with self.assertRaises(
                                                        StopContinuous
                                                    ):
                                                        MODULE.main()
        self.assertEqual(check.call_count, 2)
        self.assertEqual(check.call_args_list[1].args[2], "new")
        recover.assert_called_once()


class OutcomeClassificationTests(unittest.TestCase):
    def test_expected_transient_states_are_in_progress_not_risk(self):
        for outcome in ("starting", "resuming", "paused", "resumed", "idle-wait"):
            with self.subTest(outcome=outcome):
                self.assertIn(outcome, MODULE.IN_PROGRESS_OUTCOMES)
                self.assertNotIn(outcome, MODULE.AT_RISK_OUTCOMES)

    def test_recent_start_task_skip_is_in_progress_not_risk(self):
        self.assertIn(
            "replacement-start-skipped", MODULE.IN_PROGRESS_OUTCOMES
        )
        self.assertNotIn(
            "replacement-start-skipped", MODULE.AT_RISK_OUTCOMES
        )
        self.assertNotIn(
            "replacement-start-skipped", MODULE.TERMINAL_OUTCOMES
        )

    def test_real_failures_remain_risks(self):
        for outcome in (
            "resume-failed",
            "nudge-failed",
            "stalled",
            "starting-stuck",
            "not-running",
            "budget-exhausted",
            "nudge-retry-stuck",
            "resume-retry-stuck",
            "state-error",
        ):
            with self.subTest(outcome=outcome):
                self.assertIn(outcome, MODULE.AT_RISK_OUTCOMES)
                self.assertNotIn(outcome, MODULE.IN_PROGRESS_OUTCOMES)


if __name__ == "__main__":
    unittest.main()
