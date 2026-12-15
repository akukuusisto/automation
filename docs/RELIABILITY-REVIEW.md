# Reliability and scaling review

Status: **human review only**. This document is a research and recommendation
report. It changes no runtime code and must not be merged automatically.

Snapshot: `main` at the time of writing has no open issues or PRs, 295 passing
tests, and a single keepalive script. The remaining risks are operational
rather than functional.

## Findings

| # | Finding | Evidence | Recommendation | Decision needed |
|---|---|---|---|---|
| 1 | The run budget can starve the tail of a large fleet. | `OPENHANDS_RUN_BUDGET_SECONDS=780`; a fallback resume can wait up to 90 s per repository. Eight slow repositories can consume the whole budget. `fair_repository_order()` rotates the first repository, which prevents a permanently fixed tail but does not guarantee every repository is checked each run. | Add a per-repository deadline, or process repositories concurrently with a bounded worker count. Measure the real p95 per-repository time before choosing. | Choose concurrency vs. strict per-repository time slicing; concurrency changes API load and recovery ordering. |
| 2 | A `needs-human` state is visible but does not alert. | `OPENHANDS_FAIL_ON_ATTENTION=false` in the workflow; `run_status()` reports `needs-human`, but the job stays green. | Decide whether a confirmation request should fail the run, open an issue, or notify an external channel. | Product/ops decision: a red run is noisy but actionable; a green run hides a blocked agent. |
| 3 | Retry state depends on `actions/cache`. | The workflow restores `keepalive-state-` with `restore-keys` and saves with a run-specific key. Cache eviction or a failed restore resets retry streaks; the workflow warns but continues. | Keep the warning, or persist state in a dedicated branch/artifact if retry escalation must be exact across evictions. | Decide how much state durability is worth the extra moving part. |
| 4 | Discovery completeness is reported, but the fleet report has no explicit `discovery_complete` field. | An incomplete listing adds a `discovery-incomplete` result row; consumers must infer the condition from the row or the status. | Add a boolean to the report schema, or document the row-based contract as final. | Schema compatibility decision for any dashboard consumer. |
| 5 | The public-log redaction contract is strong but depends on every new print staying inside the helpers. | `label_repository`, `label_conversation`, `label_title`, and `safe_error_label` are used consistently today. | Add a test that scans new output paths for raw IDs, or keep the current review discipline. | Whether to invest in an automated log-leak check. |
| 6 | The external timer is a single point of failure by design. | The dead-man workflow fails when the latest dispatch is stale or unsuccessful; it cannot alert when the timer itself stops sending. | Configure the external timer to alert on its own failures, or add a second independent trigger. | Ops decision; no code change required. |

## Recommended order

1. Measure per-repository run time from the existing report and logs before
   changing concurrency. Finding 1 is the only item that can silently leave a
   repository unmanaged.
2. Decide the `needs-human` policy (finding 2). It is cheap to implement once
   the desired operational behavior is known.
3. Treat findings 3-6 as documentation or follow-up work unless a concrete
   incident makes them urgent.

## What this report does not recommend

- Do not add retries around the whole run; the existing per-request retry and
  budget logic is deliberate.
- Do not increase the run budget without checking the workflow timeout margin.
- Do not make the skip list more permissive without a separate decision; the
  current validation prevents silent non-matches.

## Next step

A human should choose whether to fund the per-repository deadline work
(finding 1) or the `needs-human` alerting policy (finding 2). Both are product
and operations decisions, not mechanical fixes.
