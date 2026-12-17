#!/usr/bin/env python3
"""Summarize keepalive reports: p50/p95, flags, slowest rows, budgets."""

import argparse
import json
import math
import sys
from collections import Counter
from datetime import datetime

SCHEMA_VERSION = 1


def _check_non_negative(value, label):
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"invalid report {label}: {value!r}")
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"invalid report {label}: {value!r}")


def _check_count(value, label):
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"invalid report {label}: {value!r}")
    if value < 0:
        raise ValueError(f"invalid report {label}: {value!r}")


def _check_bool(value, label):
    if value is not None and not isinstance(value, bool):
        raise ValueError(f"invalid report {label}: {value!r}")


def _parse_timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.timestamp()


def _check_schema(payload):
    version = payload.get("schema_version")
    if version is not None:
        if isinstance(version, bool) or not isinstance(version, int):
            raise ValueError(f"invalid report schema version: {version!r}")
        if version != SCHEMA_VERSION:
            raise ValueError(f"unsupported report schema version: {version}")

    for field in ("api_calls", "api_calls_unattributed"):
        _check_count(payload.get(field), field)
    for field in ("dry_run", "discovery_complete"):
        _check_bool(payload.get(field), field)
    generated_at = payload.get("generated_at")
    if generated_at is not None and _parse_timestamp(generated_at) is None:
        raise ValueError(f"invalid report generated_at: {generated_at!r}")
    summary = payload.get("summary")
    if summary is not None:
        if not isinstance(summary, dict):
            raise ValueError("report summary must be an object")
        status = summary.get("status")
        if status is not None and not isinstance(status, str):
            raise ValueError(f"invalid report status: {status!r}")
    budget = payload.get("budget")
    if budget is not None and not isinstance(budget, dict):
        raise ValueError("report budget must be an object")
    if isinstance(budget, dict):
        for field in ("run_seconds", "repository_seconds"):
            _check_non_negative(budget.get(field), f"budget {field}")
    results = payload.get("results")
    if isinstance(results, list):
        for row in results:
            if isinstance(row, dict):
                _check_count(row.get("api_calls"), "row api_calls")
                _check_non_negative(
                    row.get("duration_seconds"), "row duration_seconds"
                )
                for field in ("at_risk", "needs_human"):
                    _check_bool(row.get(field), f"row {field}")


def percentile(values, percent):
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(percent / 100.0 * len(ordered)))
    return ordered[rank - 1]


def _final_outcome(row):
    final = row.get("final_outcome")
    if isinstance(final, str) and final:
        return final
    value = row.get("outcome", "")
    if value is None:
        return ""
    parts = [part for part in str(value).split("->") if part]
    return parts[-1] if parts else ""


def _attention_rank(item):
    if item["at_risk"]:
        return 0
    if item["needs_human"]:
        return 1
    return 2


