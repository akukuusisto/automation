# OpenHands keepalive — expected behavior

This workflow keeps exactly **one canonical conversation per repository** alive.

Disposable environment-probe sessions (titles beginning with `zz env probe`,
`zz environment probe`, `zz env test`, or `zz probe`) are excluded from agent
selection. They are neither nudged nor stopped, so a probe cannot become a
managed agent or consume a repository's nudge budget. Add more prefixes with the
optional `OPENHANDS_SKIP_TITLE_PREFIXES` secret (comma-separated; a repository
variable is a fallback).

> Tämä repositorio on julkinen, joten Actions-logit ja step summaryt ovat julkisia.
> Tässä dokumentissa ei ole conversation-UUID:ita, salaisuuksia eikä yksityisten
> repositorioiden nimiä. Skripti peittää ne myös lokituksesta oletuksena.

## Selection rules

1. Discover available conversations (or use seed IDs from secrets).
2. Seed conversation lookups that fail are logged and skipped; they do not abort
   the run. Exclude disposable probe conversations by title prefix, and every repository
   listed in the optional `OPENHANDS_SKIP_REPOSITORIES` secret
   (case-insensitive, comma-separated; `owner/*` excludes every repository
   under that owner), including all its conversations. If
   `OPENHANDS_ONLY_REPOSITORIES` is set, only repositories matching it are
   managed; an empty allowlist means all repositories. If a repository matches
   both lists, the denylist wins.
   Excluded repositories are not nudged, recovered, or replaced.
3. Group by normalized, case-insensitive `selected_repository`. Casing variants
   are the same repository and must not produce two canonical conversations.
4. Prefer the newest conversation whose sandbox is usable (`RUNNING`, `PAUSED`,
   or `STARTING`).
5. A conversation with sandbox `ERROR` is not considered usable when another
   candidate has a non-error, non-missing sandbox. This keeps a broken newest
   conversation from masking an older working one.
6. If no usable candidate exists, try the newest non-missing conversation so the
   recovery path can attempt to repair it; only use a `MISSING` candidate when
   every candidate is missing.
7. Loss recovery runs when the selected conversation is missing, not found,
   stalled, starting-stuck, or not running. Reuse an older conversation where
   possible, or start a replacement when no reusable conversation exists and no
   recent start-task is active. A failed nudge is **not** loss: the sandbox may
   still be healthy. A transient nudge failure is reported as `nudge-retry` and
   retried on the next pass; a permanent failure is `nudge-failed` and remains
   at risk. Neither replaces a live conversation. If the run budget expires
   during recovery, recovery stops and reports `budget-exhausted` instead of
   creating a replacement it cannot track. Recovery re-checks the budget before
   each older candidate, so an exhausted run does not keep sending resumes. The
   same outcome is reported if the budget expires while waiting for a replacement
   start-task to become ready. A lookup that returns HTTP 404 or 410 is treated
   as gone too, so the same recovery path runs instead of reporting a transient
   HTTP error.
8. A conversation that is resumed or replaced automatically becomes canonical on
   the next run when its sandbox is usable.

## Nudge rules

| Sandbox | Execution | Action |
|---------|-----------|--------|
| `RUNNING` | `running` | Leave alone |
| `RUNNING` / `ERROR` | `paused` / `finished` / `idle` / `stuck` / `error` / unknown | Nudge once idle passes the threshold |
| `PAUSED` | any | Resume (cooldown); after it is confirmed `RUNNING`, nudge in the same pass if the conversation was already past the idle threshold |
| `MISSING` | any | Loss recovery (older conversation, or a new one) |
| any | agent stopped in `task` mode with exactly `DONE` | Stop managing that conversation |

A nudge that cannot be delivered is classified. A transient error (timeout,
`409`, `429`, or a retryable `5xx`) is reported as `nudge-retry` and retried on
the next pass. A permanent error (`400`, `401`, `403`) is reported as
`nudge-failed` and remains at risk. Neither triggers recovery or replaces the
conversation: the sandbox may still be healthy, and a transient API error must
not create a duplicate agent.

