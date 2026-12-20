# Reliability and scaling review

Status: **human review only**. This document is a research and recommendation
report. It changes no runtime code and must not be merged automatically. A
short decision table now lives in `docs/ROADMAP.md`; this document keeps the
evidence and the detailed recommendations.

Snapshot: `main` at the time of writing has no open issues, 438 passing tests,
and a single keepalive script. Since the first snapshot, #168 added the
per-repository deadline, #159 added `discovery_complete`, #175 pinned verbose
suppression with a test, #176 pinned Python and installed the runtime
dependency in the keepalive job, and #179-#257 added report budgets,
per-repository durations, a pooled p50/p95 statistics tool with discovery,
dry-run, a configurable slowest-row count, generated-at output, strict schema
and row validation, mixed-budget reporting, run-level and per-repository
API-call counters, a top-API-calls report view, and unattributed-call
accounting, plus tests that pin the workflow contract, action SHAs, and the
report schema. #209 publishes `docs/keepalive-report.schema.json` and validates
the writer output against it, #210-#211 reject negative API-call counts, durations, and budgets in
`report_stats.py`, #212 adds an AST scan of every print path for raw
identifiers, #213 counts budget exhaustion from the final outcome, and #214
lists the rows that need attention in the text and JSON summary, including
at-risk rows, #216 rejects non-boolean report flags, and #217 bounds the
attention list, and #218 orders the generated-at window by instant instead of
text, and #219 keeps the most severe attention rows when the list is
truncated. #220 adds `--fail-on-attention` for callers that want to gate on
the attention list, and #221 reads `OPENHANDS_FAIL_ON_ATTENTION` from a
repository variable so the documented switch works. #222 covers the
confirmation path end to end and updates the runbook. #223 covers the
environment-variable and CLI parsing of the attention switch. #224 asserts the
exit code 3 that the switch produces. #225 rejects a non-object summary or
budget before it can raise an AttributeError. #226 adds a full-row audit view
to `report_stats`, #227 documents the exit codes, and #228 shows row flags and wires the
full-row view into the workflow. #229 fixes the step scope so the switch
actually applies. #230 requires finite numeric durations and budgets and integer
API counts. #231 keeps the attention section ahead of the full row appendix. #232 renders a null budget value as a dash. #233 adds an outcome distribution, #234 counts a missing outcome as unknown, and #235 adds first-to-last report comparison, and #236 gates on attention
regressions, and #237 refreshes the README and pins the two-report requirement, and #238
caches the last non-dry-run report and compares each run against it, and #239
keeps the step summary on the current report with `--baseline`, and #240
clarifies the help and surfaces baseline cache restore failures, and #241
shows the baseline timestamp in the comparison, and #242 validates the report
before promoting it to the next baseline, and #243 warns when the repository
count changes because labels can shift, and #244 moves baseline promotion
validation into a tested script. #245 shows discovery-completeness changes, #246
shows dry-run changes, #248 compares unattributed API calls, #250 explains
a skipped baseline in the step summary, #251 warns when budgets change
between reports, and #253 notes a skipped dry-run comparison. Finding 10 covers
the remaining limits of the cross-run comparison; finding 11 covers schema
evolution; finding 12 covers external failure notification.

## Findings

