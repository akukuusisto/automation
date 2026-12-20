# OpenHands keepalive

This repository runs the scheduled keepalive for the OpenHands development
conversations. It keeps **exactly one canonical conversation per repository**
alive, resumes paused sandboxes, recovers lost conversations, and nudges an idle
agent back to work.

It is infrastructure, not a product application. The full behavioural contract
is in [`docs/BEHAVIOR.md`](docs/BEHAVIOR.md); this README is the entry point.

## What runs

| Path | Purpose |
|---|---|
| `scripts/openhands-keepalive.py` | The keepalive itself: discovery, canonical selection, resume, nudge, recovery, summary |
| `.github/workflows/openhands-keepalive.yml` | Validates every PR/push and runs the real keepalive on schedule or `workflow_dispatch` |
| `.github/workflows/keepalive-deadman.yml` | Fails when the latest default-branch non-dry-run dispatch is unsuccessful or older than ~45 minutes |
| `scripts/check-deadman.sh` | The dead-man check the workflow runs; covered by `tests/test_deadman_check.py` |
| `scripts/report_stats.py` | Summarizes downloaded reports: p50/p95/max, API calls, outcome distribution, attention and slowest rows, flags, budgets, full-row audit, first-to-last and baseline comparison, including discovery, dry-run, unattributed-API, budget, and count changes, and a regression gate |
| `scripts/validate_report.py` | Decides whether a report is safe to promote to the next comparison baseline |
| `docs/BEHAVIOR.md` | Selection, nudge, resume, recovery, redaction, and observability rules |
| `docs/ROADMAP.md` | Current state and the open decisions that need an owner |
| `tests/` | Unit tests plus an end-to-end test against a local fake OpenHands API |

The workflow deliberately separates validation from operation:

- `pull_request` and `push` runs only execute the tests. They never touch a real
  conversation.
- `schedule` and `workflow_dispatch` runs execute the keepalive after validation.

## Quick start