A resume request is classified the same way. A timeout, `409`, or retryable
`5xx` becomes `resume-retry` and is retried on the next pass after the resume
cooldown; a permanent error becomes `resume-failed` and remains at risk.

The retry count and the last resume timestamp are persisted in
`.keepalive-state.json` under hashed conversation keys and restored/saved with
the Actions cache, so a retry that never clears cannot stay green forever and a
second run inside the resume cooldown does not resume the same sandbox again.
After `OPENHANDS_RETRY_ALERT_AFTER` consecutive runs
(default 4) the outcome becomes `nudge-retry-stuck` or `resume-retry-stuck`,
which is at risk and fails the run when `OPENHANDS_FAIL_ON_RISK=true`. A healthy
outcome clears the counter, and a dry run never changes it. A run that exhausts
its budget keeps every counter: the skipped repositories were not checked, so
their escalation must not reset. A run that checks no conversations at all
(discovery failure or an empty fleet) also keeps every counter. A partial
discovery listing does the same: if a page still fails after transient retries,
pagination hits its page limit, or the run does not discover at all,
repositories missing from the listing were not checked and their streaks are
preserved. Transient discovery failures (408, 429, 5xx and network errors) are
retried up to three times, honouring `Retry-After`; a permanent error or an
exhausted run budget falls back to the partial listing immediately. An
incomplete discovery listing is recorded as `discovery-incomplete`, which is
at risk, so `OPENHANDS_FAIL_ON_RISK=true` cannot report a green run when some
repositories were never checked. Conversation lookups also retry transient
statuses and network errors up to three times before they become
`http-error` or `net-error`. Conversation lookup accepts a bare list, an
`items`/`results` wrapper, or a single object, so a response-shape change does
not turn a healthy conversation into `error`. Event-history lookups retry the
same transient statuses and network errors; if they still fail, idle time falls
back to `updated_at` and stop/stalled checks treat the history as unavailable.
A non-positive `OPENHANDS_DISCOVER_LIMIT` or
`OPENHANDS_DISCOVER_MAX_PAGES` is rejected with exit code 2 instead of
producing an empty listing that looks complete. An incomplete discovery that
leaves no managed conversation after exclusions is also marked
`discovery-incomplete`, so it cannot report a green run.

A corrupt or unknown-version state file is not ignored silently. The run
continues with empty state, adds `state-error` to the at-risk summary, and
rewrites a valid version 2 file so the next run can escalate again. A failed
state write also adds `state-error`, because losing retry streaks would hide
repeated failures. With `OPENHANDS_FAIL_ON_RISK=true` the run fails once,
making the reset visible.

### Run report

`--once` can write a redacted JSON report with `--report-json PATH` or
`OPENHANDS_REPORT_JSON`; using it without `--once` is rejected. The report is
written for every `--once` run, including an empty fleet. It has
`schema_version` 1, `generated_at`, `run_id`, `run_attempt`, `dry_run`,
`discovery_complete` (`true`, `false`, or `null` when discovery was not
attempted), `budget` (`run_seconds` and `repository_seconds`, with 0 meaning
unlimited), `api_calls` (HTTP requests attempted, including retries),
`api_calls_unattributed` (requests outside per-repository rows, such as
discovery; `null` when no per-row counts are available), and one entry per
repository. Each entry has the repository label,
the short conversation label, the raw outcome, the final outcome, the
`at_risk` and `needs_human` flags, `duration_seconds` (`null` when the row was
not timed, otherwise wall-clock seconds spent on that repository), and
`api_calls` (`null` when the row was not measured, otherwise requests made
while that repository was processed). The top-level `api_calls` covers the
whole run, including discovery and post-loop work, so the per-row counts can
sum to less than the total. The
summary contains a single `status` (`at-risk`, `needs-human`,
`in-progress`, `ok`, or `empty`), totals, recovered and in-progress counts,
outcome counts, and the number of repositories and probe conversations excluded
by the scope lists. The workflow
writes `keepalive-report.json` and uploads it as a
`keepalive-report-<run_id>` artifact with 14-day retention. The
machine-readable contract is
[`keepalive-report.schema.json`](keepalive-report.schema.json), and
`tests/test_report_schema.py` validates the writer output against it. A missing
report fails the upload step, so the contract is enforced. A failed report
write is `report-error`, which is at risk.

