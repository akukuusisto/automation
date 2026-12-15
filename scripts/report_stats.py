#!/usr/bin/env python3
"""Summarize keepalive JSON reports, including per-repository p50/p95."""

import argparse
import json
import math
import sys


def percentile(values, percent):
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(percent / 100.0 * len(ordered)))
    return ordered[rank - 1]


def _summarize(results, status, budget, reports):
    if not isinstance(results, list):
        raise ValueError("report has no results list")
    rows = [row for row in results if isinstance(row, dict)]
    durations = [
        float(row["duration_seconds"])
        for row in rows
        if isinstance(row.get("duration_seconds"), (int, float))
        and not isinstance(row.get("duration_seconds"), bool)
    ]
    return {
        "reports": reports,
        "status": status,
        "repositories": len(results),
        "timed": len(durations),
        "p50_seconds": percentile(durations, 50),
        "p95_seconds": percentile(durations, 95),
        "max_seconds": max(durations) if durations else None,
        "budget_exhausted": sum(
            1 for row in rows if row.get("outcome") == "budget-exhausted"
        ),
        "needs_human": sum(1 for row in rows if row.get("needs_human") is True),
        "budget": budget if isinstance(budget, dict) else {},
    }


def summarize(payload):
    if not isinstance(payload, dict):
        raise ValueError("report is not a JSON object")
    return _summarize(
        payload.get("results"),
        (payload.get("summary") or {}).get("status"),
        payload.get("budget"),
        1,
    )


def summarize_many(payloads):
    results = []
    statuses = set()
    budgets = set()
    for payload in payloads:
        if not isinstance(payload, dict):
            raise ValueError("report is not a JSON object")
        rows = payload.get("results")
        if not isinstance(rows, list):
            raise ValueError("report has no results list")
        results.extend(rows)
        statuses.add((payload.get("summary") or {}).get("status"))
        budget = payload.get("budget")
        if isinstance(budget, dict):
            budgets.add(json.dumps(budget, sort_keys=True))
    status = statuses.pop() if len(statuses) == 1 else "mixed"
    budget = json.loads(next(iter(budgets))) if len(budgets) == 1 else {}
    return _summarize(results, status, budget, len(payloads))


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Summarize keepalive JSON reports.",
    )
    parser.add_argument(
        "reports", nargs="+", help="keepalive-report.json paths to merge"
    )
    parser.add_argument("--json", action="store_true", help="print JSON")
    args = parser.parse_args(argv)

    try:
        payloads = []
        for path in args.reports:
            with open(path, encoding="utf-8") as fh:
                payloads.append(json.load(fh))
        summary = summarize_many(payloads)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"report_stats: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(summary, sort_keys=True))
        return 0

    print(f"reports: {summary['reports']}")
    print(f"status: {summary['status']}")
    print(f"repositories: {summary['repositories']}")
    print(f"timed: {summary['timed']}")
    for key in ("p50_seconds", "p95_seconds", "max_seconds"):
        value = summary[key]
        print(f"{key}: {'-' if value is None else f'{value:.1f}s'}")
    print(f"budget-exhausted: {summary['budget_exhausted']}")
    print(f"needs-human: {summary['needs_human']}")
    if summary["budget"]:
        print(
            "budget: "
            f"run={summary['budget'].get('run_seconds', 0)}s "
            f"repository={summary['budget'].get('repository_seconds', 0)}s"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
