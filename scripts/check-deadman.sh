#!/usr/bin/env bash
# Fail when the newest keepalive workflow_dispatch run is unsuccessful or stale.
set -euo pipefail

summary_file="${GITHUB_STEP_SUMMARY:-}"
write_summary() {
  [ -n "$summary_file" ] || return 0
  printf '%s\n' "$@" >> "$summary_file"
}

parse_timestamp() {
  python3 - "$1" <<'PY'
import sys
from datetime import datetime

try:
    value = datetime.fromisoformat(sys.argv[1].replace("Z", "+00:00"))
except ValueError:
    raise SystemExit(1)
if value.tzinfo is None:
    raise SystemExit(1)
print(int(value.timestamp()))
PY
}

max_age="${MAX_AGE_MINUTES:-45}"
case "$max_age" in
  ''|*[!0-9]*)
    echo "::error::MAX_AGE_MINUTES must be a positive integer, got '${max_age}'."
    write_summary "### OpenHands keepalive dead-man" "" \
      "**At risk:** invalid MAX_AGE_MINUTES value '${max_age}'."
    exit 1
    ;;
esac
max_age=$((10#$max_age))
if [ "$max_age" -le 0 ]; then
  echo "::error::MAX_AGE_MINUTES must be a positive integer, got '${MAX_AGE_MINUTES}'."
  write_summary "### OpenHands keepalive dead-man" "" \
    "**At risk:** invalid MAX_AGE_MINUTES value '${MAX_AGE_MINUTES}'."
  exit 1
fi

# A fork can validate its own dispatch; the canonical repository is the default.
repo="${GITHUB_REPOSITORY:-akukuusisto/automation}"
branch="${DEADMAN_BRANCH:-main}"
if ! latest="$(gh run list \
  --repo "$repo" \
  --workflow=openhands-keepalive.yml \
  --event workflow_dispatch \
  --branch "$branch" \
  --limit 1000 \
  --json createdAt,startedAt,status,conclusion,url,displayTitle \
  --jq '. as $runs | if ($runs | length) == 0 then empty else ([$runs[] | select(((.displayTitle // "") | test("dry-run=true")) | not)] as $real | [(if $real[0] == null then "" else (if ($real[0].startedAt // "") == "" then $real[0].createdAt else $real[0].startedAt end) end), ($real[0].status // ""), ($real[0].conclusion // ""), ($real[0].url // ""), (($runs | length) - ($real | length))] | join("|")) end')"; then
  echo "::error::gh run list epäonnistui. Tarkista GitHub CLI -autentikointi ja Actions-oikeudet."
  write_summary "### OpenHands keepalive dead-man" "" \
    "**At risk:** gh run list failed." "- repo=${repo}; branch=${branch}"
  exit 1
fi

if [ -z "$latest" ]; then
  echo "::error::Yhtään ei-dry-run workflow_dispatch keepalive-ajoa ei löytynyt."
  write_summary "### OpenHands keepalive dead-man" "" \
    "**At risk:** no non-dry-run workflow_dispatch run found." "- repo=${repo}; branch=${branch}"
  exit 1
fi

IFS='|' read -r run_at status conclusion run_url dry_runs_skipped <<< "$latest"
case "${dry_runs_skipped:-0}" in
  ''|*[!0-9]*) dry_runs_skipped=0 ;;
esac
if [ -z "$run_at" ] || [ -z "$status" ] || [ -z "$run_url" ]; then
  if [ "$dry_runs_skipped" -gt 0 ]; then
    echo "::error::Yhtään ei-dry-run workflow_dispatch keepalive-ajoa ei löytynyt (${dry_runs_skipped} dry-run-dispatchia ohitettiin)."
    write_summary "### OpenHands keepalive dead-man" "" \
      "**At risk:** no non-dry-run workflow_dispatch run found (${dry_runs_skipped} dry-run skipped)." \
      "- repo=${repo}; branch=${branch}"
    exit 1
  fi
  echo "::error::gh run list palautti puutteellisen ajon tiedot."
  write_summary "### OpenHands keepalive dead-man" "" \
    "**At risk:** incomplete run record." "- repo=${repo}; branch=${branch}"
  exit 1
fi
if ! latest_epoch="$(parse_timestamp "$run_at")"; then
  echo "::error::gh run list palautti virheellisen aikaleiman: ${run_at}."
  write_summary "### OpenHands keepalive dead-man" "" \
    "**At risk:** invalid run timestamp '${run_at}'." \
    "- repo=${repo}; branch=${branch}"
  exit 1
fi
now_epoch="$(date -u +%s)"
age_minutes=$(( (now_epoch - latest_epoch) / 60 ))
info="Viimeisimmän keepalive-ajon ikä: ${age_minutes} min; run_at=${run_at}; status=${status}; conclusion=${conclusion:-pending}; dry_runs_skipped=${dry_runs_skipped}; repo=${repo}; branch=${branch}; run=${run_url}."
echo "$info"
write_summary "### OpenHands keepalive dead-man" "" "- ${info}"

if [ "$age_minutes" -lt 0 ]; then
  echo "::error::Viimeisimmän keepalive-ajon aikaleima on tulevaisuudessa (${age_minutes} min). Tarkista kello ja ajon tiedot: ${run_url}"
  write_summary "" "**At risk:** latest keepalive run timestamp is in the future." "- ${info}"
  exit 1
fi

if [ "$status" = "completed" ] && [ "$conclusion" != "success" ]; then
  echo "::error::Viimeisin keepalive-ajo epäonnistui. Tarkista Actions-yhteenveto: ${run_url}"
  write_summary "" "**At risk:** latest keepalive run failed." "- ${run_url}"
  exit 1
fi

if [ "$age_minutes" -gt "$max_age" ]; then
  echo "::error::Keepalive-dispatch ei ole tuottanut tuoretta ajoa ${max_age} minuuttiin. Tarkista ulkoinen ajastus ja Actions-ajot: ${run_url}"
  write_summary "" "**At risk:** keepalive dispatch is stale (max ${max_age} min)." "- ${info}"
  exit 1
fi