### Loop mode never stops

In `loop` mode there is **no stop token**. An agent cannot end the loop by
replying with a single word, so a conversation can no longer die silently.

When the agent runs out of ordinary work, the nudge gives it a ladder:

1. continue the work that is already in progress,
2. take the next item from the roadmap or the open issues,
3. otherwise start a **new feature or meaningful improvement** that moves the
   product forward, choosing the most valuable one and saying briefly why,
4. and only when the application is, in the agent's judgement, essentially
   complete: pick a topic **it considers genuinely important** and not yet
   covered, research it thoroughly, open a pull request with the findings and
   recommendations, and **not merge it** — the PR is left for a human to review.

`DONE` still stops a conversation in `task` mode, where a conversation represents
one bounded task.

A legacy stop token (`LOOP-STOP` or `DONE`) in the last agent message is logged as
`Viimeisin agentin viesti on lopetusmerkki -> ohjataan aloittamaan uusi feature`
and is otherwise ignored: it no longer retires the conversation, it just tells the
agent to move on to rung 3 of the ladder.

### Idle measurement and nudge rate

Idle time is calculated from the latest timestamped event returned by
conversation history. `updated_at` is used only if event history cannot be read
or contains no usable event timestamps. This prevents a sandbox resume or other
conversation metadata update from resetting the idle clock when event history
still records the last real activity.

A nudge is sent only when idle reaches **`max(idle-timeout, min-nudge-interval)`**.
In loop mode, after two unanswered nudges the next nudge uses a shorter, more
direct text (`OPENHANDS_STALLED_NUDGE`, or a built-in default) instead of
repeating the full ladder. Task mode keeps the normal task nudge.
The script default is 900s / 900s, and the workflow sets the same values so a
stopped conversation gets a new instruction by the next roughly 15-minute pass.
Raise `OPENHANDS_MIN_NUDGE_INTERVAL` to reduce nudge frequency without changing
the idle threshold. After a resume below the threshold, the next pass can still
measure idle time from the older event timestamp and nudge when the original
threshold is reached.

### Open pull request maintenance

Every loop pass reviews **all open PRs in the current repository**, not only PRs
created by the current agent. Review the diff, conversation/review feedback,
CI and required checks, merge conflicts, and the PR's stated intent. Fix
agent-resolvable issues in the PR's existing branch, reply to actionable
feedback, and push the fix to the same PR rather than opening a duplicate.

Merge when the implementation and tests are sound, all required checks pass,
there are no unresolved change requests or conflicts, and repository protection
rules permit the merge. Use the repository's normal merge strategy (prefer
squash when available). Never bypass required checks, approvals, or branch
protection. If checks are still pending, return to other work and re-check the
PR on a later pass. Delete the merged branch when safe.

Leave a PR open only for an explicit human blocker, such as a `human-only`,
`needs-human`, or `do-not-merge` label/instruction; a decision requiring
human product, security, or business judgement; a required human approval; or
an unresolved human change request. State the exact blocker. Do not treat an
ordinary review request as a human blocker when the agent can address it.
Research/recommendation PRs deliberately left for human review are an explicit
exception and must not be merged.

### Stalled escalation

Every nudge is a user message. If the agent never answers, unanswered user
messages accumulate at the end of the conversation. When that count reaches
`OPENHANDS_MAX_STALLED_NUDGES`, the conversation is reported as `stalled` and
treated as lost: recovery is triggered instead of nudging it forever.