The only runtime dependency is [`requests`](https://pypi.org/project/requests/).

```sh
python3 -m pip install -r requirements.txt
python3 -m unittest discover -s tests -p 'test_*.py'
```

Check the effective settings without an API key or an API call:

```sh
python3 scripts/openhands-keepalive.py --check-config
```

The check rejects an invalid base URL, including plain HTTP for a remote host,
and malformed repository-scope entries. Its summary also shows how many seed
IDs and scope entries were loaded, so a missing or misnamed secret is visible
without printing any name or ID.

A dry run needs an OpenHands API key and a conversation id (or discovery
enabled). Do not put the key in a file or a shell history:

```sh
export OPENHANDS_API_KEY='...'
export OPENHANDS_CONVERSATION_IDS='...'
python3 scripts/openhands-keepalive.py --once --dry-run
```

Useful flags and environment variables are documented in
[`docs/BEHAVIOR.md`](docs/BEHAVIOR.md#environment-variables). The most important
ones are `OPENHANDS_NUDGE_MODE`, `OPENHANDS_IDLE_TIMEOUT`,
`OPENHANDS_RUN_BUDGET_SECONDS`, `OPENHANDS_REPOSITORY_BUDGET_SECONDS`,
`OPENHANDS_FAIL_ON_RISK`, and the repository scoping variables below.

### Repository scoping

`OPENHANDS_ONLY_REPOSITORIES` is an allowlist and `OPENHANDS_SKIP_REPOSITORIES`
is a denylist. Both accept comma-separated `owner/repo` entries and
`owner/*` for a whole owner. Matching is case-insensitive.

- Empty allowlist means every discovered repository is managed.
- A denylist entry wins if a repository matches both lists.
- Malformed entries abort the run before any API call.

Prefer the allowlist when the set of managed repositories is small and stable.
It keeps new repositories out until they are added explicitly.

## How the loop behaves

- One canonical conversation per repository. A newer conversation with a usable
  sandbox replaces an older one; a broken newest conversation does not mask an
  older working one.
- Disposable environment and API probes are excluded by title prefix, so a probe
  cannot become the canonical agent or consume a repository's nudge budget. Add
  prefixes with `OPENHANDS_SKIP_TITLE_PREFIXES`.
- A transient nudge or resume failure is retried on the next pass. A resume
  retry respects the persisted resume cooldown. Retry counts persist between
  runs; after four consecutive failures the run fails as at risk instead of
  staying green forever. A corrupt state file is reported as `state-error`,
  fails the run once, and is replaced with a valid state file.
- `loop` mode never stops. When an agent runs out of work, the nudge ladder asks
  it to continue current work, take the next roadmap/issue item, or start a new
  improvement. A research/recommendation PR is left for human review and is not
  merged.
- `task` mode still stops on `DONE`.
- Every keepalive run writes a redacted `keepalive-report.json` and uploads it
  as a 14-day artifact. The report has a versioned schema, one row per managed
  repository, and counts for repositories and probe conversations excluded by
  the scope lists, so a dashboard can consume it without parsing the log.
- `OPENHANDS_REPOSITORY_BUDGET_SECONDS` optionally caps one repository's work
  in `--once` runs. A slow repository then stops early instead of consuming the
  whole run budget; the next repository still gets a turn. The workflow sets
  90 seconds by default; the script default is 0, and 0 disables the cap. A
  non-zero value is rejected outside `--once`. A manual `workflow_dispatch` may
  pass `repository-budget` to try a value without changing the secret; an empty
  input falls back to the secret, then to 90.
- Every loop pass reviews **all open PRs in the repository**, not only the
  current agent's. A PR is merged only when its implementation and tests are
  sound, required checks are green, and there are no conflicts or unresolved
  change requests. Required checks, approvals, and branch protection are never
  bypassed.
- A PR stays open for an explicit human blocker (`human-only`, `needs-human`,
  `do-not-merge`, a required human approval, or a product/security/business
  decision). Ordinary review requests are handled by the agent.

## Scheduling and safety

GitHub's own `schedule` is unreliable. The real cadence comes from an external
timer (for example cron-job.org) calling the `workflow_dispatch` API every 15
minutes. The dead-man switch is the backstop; configure the external timer to
alert as well, because a timer that stops sending dispatches produces no failed
run of its own.

This repository is public. Actions logs and step summaries are public, so the
script redacts repository names, conversation titles, full conversation ids,
API response bodies, and exception details by default. `OPENHANDS_VERBOSE=1` is
for local runs only and is forcibly ignored inside GitHub Actions.

Secrets belong in repository settings, never in this repository:

- `OPENHANDS_API_KEY` (required)
- `OPENHANDS_CONVERSATION_IDS`
- `OPENHANDS_SKIP_IDS`
- `OPENHANDS_SKIP_REPOSITORIES`
- `OPENHANDS_ONLY_REPOSITORIES`
- `OPENHANDS_REPOSITORY_BUDGET_SECONDS` (per-repository budget for `--once`;
  the workflow defaults to `90`, the script to `0`; `0` disables it)
- `OPENHANDS_SKIP_TITLE_PREFIXES` (optional; prefer a secret, a repository
  variable is a fallback)
- `OPENHANDS_NUDGE`

### Reading a run report

Download the `keepalive-report-<run_id>` artifact and summarize it locally:

```sh
python3 scripts/report_stats.py keepalive-report.json
python3 scripts/report_stats.py run-1.json run-2.json --json
python3 scripts/report_stats.py keepalive-report.json --top 10
python3 scripts/report_stats.py run-1.json run-2.json --compare
python3 scripts/report_stats.py keepalive-report.json --baseline previous.json
python3 scripts/report_stats.py run-1.json run-2.json --compare --fail-on-regression
```

The report has a machine-readable schema at
[`docs/keepalive-report.schema.json`](docs/keepalive-report.schema.json).
The output includes fleet p50/p95/max, API calls, unattributed API calls, the
outcome distribution, the five slowest rows (`--top N`), the five most
API-heavy rows (`--top-api N`), discovery and dry-run flags, budget exhaustion,
needs-human counts, and the configured budgets. `--rows` adds the full
repository list. Several report paths are pooled; status, flags, and budgets
become `mixed` when the inputs disagree. `--compare` adds first-to-last deltas
and pools the inputs; `--baseline PATH` adds the same deltas against a saved
baseline while keeping the current summary, including the baseline timestamp
and a note when the repository count changes. `--fail-on-regression` turns a rise
in at-risk, budget-exhausted, or needs-human counts into exit 1. The same summary is appended to the workflow step summary
after each real run; the step summary table also shows per-repository duration
and API calls, and compares the current report with the previous non-dry-run
report when the baseline cache restores.

## Operations

See [`docs/OPERATIONS.md`](docs/OPERATIONS.md) for dry runs, failure triage,
credential rotation, and the dead-man alert.

## Security

Report suspected vulnerabilities or leaked credentials privately; see
[`SECURITY.md`](SECURITY.md). Do not open a public issue with real IDs or keys.

## Contributing

- GitHub Actions are pinned to commit SHAs; Dependabot keeps them and the
  Python dependency current.
- Work on a branch and open a PR against `main`.
- Run the full suite before pushing:
  `python3 -m unittest discover -s tests -p 'test_*.py'`.
- Keep changes small and explain the failure mode they fix. Behaviour changes
  belong in `docs/BEHAVIOR.md` and need a test that fails without the fix.
