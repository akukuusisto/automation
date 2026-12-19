# Operations runbook

This runbook covers the keepalive automation in this repository. It does not
replace the design notes in [`BEHAVIOR.md`](BEHAVIOR.md) or the human review in
[`RELIABILITY-REVIEW.md`](RELIABILITY-REVIEW.md).

## Normal run

The workflow runs on a schedule, on `workflow_dispatch`, and on pushes to
`main`. Pull-request and push runs only execute validation and tests; they
never call the OpenHands API.

A manual dry run is the first check after any workflow or secret change. To
try a per-repository cap without changing the secret, dispatch with
`repository-budget: 90` (empty uses the secret, `0` disables it):


```bash
gh workflow run openhands-keepalive.yml -f dry-run=true -f discover=true
gh run watch
```

The run also appends `scripts/report_stats.py` output to the step summary:
timed rows, p50/p95/max, API calls and unattributed API calls, at-risk,
budget-exhausted, and needs-human counts, the outcome distribution, the
attention rows behind those counts, discovery and dry-run flags, the generated-at window, the five slowest
rows, the five most API-heavy rows, and the configured budgets. When the
baseline report cache restores, the summary also compares the current report
with the previous non-dry-run report; a missing, unreadable, or dry-run
baseline falls back to the current report alone. A dry-run report adds a
one-line note that the baseline comparison was skipped.

Download the `keepalive-report-<run_id>` artifact and read it locally:

```bash
python3 scripts/report_stats.py keepalive-report.json
python3 scripts/report_stats.py keepalive-report.json --top 10 --json
python3 scripts/report_stats.py keepalive-report.json --top-api 10
python3 scripts/report_stats.py keepalive-report.json --fail-on-attention
python3 scripts/report_stats.py keepalive-report.json --rows
python3 scripts/report_stats.py run-1.json run-2.json
python3 scripts/report_stats.py run-1.json run-2.json --compare
python3 scripts/report_stats.py keepalive-report.json --baseline previous.json
python3 scripts/report_stats.py run-1.json run-2.json --compare --fail-on-regression
python3 scripts/validate_report.py keepalive-report.json
```

`--top N` changes the slowest-row count. `--top-api N` changes the
API-heavy-row count; use it to find a repository whose resume polling dominates
a run. `--attention-limit N` changes the attention-row count, and
`--fail-on-attention` exits 1 when any attention row exists. `--rows` adds
every repository row, sorted by duration, to the text or JSON output; the
default keeps the summary compact. Set the repository variable
`OPENHANDS_REPORT_ROWS=true` to pass `--rows` to the step summary. `--compare`
compares the first and last report and adds status, discovery, dry-run, budget, count, unattributed-API,
percentile, and outcome deltas to the text and JSON output; it needs at least two reports and
pools them in the main summary. `--baseline PATH` compares the current
report(s) with a saved baseline while keeping the current summary unchanged,
which is what the workflow uses; the comparison also prints the baseline's
generated timestamp. The workflow only promotes a real report with schema 1,
a results list, and a valid generated timestamp to the next baseline; a dry
run or a malformed report leaves the previous baseline untouched.
`scripts/validate_report.py` makes that decision and prints the reason it
rejected a report; the step summary also says why the baseline was not
updated. Repository labels are
assigned in sorted order per run, so a change in the managed set can shift
them; the comparison prints a note when the repository count changes, and the
aggregate deltas remain the reliable cross-run signal. `--fail-on-regression` with either mode exits
1 when at-risk, budget-exhausted, or needs-human rises. The run total includes discovery and post-loop work, so per-repository
counts can sum to less than the total. A report whose explicit
`schema_version` is not 1 exits 2; a report that omits the field is still
accepted. Pool several artifacts to compare runs; status and flags become
`mixed` when the inputs disagree.

## Exit codes

| Code | Source | Meaning |
|---|---|---|
| 0 | keepalive, `report_stats` | Success. |
| 1 | `report_stats --fail-on-attention` | At least one attention row exists. |
| 1 | `report_stats --compare --fail-on-regression` | An attention count rose between the first and last report. |
| 1 | `report_stats --baseline PATH --fail-on-regression` | An attention count rose against the baseline. |
| 2 | keepalive, `report_stats` | Invalid configuration, argument, or malformed report. |
| 3 | keepalive `--fail-on-attention` | A conversation needs a human and the switch is on. |
| 4 | keepalive `--fail-on-risk` | At least one repository ended in an unresolved risk state. |

A run with both a needs-human row and an at-risk row exits 3 because the
attention check runs first. Fix the confirmation or turn the switch off before
using the risk code to classify the failure.

## Validation fails

Run the same commands locally:

```bash
python3 -m py_compile scripts/openhands-keepalive.py scripts/report_stats.py scripts/validate_report.py
bash -n scripts/check-deadman.sh
python3 -m unittest discover -s tests -p 'test_*.py'
```
`validate_report.py` exits 0 when the report can become the next baseline and
prints the rejection reason otherwise.

Fix the code or test first. Do not merge with a red `validate` job.

## Keepalive fails

1. Confirm `OPENHANDS_API_KEY` exists in repository secrets.
2. Confirm `OPENHANDS_BASE_URL` is `https://` unless it points at loopback.
3. Re-run with `dry-run=true` and read the redacted step summary.
4. Check whether the failure is `budget-exhausted`; if so, inspect how many
   repositories ran before the budget ended.
5. Only then consider a budget or schedule change.

Do not enable `OPENHANDS_VERBOSE` in GitHub Actions. It is ignored there on
purpose because the logs are public.

## A conversation needs confirmation

The report and step summary show `needs-human`. The job stays green unless the
repository variable `OPENHANDS_FAIL_ON_ATTENTION` is `true`; set it under
Settings -> Secrets and variables -> Actions -> Variables. Answer the
confirmation in the OpenHands UI; the next run resumes the same conversation.

## Retry state is lost

The workflow restores `keepalive-state-*` from `actions/cache`. A cache miss
resets retry counters and is safe: the next run starts a new streak. There is
no repository state to repair.

## Rotate the API key

1. Create the replacement key in OpenHands.
2. Update the repository secret:

   ```bash
   gh secret set OPENHANDS_API_KEY
   ```

3. Run the dry-run command above.
4. Revoke the old key after the dry run succeeds.

If a key may have leaked, rotate first; do not wait for a code fix. See
[`../SECURITY.md`](../SECURITY.md).

## Dead-man alert

`keepalive-deadman.yml` fails when the latest default-branch non-dry-run
dispatch is unsuccessful or older than about 45 minutes. If it fires, check the
external scheduler first, then the keepalive workflow's own runs. The dead-man
check cannot detect a scheduler that stopped sending events and never wrote a
failed run; that alert must live in the scheduler.

## Overlapping runs

The `keepalive` job uses the concurrency group `openhands-keepalive` with
`cancel-in-progress: false`. A scheduled, external, and manual run cannot
mutate the same conversations at once. At most one run waits; a newer pending
run replaces an older pending one, and a running run is never cancelled.

## Change rules

- Do not put secrets in repository variables; use secrets.
- Do not raise the run budget without checking the workflow timeout margin.
- Do not make the skip lists more permissive without a separate decision; the
  current validation prevents silent non-matches.
