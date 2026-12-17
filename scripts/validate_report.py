#!/usr/bin/env python3
"""Exit 0 when a keepalive report can become the next comparison baseline."""
import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import report_stats  # noqa: E402


def _valid_timestamp(value):
    if not isinstance(value, str):
        return False
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return parsed.tzinfo is not None


def rejection_reason(payload):
    if not isinstance(payload, dict):
        return "report is not a JSON object"
    version = payload.get("schema_version")
    if isinstance(version, bool) or not isinstance(version, int) or version != 1:
        return f"unsupported schema_version: {version!r}"
    if not isinstance(payload.get("results"), list):
        return "missing results list"
    if not _valid_timestamp(payload.get("generated_at")):
        return f"invalid generated_at: {payload.get('generated_at')!r}"
    dry_run = payload.get("dry_run")
    if dry_run is not None and not isinstance(dry_run, bool):
        return f"invalid dry_run: {dry_run!r}"
    if dry_run is True:
        return "dry run"
    try:
        report_stats.summarize(payload)
    except (TypeError, ValueError) as exc:
        return f"unusable report: {exc}"
    return ""


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Check whether a keepalive report is usable as a baseline."
    )
    parser.add_argument("report", help="keepalive-report.json path")
    args = parser.parse_args(argv)
    try:
        with open(args.report, encoding="utf-8") as fh:
            payload = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"validate_report: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    reason = rejection_reason(payload)
    if reason:
        print(f"validate_report: {reason}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
