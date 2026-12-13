#!/usr/bin/env bash
# Fail when the newest keepalive workflow_dispatch run is unsuccessful or stale.
set -euo pipefail

max_age="${MAX_AGE_MINUTES:-45}"
case "$max_age" in
  ''|0|*[!0-9]*)
    echo "::error::MAX_AGE_MINUTES must be a positive integer, got '${max_age}'."
    exit 1
    ;;
esac

# A fork can validate its own dispatch; the canonical repository is the default.
repo="${GITHUB_REPOSITORY:-akukuusisto/automation}"
latest="$(gh run list \
  --repo "$repo" \
  --workflow=openhands-keepalive.yml \
  --event workflow_dispatch \
  --branch main \
  --limit 1 \
  --json createdAt,startedAt,status,conclusion,url \
  --jq '.[0] | [(if (.startedAt // "") == "" then .createdAt else .startedAt end), .status, (.conclusion // ""), .url] | join("|")')"

if [ -z "$latest" ]; then
  echo "::error::Yhtään workflow_dispatch keepalive-ajoa ei löytynyt."
  exit 1
fi

IFS='|' read -r created_at status conclusion run_url <<< "$latest"
latest_epoch="$(date -u -d "$created_at" +%s)"
now_epoch="$(date -u +%s)"
age_minutes=$(( (now_epoch - latest_epoch) / 60 ))
echo "Viimeisimmän keepalive-ajon ikä: ${age_minutes} min; status=${status}; conclusion=${conclusion:-pending}."

if [ "$status" = "completed" ] && [ "$conclusion" != "success" ]; then
  echo "::error::Viimeisin keepalive-ajo epäonnistui. Tarkista Actions-yhteenveto: ${run_url}"
  exit 1
fi

if [ "$age_minutes" -gt "$max_age" ]; then
  echo "::error::Keepalive-dispatch ei ole tuottanut tuoretta ajoa ${max_age} minuuttiin. Tarkista ulkoinen ajastus ja Actions-ajot."
  exit 1
fi