### Idle that cannot be measured

If idle time cannot be measured (missing timestamps / event lookup failure) but
the agent is in a recoverable non-running state (`ERROR`, `PAUSED`, `finished`,
`idle`, `stuck`, `error`), the conversation is treated as **past the threshold**
and still nudged. This prevents agents from getting stuck as `idle-unknown`.
The check is applied to every recoverable sandbox state, including `PAUSED`.

## Conversation titles

Every managed conversation is titled so that it **starts with the repository name**
(`repo: ...`). The OpenHands UI lists titles, and conversations created through the
API otherwise get poor automatic titles (OpenHands issue #13125), which made it
hard to see at a glance which repository a conversation is working on.

The owner is dropped, because it is the same for every repository and only adds
noise: `akukuusisto/toolbox` becomes `toolbox: ...`. If two owners ever contained a
repository with the same name, their titles would collide — the log line for each
conversation still prints the short conversation id, so they stay distinguishable.

- New conversations are created with that title directly.
- Existing conversations are renamed with `PATCH /api/v1/app-conversations/{id}`
  sending **only** the `title` field — never `public`, `selected_repository` or
  `selected_branch`, so nothing else is touched.
- A rename happens only when the title does not already start with the repository
  name, so a run does not keep rewriting titles. Titles written by an older version
  as `owner/repo: ...` are migrated once to `repo: ...`.
- A repeated repository name and leading emoji are stripped from the rest of the
  title: `🔧 Toolbox: Continue the loop` becomes `toolbox: Continue the loop`.
- The sync is skipped in `--dry-run` and can be disabled with
  `OPENHANDS_TITLE_SYNC=false`.
- Because a title contains the repository name, titles are redacted in logs and in
  the step summary unless `OPENHANDS_VERBOSE=1` is set.

## Resume handling

`PAUSED -> resume` is asynchronous: the sandbox reports `STARTING` before it is
`RUNNING`, and OpenHands rejects `send-message` with HTTP 409 while it is not
ready. Therefore:

- a resume waits for `RUNNING` before the conversation is used again (see
  `wait_for_resumed_sandbox`), otherwise `send-message` would answer 409. This
  applies both to the canonical conversation and to a recovery path that resumes
  an older one;
- a fallback resume uses the same cooldown. Its timestamp is kept in state even
  when the fallback conversation does not become the canonical result, so a
  failed fallback resume is not retried on every run. A candidate skipped by an
  active cooldown is reported as `paused` and is not replaced; the next run
  retries the resume after the cooldown. A sandbox reported gone is skipped
  without recording a cooldown, so the replacement path can run in the same
  pass;
- a transient fallback resume is reported as `resume-retry`, not as a
  replacement problem, so it is retried after the cooldown and escalates after
  repeated failures instead of looking like a new-start issue;
- a fallback resume that times out while the sandbox is still starting is
  reported as `resuming`, and a wait error is `resume-failed`; neither starts a
  replacement while the fallback sandbox may still be coming up or broken. A
  fallback conversation that disappears during the wait is skipped, and the
  normal replacement path may run;
- a transient poll error (network, malformed response, `408`, `429`, or
  retryable `5xx`) is retried until the wait deadline; a permanent error (`401`,
  `403`, other `4xx`) ends the wait instead of consuming the whole timeout;
- once the sandbox is confirmed `RUNNING`, a conversation that was **already past
  the idle threshold** is nudged in the same pass, reported as
  `resumed->nudged`. This matters because resuming resets the activity timestamp:
  without the immediate nudge, a conversation woken after hours of `PAUSED` would
  look "just active" and then wait a whole nudge interval (30 min) before it was
  ever asked to work again;
- a conversation that was *not* past the threshold is only resumed, reported as
  `resumed`, and the next pass decides whether a nudge is due;
- a `paused` outcome caused by the resume cooldown does not reset an existing
  `resuming` or `resume-retry` streak. Otherwise a run interval shorter than
  the cooldown would reset the count on every other pass and a permanently
  stuck resume would never escalate to `resuming-stuck` or
  `resume-retry-stuck`;
- if the sandbox is still `STARTING` after the resume wait, the outcome is
  `resuming`: the resume request succeeded and the sandbox is still coming up.
  This is an expected in-progress state, not a failure, and the next pass
  continues from it. It is listed under **In progress** in the step summary and
  does not make `OPENHANDS_FAIL_ON_RISK` fail the run. A resume that the API
  refuses is `resume-failed`, which is a real risk; a 404/410 means the sandbox
  is gone, so the outcome is `sandbox-missing` and normal recovery runs. If the
  run budget expires
  while waiting, the outcome is `budget-exhausted`, not `resuming`, so a
  budget-skipped repository is not counted as still starting. If the wait ends
  because the sandbox reports `MISSING` or the conversation disappears, the
  outcome is `not-found` and normal loss recovery runs. If it reports `ERROR`
  or the poll fails permanently (`401`, `403`, other `4xx`), the outcome is
  `resume-failed` and remains at risk instead of looking like a slow start.
- a malformed JSON response from a replacement start request or its polling is
  reported as a failed replacement instead of crashing the run before the step
  summary is written.
- start-task polling matches the requested task ID. An unrelated task in the
  response cannot make the replacement look ready or failed.

## Message delivery

1. Prefer the app `send-message` endpoint.
2. Fall back to runtime `/events` + `/run` with the session key when the app
   endpoint does not succeed (notably HTTP 409: the sandbox is `STARTING`, so it
   is not ready yet). The runtime session key is an independent credential, so
   this can also deliver a nudge the app endpoint rejected.
3. A transient HTTP status (429/5xx) is retried once, respecting `Retry-After`.
4. HTTP 404/410 means the conversation is **gone** — archived or deleted, as in
   `{"detail": "Conversation is archived. The sandbox no longer exists."}`. No
   nudge can ever succeed, and retrying the runtime endpoint is pointless, so
   this is reported as `not-found`: a recovery outcome that replaces the
   conversation instead of leaving the repository dead. The status was
   observed in production: a conversation kept reporting `sandbox=ERROR` while
   `send-message` answered `410` on every run.
5. A 404/410 from runtime `/events` also means the conversation is gone and is
   reported as `not-found`, so recovery replaces it.
6. If the runtime `/events` call succeeds but `/run` fails, the nudge was stored
   but not started. A `409` means a run is already in progress, so it counts as
   sent; other `4xx` statuses are permanent, and `5xx` or network errors are
   transient and retried on the next pass.

## Scheduling and reliability

- GitHub's own `schedule` is unreliable in practice: in a sample of 100 runs only
  4 were schedule-triggered and 96 came from an external `workflow_dispatch`.
  The real cadence comes from an external timer (cron-job.org) hitting the
  dispatch API. That timer is **not** stored in this repository.
- `keepalive-deadman.yml` is the dead-man's switch: it checks the newest
  `workflow_dispatch` run on the default branch, fails if that completed run was
  unsuccessful, and fails if the dispatch is older than ~45 minutes. Age is
  measured from the run start time, falling back to its creation time when it
  has not started yet; a re-run is therefore not judged by the original
  creation time. A timestamp more than a minute in the future is rejected
  instead of producing a negative age that would look fresh. The parser accepts ISO-8601 timestamps with fractional
  seconds and does not depend on GNU `date`. It reads the repository from
  `GITHUB_REPOSITORY` and the branch from `DEADMAN_BRANCH` (the workflow sets
  that to the repository default branch; the script falls back to `main`). It
  falls back to `akukuusisto/automation` for the repository, so a fork can
  validate its own dispatch. A `dry-run=true` dispatch is not proof of life:
  the check skips it and evaluates the newest real dispatch among the latest
  1000 runs; `gh` paginates that lookback, so a burst of dry-run dispatches
  cannot hide the last real run. The log line and summary report how many
  dry-run dispatches were skipped. The check itself is
  `scripts/check-deadman.sh`, covered by
  `tests/test_deadman_check.py`. The log line names the run timestamp,
  repository, branch, and run URL, so an alert links to the run it describes.
  The same line and every failure, including configuration and `gh` query
  errors, are also written to the GitHub step summary. A failed `gh` query or
  a malformed run record produces an explicit `::error::` message instead of a
  bare shell error.
  Because the dead-man also relies on GitHub's schedule, cron-job.org should
  additionally alert when a dispatch fails.
- `OPENHANDS_RUN_BUDGET_SECONDS` bounds a `--once` run. Discovery pagination,
  start-task polling and the recovery waits all respect it, so the job still
  writes its summary instead of dying on `timeout-minutes`.
- `OPENHANDS_REPOSITORY_BUDGET_SECONDS` optionally bounds one repository inside
  that run. When it expires, the current repository stops and the next one gets
  its own deadline. Zero disables it; the run budget still applies. The workflow
  sets `90` by default; the script default is `0`.

## Observability

The step summary contains the per-repository outcome table (with a duration
column when the rows were timed), a single status line (`at-risk`,
`needs-human`, `in-progress`, `ok`, or `empty`), the number of repositories and
probe conversations excluded by the scope lists, and four explicit sections:

`scripts/report_stats.py keepalive-report.json` summarizes a downloaded report:
timed rows, p50, p95, max, at-risk, budget-exhausted, and needs-human counts,
the outcome distribution, the attention rows behind those counts (`--attention-limit N`, default 20,
most severe first), discovery completeness, dry-run state, the generated-at window, API calls, the
five slowest rows (`--top N`), the five most API-heavy rows (`--top-api N`),
and the configured budgets. The step
summary shows per-repository duration and API calls when available. When the
baseline report cache restores, it also compares the current report with the
previous non-dry-run report; a dry run or missing baseline omits the
comparison.
Pass several report paths to pool runs; status, flags, and budgets become
`mixed` when they differ. A report whose `schema_version` is not the integer 1, or whose `results`
contains a non-object row, is rejected with exit 2 instead of being misread. Add `--json` for machine output. Add `--fail-on-attention` to exit 1 when any attention row exists, so a caller can alert on at-risk, needs-human, or budget-exhausted rows without parsing the text. Add `--rows` to include every repository row, sorted by duration, in the text or JSON output; the text view also names each row's at-risk, needs-human, and budget flags. Add `--compare` with two or more reports to print first-to-last deltas for status, discovery completeness, dry-run state, budgets, counts (including unattributed API calls), percentiles, and outcomes. Add `--baseline PATH` to compare the current report with a saved baseline while keeping the current summary; the comparison includes the baseline's generated timestamp. The workflow only promotes a real report with schema 1, a results list, and a valid generated timestamp to the next baseline; `scripts/validate_report.py` makes that decision, a dry run or malformed report keeps the previous baseline, and the step summary names the reason; a dry-run summary says the comparison was skipped. Repository labels are assigned in sorted order per run, so a change in the managed set can shift them; the comparison notes a changed repository count, and the aggregate deltas remain the reliable cross-run signal. Add `--fail-on-regression` with either mode to exit 1 when at-risk, budget-exhausted, or needs-human rises. This is the measurement step the
reliability review asks for before choosing a per-repository default.

- **At risk** — `stalled`, `nudge-failed`, `replacement-failed`, `http-error`,
  `idle-unknown` (the API returned an execution status the script cannot
  classify, so it must not look healthy),
  `net-error`, `error`, `sandbox-missing`, `not-found`, `budget-exhausted`,
  `state-error`, `discovery-incomplete`, `starting-stuck`, `resuming-stuck`,
  `nudge-retry-stuck`, `resume-retry-stuck`, `not-running`, `resume-failed`,
  `replacement-start-skipped`.
- **Needs human** — `confirmation` (`waiting_for_confirmation`). This state was
  previously ignored silently, so a conversation blocked on a confirmation looked
  alive while nothing could progress.
- **In progress** — `starting`, `resuming`, `paused`, `resumed`, `idle-wait`,
  `nudge-retry`, `resume-retry`. These are expected transient states that the
  next pass resolves; they are visible in the summary but do not fail the run.
  Four consecutive `resuming` outcomes escalate to `resuming-stuck`, which is at
  risk and triggers recovery.

Set `OPENHANDS_FAIL_ON_ATTENTION=true` to make the run fail when something needs a
human. In GitHub Actions, set the repository variable of the same name; the
workflow defaults it to `false`. Set `OPENHANDS_FAIL_ON_RISK=true` to make the run fail when the final
repository outcome is unresolved. A successfully recovered outcome such as
`sandbox-missing->running` is shown under Recovered and does not fail the run.
Recovered lists only chains that end in a healthy outcome (`nudged`, `done`,
`running`, or `sandbox-replaced`); chains that end in progress or needing a
human stay in their own sections.

## Continuous mode

Without `--once`, the script keeps the selected conversations under watch and
checks them every `OPENHANDS_POLL_INTERVAL` seconds. A lost canonical
conversation now goes through the same fallback and replacement path as a
one-shot run. The replacement or fallback conversation is added to the watch
list, so the loop does not silently drop a repository after recovery. Each pass
prints the repository, conversation label, and outcome; recovered chains are
kept active unless they end in `done`, `stalled`, `budget-exhausted`,
`replacement-failed`, or `replacement-start-skipped`. Continuous mode does not
rediscover conversations during the same run.

## Public repository

Actions logs and step summaries of a public repository are public. The script
redacts repository names (`repo#1`, `repo#2`, ...), conversation titles
(`'<redacted>'`) and prints at most the first 8 characters of conversation/task
identifiers. API response bodies, exception messages, event payloads, and start-task
error details are never printed. `OPENHANDS_VERBOSE=1` may be used locally but is
forcibly ignored inside GitHub Actions.
`tests/test_redaction_contract.py` scans every `print` call for an unwrapped
sensitive name; a new raw print fails the suite.

## Configuration check

`--check-config` validates the settings without an API key or an API call. It
rejects a base URL that is not HTTP(S), uses plain HTTP outside loopback, has no
host, has an invalid port, embeds a username or password, or carries a query or
fragment. It also rejects malformed
`OPENHANDS_SKIP_REPOSITORIES` and `OPENHANDS_ONLY_REPOSITORIES` entries
before any run. The printed summary includes the number of seed IDs, skip IDs,
skip repositories, only-repositories, and skip title prefixes, so a missing
secret is visible without printing any name or ID.

## Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `OPENHANDS_API_KEY` | — | required |
| `OPENHANDS_BASE_URL` | `https://app.all-hands.dev` | API base URL; plain HTTP is accepted only for `localhost`, `127.0.0.1`, or `::1` |
| `OPENHANDS_CONVERSATION_IDS` | — | seed IDs / bootstrap scope; duplicates are removed case-insensitively |
| `OPENHANDS_SKIP_IDS` | — | conversations to ignore; matching is case-insensitive |
| `OPENHANDS_SKIP_REPOSITORIES` | — | optional comma-separated `owner/repo` denylist; `owner/*` excludes a whole owner; matching is case-insensitive and a malformed entry aborts the run |
| `OPENHANDS_ONLY_REPOSITORIES` | — | optional comma-separated `owner/repo` allowlist; `owner/*` allows a whole owner; empty means all repositories; a malformed entry aborts the run |
| `OPENHANDS_SKIP_TITLE_PREFIXES` | built-in probe prefixes | additional comma-separated conversation-title prefixes to ignore; prefer a secret, a repository variable is a fallback |
| `OPENHANDS_NUDGE` | built-in | override nudge text |
| `OPENHANDS_STALLED_NUDGE` | built-in | override the shorter nudge used after two unanswered nudges in loop mode |
| `OPENHANDS_NUDGE_MODE` | `loop` | `loop` (never stops) or `task` (`DONE` stops) |
| `OPENHANDS_IDLE_TIMEOUT` | `900` | idle seconds before a nudge is considered |
| `OPENHANDS_MIN_NUDGE_INTERVAL` | `900` | minimum seconds between nudges of the same conversation |
| `OPENHANDS_MAX_STALLED_NUDGES` | `4` | unanswered nudges before a conversation is treated as stalled |
| `OPENHANDS_RESUME_COOLDOWN` | `900` | how often a `PAUSED` resume may be retried; `0` disables the cooldown, negative is rejected |
| `OPENHANDS_RESUME_WAIT_SECONDS` | `90` | how long to wait for a resumed sandbox to reach `RUNNING`; must be greater than zero |
| `OPENHANDS_RESUME_POLL_INTERVAL` | `5` | poll interval while waiting for `RUNNING`; must be greater than zero |
| `OPENHANDS_RUN_BUDGET_SECONDS` | `780` | wall-clock budget for one `--once` run (`0` disables; negative is rejected) |
| `OPENHANDS_REPOSITORY_BUDGET_SECONDS` | `0` | optional per-repository budget for one `--once` run; the workflow sets `90` (`0` disables; negative is rejected; a non-zero value requires `--once` and cannot exceed the run budget) |
| `OPENHANDS_POLL_INTERVAL` | `120` | seconds between passes in continuous mode; must be greater than zero |
| `OPENHANDS_FAIL_ON_ATTENTION` | `false` | fail the run when a conversation needs a human |
| `OPENHANDS_FAIL_ON_RISK` | `false` | fail the run when the final repository outcome is unresolved |
| `OPENHANDS_RETRY_ALERT_AFTER` | `4` | consecutive transient retries before the outcome becomes at risk |
| `OPENHANDS_STATE_FILE` | — | path for retry and resume-cooldown state between runs; the workflow uses `.keepalive-state.json` |
| `OPENHANDS_REPORT_JSON` | — | write a redacted machine-readable report at the end of `--once`; the workflow uses `keepalive-report.json` and uploads it as an artifact |
| `OPENHANDS_TITLE_SYNC` | `true` | keep conversation titles starting with the repository name |
| `OPENHANDS_VERBOSE` | `false` | local only: disable redaction |
| `OPENHANDS_AUTO_DISCOVER` | `false` | discover conversations instead of using seeds |
| `OPENHANDS_DISCOVER_LIMIT` | `50` | conversations requested per discovery page; must be greater than zero |
| `OPENHANDS_DISCOVER_MAX_PAGES` | `100` | maximum discovery pages per run; must be greater than zero |

Secrets are configured in repository settings, never in this file.

## Incident log

### 2026-10-04 — transient sandbox loss during keepalive

- Keepalive saw a canonical conversation as `sandbox=MISSING`.
- Recovery selected an older same-repository conversation whose sandbox was `PAUSED`.
- `POST .../resume` returned HTTP 200, but the sandbox was still starting.
- The immediate `send-message` then failed with HTTP 409 (`Sandbox is STARTING`).
- The conversation recovered on its own; the next keepalive run reported every
  managed repository as `RUNNING` again.

Conclusion: `MISSING` / `PAUSED -> STARTING` can be a transient recovery state. A
resume that has not become ready yet must not be treated as permanent sandbox
loss, and a nudge must never be sent in the same pass as a resume.

Repository names and conversation identifiers are intentionally not recorded here:
this repository is public.