def _summarize(
    results,
    status,
    budget,
    reports,
    discovery_complete,
    dry_run,
    generated_at,
    api_calls,
    api_calls_unattributed,
    slowest_limit,
    api_limit,
    attention_limit,
    include_rows=False,
):
    if not isinstance(results, list):
        raise ValueError("report has no results list")
    if not all(isinstance(row, dict) for row in results):
        raise ValueError("report results must be objects")
    rows = results
    timed = [
        (float(row["duration_seconds"]), row)
        for row in rows
        if isinstance(row.get("duration_seconds"), (int, float))
        and not isinstance(row.get("duration_seconds"), bool)
    ]
    durations = [duration for duration, _ in timed]
    slowest = [
        {
            "repository": row.get("repository", ""),
            "duration_seconds": duration,
            "outcome": row.get("outcome", ""),
        }
        for duration, row in sorted(timed, key=lambda item: item[0], reverse=True)[
            :slowest_limit
        ]
    ]
    api_rows = [
        {
            "repository": row.get("repository", ""),
            "api_calls": row["api_calls"],
            "outcome": row.get("outcome", ""),
        }
        for row in rows
        if isinstance(row.get("api_calls"), int)
        and not isinstance(row.get("api_calls"), bool)
    ]
    top_api_calls = sorted(
        api_rows, key=lambda item: item["api_calls"], reverse=True
    )[:api_limit]
    attention_rows = [
        {
            "repository": row.get("repository", ""),
            "outcome": _final_outcome(row),
            "at_risk": row.get("at_risk") is True,
            "needs_human": row.get("needs_human") is True,
            "budget_exhausted": _final_outcome(row) == "budget-exhausted",
        }
        for row in rows
        if row.get("at_risk") is True
        or row.get("needs_human") is True
        or _final_outcome(row) == "budget-exhausted"
    ]
    attention_rows.sort(
        key=lambda item: (_attention_rank(item), item["repository"])
    )
    attention = attention_rows[:attention_limit]
    all_rows = []
    if include_rows:
        all_rows = [
            {
                "repository": row.get("repository", ""),
                "outcome": row.get("outcome", ""),
                "final_outcome": _final_outcome(row),
                "duration_seconds": (
                    float(row["duration_seconds"])
                    if isinstance(row.get("duration_seconds"), (int, float))
                    and not isinstance(row.get("duration_seconds"), bool)
                    else None
                ),
                "api_calls": (
                    row["api_calls"]
                    if isinstance(row.get("api_calls"), int)
                    and not isinstance(row.get("api_calls"), bool)
                    else None
                ),
                "at_risk": row.get("at_risk") is True,
                "needs_human": row.get("needs_human") is True,
                "budget_exhausted": _final_outcome(row) == "budget-exhausted",
            }
            for row in rows
        ]
        all_rows.sort(
            key=lambda item: (
                item["duration_seconds"] is None,
                -(item["duration_seconds"] or 0),
                item["repository"],
            )
        )
    outcomes = Counter(_final_outcome(row) or "unknown" for row in rows)
    summary = {
        "reports": reports,
        "status": status,
        "discovery_complete": discovery_complete,
        "dry_run": dry_run,
        "generated_at": generated_at,
        "api_calls": api_calls,
        "api_calls_unattributed": api_calls_unattributed,
        "repositories": len(results),
        "timed": len(durations),
        "p50_seconds": percentile(durations, 50),
        "p95_seconds": percentile(durations, 95),
        "max_seconds": max(durations) if durations else None,
        "at_risk": sum(1 for row in rows if row.get("at_risk") is True),
        "budget_exhausted": sum(
            1 for row in rows if _final_outcome(row) == "budget-exhausted"
        ),
        "needs_human": sum(1 for row in rows if row.get("needs_human") is True),
        "outcomes": dict(sorted(outcomes.items(), key=lambda item: (-item[1], item[0]))),
        "slowest": slowest,
        "top_api_calls": top_api_calls,
        "attention": attention,
        "attention_total": len(attention_rows),
        "budget": budget if isinstance(budget, dict) else {},
    }
    if include_rows:
        summary["rows"] = all_rows
    return summary


def summarize(
    payload, slowest_limit=5, api_limit=5, attention_limit=20, include_rows=False
):
    if not isinstance(payload, dict):
        raise ValueError("report is not a JSON object")
    _check_schema(payload)
    return _summarize(
        payload.get("results"),
        (payload.get("summary") or {}).get("status"),
        payload.get("budget"),
        1,
        payload.get("discovery_complete"),
        payload.get("dry_run"),
        _generated_window([payload]),
        payload.get("api_calls"),
        payload.get("api_calls_unattributed"),
        slowest_limit,
        api_limit,
        attention_limit,
        include_rows,
    )