| # | Finding | Evidence | Recommendation | Decision needed |
|---|---|---|---|---|
| 1 | The run budget can starve the tail of a large fleet. | `OPENHANDS_RUN_BUDGET_SECONDS=780`; a fallback resume can wait up to 90 s per repository. Eight slow repositories can consume the whole budget. `fair_repository_order()` rotates the first repository, which prevents a permanently fixed tail but does not guarantee every repository is checked each run. | **Addressed in #168**: `OPENHANDS_REPOSITORY_BUDGET_SECONDS` caps one repository and lets the run continue. #180 records `duration_seconds` per repository, and `scripts/report_stats.py` now prints p50/p95/max, discovery and dry-run flags, the five slowest rows (`--top N`), and the generated-at window from one or more reports; the workflow appends that output to the step summary. Collect a few runs before choosing the default. #208 rejects a per-repository cap larger than the run budget, so the configured cap cannot silently fail to bind. | Adopted 90 s in #257; revisit if budget-exhausted rows rise. Concurrency remains a separate API-load decision. |
| 2 | A `needs-human` state is visible but does not alert. | `OPENHANDS_FAIL_ON_ATTENTION` now reads a repository variable and defaults to `false`; `run_status()` reports `needs-human`, but the job stays green. | Decide whether a confirmation request should fail the run, open an issue, or notify an external channel. | Product/ops decision: a red run is noisy but actionable; a green run hides a blocked agent. |
| 3 | Retry state depends on `actions/cache`. | The workflow restores `keepalive-state-` with `restore-keys` and saves with a run-specific key. Cache eviction or a failed restore resets retry streaks; the workflow warns but continues. | Keep the warning, or persist state in a dedicated branch/artifact if retry escalation must be exact across evictions. | Decide how much state durability is worth the extra moving part. |
| 4 | Discovery completeness is reported, but the fleet report has no explicit `discovery_complete` field. | **Addressed in #159**: the report now carries `discovery_complete` alongside the `discovery-incomplete` row. | Keep the field and document it as part of the report contract. | No further decision needed unless a dashboard consumer requires a different shape. |
| 5 | The public-log redaction contract is strong but depends on every new print staying inside the helpers. | `label_repository`, `label_conversation`, `label_title`, and `safe_error_label` are used consistently today. #175 pins the `GITHUB_ACTIONS` verbose suppression. | **Addressed in #212**: `tests/test_redaction_contract.py` scans every `print` call for an unwrapped sensitive name and found one raw resume-wait slice, now fixed. | No further decision; keep the scan as the guard. |
| 6 | The external timer is a single point of failure by design. | The dead-man workflow fails when the latest dispatch is stale or unsuccessful; it cannot alert when the timer itself stops sending. | Configure the external timer to alert on its own failures, or add a second independent trigger. | Ops decision; no code change required. |
| 7 | The `Retry-After` ceiling is 30 s, so a longer rate-limit window can exhaust the retry attempts. | `parse_retry_after()` and `_get_retry_delay()` both cap at 30 s; `get_conversation()` tries three times. A `Retry-After: 120` response is retried at 30 s and 60 s, then fails. | Decide whether to honor up to 60-120 s, bounded by the remaining run budget, or keep the short cap and accept a failed pass. | Ops decision: a longer wait can recover a rate-limited pass but holds the job slot; a short wait fails fast. |
| 8 | The 15-minute `schedule` and the external timer can both start a keepalive run. | The workflow has a 15-minute `schedule` and an external `workflow_dispatch`; concurrency queues rather than cancels. The run history contains a schedule run at 11:22 between dispatches at 11:15 and 11:30. | Decide whether the schedule is a fallback or a primary trigger. Keep it as a low-frequency fallback (for example every 6 hours) or disable it and let the external timer own the cadence. | Ops decision: duplicates add API load and queue latency; removing the fallback leaves a single trigger. |
| 9 | The dead-man switch measures dispatch freshness, not keepalive freshness. | `scripts/check-deadman.sh` filters `--event workflow_dispatch`; a `schedule` run does not satisfy it. If the external timer stops while the schedule still runs, the dead-man fails even though agents are alive; if the schedule stops while dispatch runs, it stays green. | Decide whether the dead-man means "external timer alive" (current) or "keepalive alive" (any event). Document the chosen semantics. | Ops decision: current semantics catches timer failure but can false-alarm; any-event semantics hides timer failure. |
| 10 | Cross-run report identity and the baseline window are single-run. | `label_repository()` assigns `repo#N` in sorted order, so labels are stable only while the managed set is unchanged; #243 warns when the count changes, but a same-count replacement is invisible. The workflow compares against the single last non-dry-run report; `--fail-on-regression` is not wired to the job. | Keep the delta informational. If it becomes a gate, use a rolling baseline (median of 3-5 runs) and compare aggregates, not labels. Add a stable pseudonym only with a privacy review. | Product/ops decision: is per-repository trend analysis worth a stable identifier, and is a single-run baseline enough before gating? |
| 11 | The report schema is pinned at 1 in the writer, both readers, and the workflow validator. | A breaking schema change stops baseline promotion and comparison until all four are updated; the old baseline remains and every later run logs the rejection. Additive fields are safe. | Keep schema 1 additive. For a breaking change, bump the writer, schema, `report_stats.py`, and `validate_report.py` in one PR, then decide whether to migrate or reset the baseline. | Product/ops decision: is a schema bump planned, and should the baseline be migrated or reset? |
| 12 | A red keepalive or dead-man run has no external alert delivery. | Both workflows only fail in GitHub Actions. The dead-man comment tells the operator to configure cron-job.org alerts, but the repository has no notification step. | Add one webhook or chat alert on dead-man failure, or rely on GitHub notifications and name the owner. | Ops decision: which channel and secret, and who owns the alert? |

## Measured budget sample

