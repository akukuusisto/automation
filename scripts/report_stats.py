#!/usr/bin/env python3
"""Summarize a keepalive JSON report, including per-repository p50/p95."""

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


def summarize(payload):
    results = payload.get("results")
    if not isinstance(results, list):
        raise ValueError("report has no results list")
    durations = [
        float(row["duration_seconds"])
        for row in results
        if isinstance(row, dict)
        and isinstance(row.get("duration_seconds"), (int, float))
        and not isinstance(row.get("duration_seconds"), bool)
    ]
    rows = [row for row in results if isinstance(row, dict)]
    budget = payload.get("budget")
    return {
        "schema_version": payload.get("schema_version"),
        "status": (payload.get("summary") or {}).get("status"),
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


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Summarize a keepalive JSON report.",
    )
    parser.add_argument("report", help="path to keepalive-report.json")
    parser.add_argument("--json", action="store_true", help="print JSON")
    args = parser.parse_args(argv)

    try:
        with open(args.report, encoding="utf-8") as fh:
            payload = json.load(fh)
        summary = summarize(payload)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"report_stats: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(summary, sort_keys=True))
        return 0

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