def compare_summaries(baseline, current):
    counts = {}
    for key in (
        "repositories",
        "timed",
        "api_calls",
        "api_calls_unattributed",
        "at_risk",
        "budget_exhausted",
        "needs_human",
    ):
        old = baseline.get(key)
        new = current.get(key)
        counts[key] = {
            "baseline": old,
            "current": new,
            "delta": None if old is None or new is None else new - old,
        }
    for key in ("p50_seconds", "p95_seconds", "max_seconds"):
        old = baseline.get(key)
        new = current.get(key)
        counts[key] = {
            "baseline": old,
            "current": new,
            "delta": None if old is None or new is None else new - old,
        }
    old_outcomes = baseline.get("outcomes") or {}
    new_outcomes = current.get("outcomes") or {}
    outcomes = {}
    for name in sorted(set(old_outcomes) | set(new_outcomes)):
        old = old_outcomes.get(name, 0)
        new = new_outcomes.get(name, 0)
        outcomes[name] = {
            "baseline": old,
            "current": new,
            "delta": new - old,
        }
    regressions = [
        key
        for key in ("at_risk", "budget_exhausted", "needs_human")
        if counts[key]["delta"] and counts[key]["delta"] > 0
    ]
    return {
        "status": {
            "baseline": baseline.get("status"),
            "current": current.get("status"),
        },
        "generated_at": {
            "baseline": baseline.get("generated_at"),
            "current": current.get("generated_at"),
        },
        "discovery_complete": {
            "baseline": baseline.get("discovery_complete"),
            "current": current.get("discovery_complete"),
        },
        "dry_run": {
            "baseline": baseline.get("dry_run"),
            "current": current.get("dry_run"),
        },
        "budget": {
            "baseline": baseline.get("budget"),
            "current": current.get("budget"),
            "changed": baseline.get("budget") != current.get("budget"),
        },
        "repository_count_changed": baseline.get("repositories")
        != current.get("repositories"),
        "counts": counts,
        "outcomes": outcomes,
        "regressions": regressions,
    }


def _format_count_delta(item):
    old = "-" if item["baseline"] is None else item["baseline"]
    new = "-" if item["current"] is None else item["current"]
    if item["delta"] is None:
        return f"{old} -> {new}"
    return f"{old} -> {new} ({item['delta']:+d})"


def _format_seconds_delta(item):
    old = "-" if item["baseline"] is None else f"{item['baseline']:.1f}s"
    new = "-" if item["current"] is None else f"{item['current']:.1f}s"
    if item["delta"] is None:
        return f"{old} -> {new}"
    return f"{old} -> {new} ({item['delta']:+.1f}s)"


def _print_comparison(comparison):
    print(f"comparison ({comparison.get('label', 'first -> last')}):")
    baseline_window = (comparison.get("generated_at") or {}).get("baseline") or {}
    if baseline_window.get("last"):
        print(f"  baseline generated: {baseline_window['last']}")
    discovery = comparison.get("discovery_complete") or {}
    if discovery.get("baseline") != discovery.get("current"):
        print(
            "  discovery-complete: "
            f"{_format_flag(discovery.get('baseline'))} -> "
            f"{_format_flag(discovery.get('current'))}"
        )
    dry_run = comparison.get("dry_run") or {}
    if dry_run.get("baseline") != dry_run.get("current"):
        print(
            "  dry-run: "
            f"{_format_flag(dry_run.get('baseline'))} -> "
            f"{_format_flag(dry_run.get('current'))}"
        )
    budget = comparison.get("budget") or {}
    if budget.get("changed"):
        old = budget.get("baseline") or {}
        new = budget.get("current") or {}
        print(
            "  budget: "
            f"run {old.get('run_seconds', '-')}s/repo "
            f"{old.get('repository_seconds', '-')}s -> run "
            f"{new.get('run_seconds', '-')}s/repo "
            f"{new.get('repository_seconds', '-')}s"
        )
        print("  note: budget changed; duration and count deltas may not be comparable")
    if comparison.get("repository_count_changed"):
        print("  note: repository count changed; labels may shift between reports")
    print(
        "  status: "
        f"{comparison['status']['baseline']} -> "
        f"{comparison['status']['current']}"
    )
    for key, label in (
        ("repositories", "repositories"),
        ("timed", "timed"),
        ("api_calls", "api-calls"),
        ("api_calls_unattributed", "api-calls-unattributed"),
        ("at_risk", "at-risk"),
        ("budget_exhausted", "budget-exhausted"),
        ("needs_human", "needs-human"),
    ):
        print(f"  {label}: {_format_count_delta(comparison['counts'][key])}")
    for key, label in (
        ("p50_seconds", "p50"),
        ("p95_seconds", "p95"),
        ("max_seconds", "max"),
    ):
        print(f"  {label}: {_format_seconds_delta(comparison['counts'][key])}")
    changes = [
        f"{name} {item['delta']:+d}"
        for name, item in comparison["outcomes"].items()
        if item["delta"]
    ]
    print(f"  outcomes: {', '.join(changes) if changes else 'no change'}")
    labels = {
        "at_risk": "at-risk",
        "budget_exhausted": "budget-exhausted",
        "needs_human": "needs-human",
    }
    print(
        "  regressions: "
        f"{', '.join(labels[name] for name in comparison['regressions']) if comparison['regressions'] else 'none'}"
    )