Ten recent report artifacts (80 repository rows from one two-hour window)
summarized with `scripts/report_stats.py`:

- p50 2.6 s, p95 71.1 s, max 118.4 s
- 0 budget-exhausted rows, 0 needs-human rows
- all 80 rows had a duration

A 90 s per-repository cap would have covered 95% of the older observed rows and
bounds eight repositories at 720 s, below the 780 s run budget. A later run
reached 93.5 s, so 90 s would have clipped one row; 90-100 s is the practical
range. Recommendation: choose a value in that range, then revisit if
budget-exhausted rows rise. The workflow now defaults to 90 s; `0` remains
available as an override, but the samples show the tail is long enough to matter.

## API load profile

The script has per-request retries but no global rate limiter, and it runs
repositories sequentially. The worst case for one managed repository is:

- 1 status `GET` before the decision;
- 1 event-search `GET` while waiting;
- 1 resume `POST`;
- up to 18 status `GET`s while polling a resumed sandbox (90 s at 5 s);
- 1 send-message `POST`;
- 1 start `POST` plus up to 12 status polls for a replacement conversation.

Discovery adds one `search` `GET` per page. Eight repositories can therefore
issue well over 150 sequential requests in a run. The workflow runs once, so
the risk is a burst and tail latency rather than sustained QPS.

The report now counts every HTTP request, including retries, attributes
per-repository deltas, and lists the most API-heavy repositories. Use that
view to find polling-heavy repositories before changing concurrency; keep one
worker for now. A 10 s resume poll is a
safe latency trade-off if polling dominates a repository's calls.

First measured run after #199/#200 (8 repositories, run `49724893157`):
30 requests total. The one resumed repository used 12 requests; the nudged
repository used 4; the six running repositories used 1 each. Resume polling
was 40% of the run's requests, so a 10 s poll would roughly halve the slow
repository's calls without changing the decision for the other seven. The
remaining 8 requests were discovery or post-loop work; the report now records
that gap as `api_calls_unattributed`.

A second measured run (run `49731095396`) used 66 requests. Three resumed
repositories used 23, 16, and 12 requests; together they were 77% of the run.
Its p95 and max were 112.3 s. With several resumes in one run, polling dominates
even more clearly; a 10 s poll would cut those three repositories from 51
requests to roughly 27.

A third measured run used 45 requests, 7 of them unattributed. Two resumed
repositories used 31 requests (69%). A fourth run used 48 requests, again 7
unattributed; two resumed repositories used 32 requests (67%) and the run's
p95/max was 93.5 s. The pattern holds across the samples: resume polling is the
dominant controllable load, and discovery is a stable single-digit remainder.

## Recommended order

1. Decide the `needs-human` policy (finding 2). It is cheap to implement once
   the desired operational behavior is known.
2. Decide how durable the retry state must be (finding 3). The current cache is
   best-effort by design and resets safely.
3. Choose a default per-repository cap for finding 1. The mechanism exists and
   the measured sample points to 90 s; the remaining question is the value, not
   the code.
4. Treat findings 6-9 as documentation or follow-up work unless a concrete
   incident makes them urgent.
5. Watch the new API-call counter and decide whether a longer resume poll is
   worth the extra latency. Do not raise concurrency without that data.
6. Keep the baseline delta informational for now. If it becomes a gate, choose
   a rolling window and avoid label joins across a changing set (finding 10).
7. Decide the schema evolution policy before the first breaking change
   (finding 11); additive fields need no action.
8. Choose an external failure notification and its owner (finding 12). The
   workflows fail correctly, but a red run is easy to miss.
9. Enable Dependabot alerts. It is a repository setting, not a code change.

## Decision options

### Needs-human policy (finding 2)

| Option | Behavior | Cost | Recommendation |
|---|---|---|---|
| Keep `OPENHANDS_FAIL_ON_ATTENTION=false` | Run stays green; the report and summary still show `needs-human`. | A blocked agent can wait unnoticed. | Only if a human checks the report regularly. |
| Set `OPENHANDS_FAIL_ON_ATTENTION=true` | The job exits 3 when any conversation waits for confirmation. | Red runs are noisy, but actionable. | Recommended when a human is expected to answer confirmations. |
| Add an external notification | Post only `needs-human` rows to a chat or issue. | New secret and delivery code. | Best if the run must stay green for unrelated repositories. |

### Retry-state durability (finding 3)

