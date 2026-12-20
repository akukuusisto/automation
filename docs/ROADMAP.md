# Roadmap

## Current state

The keepalive workflow and its report tooling are implemented and covered by
the test suite. There are no open issues. The reliability and scaling review is
#156, kept for human review.

## Open decisions

These change production behavior and need an owner decision. The detailed
analysis is in PR #156; this table is the short version.

| Decision | Current default | Recommendation | Effect |
|---|---|---|---|
| `needs-human` policy | `OPENHANDS_FAIL_ON_ATTENTION=false` | Keep false until an external alert exists | A red run is only useful when someone sees it |
| Retry state durability | `actions/cache` | Keep the cache; accept rare streak resets | Moving state to a branch or artifact adds write access and cleanup |
| `Retry-After` ceiling | 30 s | Keep 30 s until a report shows an unclear 429 | A longer cap can exhaust the three GET attempts |
| Trigger cadence | 15 min schedule plus external timer | External timer primary; schedule as fallback | The schedule is a safety net, not the primary cadence |
| Dead-man semantics | Dispatch freshness | Keep and document the dispatch-specific meaning | A working schedule is not proof that the external timer dispatched |
| Baseline and schema policy | Single-run baseline, schema 1 | Keep deltas informational; use a rolling baseline before gating | Cross-run identity and schema migration need a deliberate choice |
| External failure notification | None | One chat webhook on dead-man failure, with an owner | A red run currently has no delivery path |
| Dependabot alerts | Disabled | Enable in repository settings | Owner-only setting; not changeable from this workflow |

## Decided

| Decision | Value | Evidence |
|---|---|---|
| Per-repository cap | `90` seconds in the workflow; `0` in the script | Eight repositories fit 780 s; the slowest observed row was 67.6 s. More repositories hit the run budget and report `budget-exhausted`. A manual dispatch can override the value; a secret can disable it with `0`. |

## After a decision

Implement the chosen value or switch, update `docs/BEHAVIOR.md` and
`docs/OPERATIONS.md`, and add a test that fails without the change. Do not add a
gate before its alert or owner exists.

## Not planned without a decision

- Changing the report schema or baseline identity.
- Adding write access to the workflow for state or reports.
- Raising concurrency or shortening the schedule.