def summarize_many(
    payloads, slowest_limit=5, api_limit=5, attention_limit=20, include_rows=False
):
    results = []
    statuses = set()
    budgets = set()
    for payload in payloads:
        if not isinstance(payload, dict):
            raise ValueError("report is not a JSON object")
        _check_schema(payload)
        rows = payload.get("results")
        if not isinstance(rows, list):
            raise ValueError("report has no results list")
        results.extend(rows)
        statuses.add((payload.get("summary") or {}).get("status"))
        budget = payload.get("budget")
        if isinstance(budget, dict):
            budgets.add(json.dumps(budget, sort_keys=True))
    status = statuses.pop() if len(statuses) == 1 else "mixed"
    api_values = [payload.get("api_calls") for payload in payloads]
    if all(
        isinstance(value, int) and not isinstance(value, bool)
        for value in api_values
    ):
        api_calls = sum(api_values)
    else:
        api_calls = None
    unattributed_values = [
        payload.get("api_calls_unattributed") for payload in payloads
    ]
    if all(
        isinstance(value, int) and not isinstance(value, bool)
        for value in unattributed_values
    ):
        api_calls_unattributed = sum(unattributed_values)
    else:
        api_calls_unattributed = None
    if len(budgets) == 1:
        budget = json.loads(next(iter(budgets)))
    elif budgets:
        budget = {"run_seconds": "mixed", "repository_seconds": "mixed"}
    else:
        budget = {}

    def flag(key):
        values = {payload.get(key) for payload in payloads}
        return values.pop() if len(values) == 1 else "mixed"

    return _summarize(
        results,
        status,
        budget,
        len(payloads),
        flag("discovery_complete"),
        flag("dry_run"),
        _generated_window(payloads),
        api_calls,
        api_calls_unattributed,
        slowest_limit,
        api_limit,
        attention_limit,
        include_rows,
    )


def _generated_window(payloads):
    entries = []
    for payload in payloads:
        value = payload.get("generated_at")
        timestamp = _parse_timestamp(value)
        if timestamp is not None:
            entries.append((timestamp, str(value)))
    if not entries:
        return {}
    entries.sort(key=lambda item: item[0])
    return {"first": entries[0][1], "last": entries[-1][1]}