| Option | Durability | Moving parts | Recommendation |
|---|---|---|---|
| `actions/cache` (current) | Best effort; eviction resets streaks. | None beyond the workflow. | Keep it. The state only controls retry escalation, not safety. |
| Artifact download | Limited by retention; not atomic across runs. | Extra upload/download steps. | Not recommended as primary state. |
| External KV or object store | Exact across runners and evictions. | New secret, network dependency, failure mode. | Only if retry escalation must be exact. |
| State branch in the repository | Exact and visible. | Write token, commit noise, public IDs. | Not recommended; public-log redaction is weaker there. |

Recommendation: keep the cache as best-effort state, document that a reset is
safe, and add a durable store only if an incident shows that a reset caused a
missed escalation.

### Retry-After ceiling (finding 7)

The API client caps every server-requested backoff at 30 s, even when the
server asks for longer. With three attempts, a 120 s window is tried at 30 s and
60 s and then fails. That is deliberate: a long sleep holds the job slot and can
push the rest of the fleet past the run budget.

| Option | Behavior | Cost | Recommendation |
|---|---|---|---|
| Keep the 30 s cap | Fails fast when the server asks for more than 30 s. | A recoverable rate-limit pass is reported as at risk. | Keep unless 429s appear in reports. |
| Raise the cap to 60 s | Covers common secondary-limit windows. | One slow row can consume 120 s of retry sleep. | Reasonable first step if 429s appear. |
| Honor `Retry-After` up to the remaining budget | Recovers the longest advertised window. | A single row can consume most of a run; needs a separate per-row guard. | Only with the per-repository cap enabled and measured. |

Recommendation: keep the short cap until a report shows a 429 that the current
retries did not clear. If that happens, raise the ceiling to 60 s first, add a
test with a 60 s header, and revisit only with measured data.

### Duplicate trigger risk (finding 8)

The workflow is scheduled every 15 minutes and is also dispatched by an
external timer. Both paths reach the same concurrency group, which queues
rather than cancels, so a schedule tick that lands between two dispatches adds a
full run. The history shows one such tick at 11:22 between dispatches at 11:15
and 11:30. One extra run is not an incident, but the two paths are independent
and can drift into a queue backlog.

| Option | Behavior | Cost | Recommendation |
|---|---|---|---|
| Keep the 15-minute schedule and the external timer | Maximum resilience; either path alone can keep the fleet moving. | Duplicate runs add API load and queue latency. | Only if the external timer is known to be unreliable. |
| Reduce the schedule to every 6 hours | Low duplicate load; the schedule remains a fallback. | If the external timer dies, agents can be stale for hours; the 45-minute dead-man still alerts. | Recommended. |
| Disable the schedule | One owner for the cadence. | The external timer becomes a single point of failure again. | Only with external timer alerting. |

Recommendation: make the external timer the primary cadence and reduce the
GitHub schedule to a low-frequency fallback. Keep the dead-man switch as the
detector, and do not add a second in-workflow freshness check.

### Dead-man semantics (finding 9)

The dead-man check is deliberately dispatch-specific. It answers "is the
external timer still producing runs?", not "is any keepalive run recent?". That
distinction matters because the workflow also has a 15-minute schedule: a
working schedule does not satisfy the check, and a failed dispatch can fail the
check while the schedule keeps the agents alive.

| Option | Meaning | Failure mode | Recommendation |
|---|---|---|---|
| Keep `--event workflow_dispatch` | External timer freshness. | False alarm when the schedule works but the timer stops. | Keep; it detects the failure the external timer cannot report itself. |
| Accept any event | Keepalive freshness. | A dead external timer is hidden by the schedule. | Only as a second, separate check. |
| Add both checks | Separate alerts for timer and keepalive. | More workflow code and more alerts. | Best if the timer is business-critical. |

Recommendation: keep the dispatch-specific check and state its meaning in the
workflow comment. If false alarms appear, add a second any-event check rather
than weakening this one.

### Cross-run identity and baseline window (finding 10)

The report is redacted, so a repository is `repo#1`, `repo#2`, and so on. The
labels are assigned in sorted order per run: stable while the managed set is
unchanged, but a new or removed repository can shift every later label. #243
prints a note when the repository count changes; a same-count replacement is
still invisible.

The workflow compares the current run with the single previous non-dry-run
report. That is enough for an informational delta, but one unusual run moves
every number in the next comparison. `--fail-on-regression` exists, but the
workflow does not use it.

