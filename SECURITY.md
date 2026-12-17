# Security policy

This repository runs an automation that holds an OpenHands API key and reads
conversation metadata. Please do not open a public issue for a suspected
vulnerability, a leaked credential, or a log-redaction failure.

## Reporting

Use GitHub's private vulnerability reporting on the repository's **Security**
tab. If that is unavailable, contact the repository owner through their GitHub
profile and ask for a private channel. Do not include real API keys,
conversation IDs, or repository names in a public issue.

Include the affected file or workflow, the commit you tested, a minimal
reproduction, and the impact you observed.

## Scope

In scope:

- `scripts/openhands-keepalive.py`, `scripts/check-deadman.sh`,
  `scripts/report_stats.py`, and `scripts/validate_report.py`
- `.github/workflows/`
- credential handling, base-URL validation, report parsing, and log/report
  redaction

Out of scope:

- the OpenHands service itself; report those issues to the OpenHands project
- findings that require a leaked secret or write access to the repository

## Supported versions

Only the current `main` branch is supported. There are no maintained release
branches.

## Response

Reports are handled on a best-effort basis. There is no paid support or SLA.
If a credential may have leaked, rotate it first in the repository settings;
do not wait for the code fix.