def _positive_int(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def _format_budget(value):
    if value == "mixed":
        return "mixed"
    if value is None:
        return "-"
    return f"{value}s"


def _format_flag(value):
    if value is None:
        return "unknown"
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Summarize keepalive JSON reports.",
    )
    parser.add_argument(
        "reports", nargs="+", help="keepalive-report.json paths to merge"
    )
    parser.add_argument("--json", action="store_true", help="print JSON")
    parser.add_argument(
        "--top",
        type=_positive_int,
        default=5,
        help="number of slowest rows to show (default: 5)",
    )
    parser.add_argument(
        "--top-api",
        type=_positive_int,
        default=5,
        help="number of API-heavy rows to show (default: 5)",
    )
    parser.add_argument(
        "--attention-limit",
        type=_positive_int,
        default=20,
        help="number of attention rows to show (default: 20)",
    )
    parser.add_argument(
        "--fail-on-attention",
        action="store_true",
        help="exit 1 when any row needs attention",
    )
    parser.add_argument(
        "--rows",
        action="store_true",
        help="include every repository row in the output",
    )
    parser.add_argument(
        "--compare",
        action="store_true",
        help="compare the first report with the last report",
    )
    parser.add_argument(
        "--baseline",
        metavar="PATH",
        help="compare the current report(s) with this baseline without pooling it",
    )
    parser.add_argument(
        "--fail-on-regression",
        action="store_true",
        help="exit 1 when attention counts rise (requires --compare or --baseline)",
    )
    args = parser.parse_args(argv)
    if args.fail_on_regression and not (args.compare or args.baseline):
        parser.error("--fail-on-regression requires --compare or --baseline")
    if args.compare and args.baseline:
        parser.error("--compare and --baseline are mutually exclusive")

    try:
        payloads = []
        for path in args.reports:
            with open(path, encoding="utf-8") as fh:
                payloads.append(json.load(fh))
        baseline_payload = None
        if args.baseline:
            with open(args.baseline, encoding="utf-8") as fh:
                baseline_payload = json.load(fh)
        if args.compare and len(payloads) < 2:
            parser.error("--compare requires at least two reports")
        summary = summarize_many(
            payloads,
            slowest_limit=args.top,
            api_limit=args.top_api,
            attention_limit=args.attention_limit,
            include_rows=args.rows,
        )
        if args.compare:
            summary["comparison"] = compare_summaries(
                summarize(payloads[0]), summarize(payloads[-1])
            )
        elif args.baseline:
            summary["comparison"] = compare_summaries(
                summarize(baseline_payload), summary
            )
        if "comparison" in summary:
            summary["comparison"]["label"] = (
                "first -> last" if args.compare else "baseline -> current"
            )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"report_stats: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    exit_code = 1 if args.fail_on_attention and summary["attention_total"] else 0
    if args.fail_on_regression and summary["comparison"]["regressions"]:
        exit_code = 1
    if args.json:
        print(json.dumps(summary, sort_keys=True))
        return exit_code

    print(f"reports: {summary['reports']}")
    print(f"status: {summary['status']}")
    print(f"discovery-complete: {_format_flag(summary['discovery_complete'])}")
    print(f"dry-run: {_format_flag(summary['dry_run'])}")
    window = summary["generated_at"]
    if window:
        if window["first"] == window["last"]:
            print(f"generated: {window['first']}")
        else:
            print(f"generated: {window['first']} .. {window['last']}")
    print(f"repositories: {summary['repositories']}")
    print(f"timed: {summary['timed']}")
    api_calls = summary["api_calls"]
    print(f"api-calls: {api_calls if api_calls is not None else 'unknown'}")
    unattributed = summary["api_calls_unattributed"]
    print(
        "api-calls-unattributed: "
        f"{unattributed if unattributed is not None else 'unknown'}"
    )
    for key in ("p50_seconds", "p95_seconds", "max_seconds"):
        value = summary[key]
        print(f"{key}: {'-' if value is None else f'{value:.1f}s'}")
    print(f"at-risk: {summary['at_risk']}")
    print(f"budget-exhausted: {summary['budget_exhausted']}")
    print(f"needs-human: {summary['needs_human']}")
    if summary["outcomes"]:
        print("outcomes:")
        for name, count in summary["outcomes"].items():
            print(f"  {name}: {count}")
    if summary["slowest"]:
        print("slowest:")
        for row in summary["slowest"]:
            print(
                f"  {row['repository'] or '-'} "
                f"{row['duration_seconds']:.1f}s {row['outcome']}"
            )
    if summary["attention"]:
        shown = len(summary["attention"])
        total = summary["attention_total"]
        print("attention:" if shown == total else f"attention ({shown} of {total}):")
        for row in summary["attention"]:
            flags = [
                name
                for name in ("at-risk", "needs-human", "budget-exhausted")
                if row[name.replace("-", "_")]
            ]
            print(
                f"  {row['repository'] or '-'} {row['outcome']} "
                f"({', '.join(flags)})"
            )
    if summary["top_api_calls"]:
        print("top API calls:")
        for row in summary["top_api_calls"]:
            print(
                f"  {row['repository'] or '-'} "
                f"{row['api_calls']} calls {row['outcome']}"
            )
    budget = summary["budget"]
    if budget:
        print(
            "budget: "
            f"run={_format_budget(budget.get('run_seconds', 0))} "
            f"repository={_format_budget(budget.get('repository_seconds', 0))}"
        )
    if "comparison" in summary:
        _print_comparison(summary["comparison"])
    if summary.get("rows"):
        print("rows:")
        for row in summary["rows"]:
            duration = (
                f"{row['duration_seconds']:.1f}s"
                if row["duration_seconds"] is not None
                else "-"
            )
            api = row["api_calls"] if row["api_calls"] is not None else "-"
            flags = [
                name
                for name, key in (
                    ("at-risk", "at_risk"),
                    ("needs-human", "needs_human"),
                    ("budget-exhausted", "budget_exhausted"),
                )
                if row[key]
            ]
            suffix = f" [{','.join(flags)}]" if flags else ""
            print(
                f"  {row['repository'] or '-'} {row['outcome']} "
                f"{duration} api={api}{suffix}"
            )
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