| Option | Behavior | Cost | Recommendation |
|---|---|---|---|
| Keep the single-run baseline and aggregate deltas | Simple; no new state. | A noisy run shifts the next delta; labels cannot be joined across a changing set. | Keep while the delta is informational. |
| Rolling baseline (median of 3-5 runs) | Smooths noise; needs a small report history. | More cache or artifact state; median logic and tests. | Use before wiring a regression gate. |
| Stable repository pseudonym | Enables per-repository trends. | Needs a persistent salt or mapping and a privacy review; a fixed hash is guessable. | Only if per-repository trends are a real requirement. |

Recommendation: keep the current single-run comparison and do not gate on it.
If a gate is needed, implement a rolling baseline first and compare aggregate
counts; add a stable pseudonym only after a privacy review.

### Report schema evolution (finding 11)

The writer, `report_stats.py`, `validate_report.py`, and
`docs/keepalive-report.schema.json` all pin schema 1. The validator refuses
anything else, so a breaking change cannot silently replace the baseline. The
cost is that promotion stops: the old baseline remains, the summary falls back
to the current report, and every later run logs the rejection until all four
parts are updated.

| Option | Behavior | Cost | Recommendation |
|---|---|---|---|
| Keep schema 1 additive | New optional fields and report keys work without a bump. | Readers must tolerate missing fields. | Keep for now. |
| Bump to schema 2 | Clearly separates incompatible reports. | Writer, schema, both readers, and tests change together; comparisons pause until deployed. | Use only for a breaking change. |
| Migrate the baseline | Converts the old baseline to the new schema. | Migration code and tests. | Only if a break is unavoidable and history matters. |

Recommendation: treat schema 1 as stable and additive. If a break is needed,
ship the writer, schema, both readers, and tests in one PR; accept one
comparison gap or add a migration, and state which in the PR.

### Failure notification (finding 12)

The keepalive job fails on an unresolved risk or an attention switch, and the
dead-man job fails when the latest dispatch is stale or unsuccessful. Neither
workflow sends a message outside GitHub. A red run is visible in the Actions
tab and through GitHub notifications, but it has no owner and no delivery
guarantee. The dead-man comment already asks the operator to configure
cron-job.org alerts; that covers the timer, not the repository workflows.

| Option | Behavior | Cost | Recommendation |
|---|---|---|---|
| Rely on GitHub notifications | No new secret or code. | Depends on watchers and notification settings; easy to miss. | Only with a named owner who checks the Actions tab. |
| Chat webhook on dead-man failure | One message when the safety net fires. | New secret and a small workflow step; delivery failures need a fallback. | Recommended first step. |
| Alert on every red keepalive | Immediate signal for any failed run. | Noisier; needs deduplication and a channel. | Add after the dead-man alert works. |

Recommendation: add one chat webhook to the dead-man workflow first, because
it is the last line of defense. Name the owner and the fallback (GitHub
notifications) in the runbook.

## Security posture

Reviewed against the workflow and script on current `main`:

- The workflow declares `permissions: contents: read`, and the keepalive job
  runs only on `schedule` or `workflow_dispatch`; pull-request validation never
  receives the API key.
- Actions are pinned to commit SHAs. #176 pins Python 3.13 and installs the
  runtime dependency explicitly in the keepalive job.
- The API key travels in an `Authorization` header. #172 rejects plain HTTP for
  remote base URLs and keeps HTTP only for loopback.
- Repository names, titles, and full conversation UUIDs are redacted by
  default. #175 pins the rule that `OPENHANDS_VERBOSE` is ignored inside
  GitHub Actions.
- The retry-state cache contains conversation IDs, but it is repository-scoped
  and never written to logs or the report.
- Dependabot alerts are disabled for the repository. Enable them in Settings ->
  Code security so the single runtime dependency and the pinned actions get
  vulnerability notices. This is an owner setting; the code does not need to
  change.

Residual risks are supply chain and external trust, not the script's own
output: a dependency range rather than hashes, the external timer's dispatch
token, and any future workflow that grants write permissions to the cache or
repository. Recommendation: keep the current posture; add hash-pinned
dependencies only if the repository adopts a stricter supply-chain policy.

## What this report does not recommend

- Do not add retries around the whole run; the existing per-request retry and
  budget logic is deliberate.
- Do not increase the run budget without checking the workflow timeout margin.
- Do not make the skip list more permissive without a separate decision; the
  current validation prevents silent non-matches.

## Next step

A human should choose the `needs-human` policy (finding 2), whether the retry
state needs a durable store (finding 3), and whether to raise concurrency now
that API calls are counted. These are product and operations decisions, not
mechanical fixes. Finding 1 now needs only a default value; the
measured sample (p95 71.1 s, max 118.4 s, no exhausted rows) supports 90 s, and
`scripts/report_stats.py` keeps that evidence reproducible.
