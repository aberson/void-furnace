#!/usr/bin/env bash
# rotate-logs.sh — daily log rotation for void_furnace.
# - gzip-archives runs/<id>/ older than 30 days into runs/_archive/<YYYY-MM>/<id>.tar.gz
# - prunes runs/_archive/ entries older than 180 days
# - truncates cost_ledger.jsonl, ticks.jsonl, and iterations.jsonl into
#   telemetry/_archive/<YYYY-MM-DD>.jsonl.gz if any exceeds 10 MB
# Idempotent. Cron-driven daily at 02:00 UTC.
# Run as factory user (no sudo needed — operates entirely under /var/lib/void_furnace).
set -euo pipefail

VF_ROOT="/var/lib/void_furnace"
RUNS_DIR="${VF_ROOT}/runs"
RUNS_ARCHIVE="${VF_ROOT}/runs/_archive"
TELEMETRY_DIR="${VF_ROOT}/telemetry"
TELEMETRY_ARCHIVE="${VF_ROOT}/telemetry/_archive"

THRESHOLD_BYTES=$((10 * 1024 * 1024))  # 10 MB
RUN_AGE_DAYS=30
ARCHIVE_AGE_DAYS=180

today_utc="$(date -u +%Y-%m-%d)"
month_utc="$(date -u +%Y-%m)"

log() { printf '[rotate-logs] %s\n' "$*"; }

mkdir -p "${RUNS_ARCHIVE}/${month_utc}" "${TELEMETRY_ARCHIVE}"

# 1. Archive runs older than 30 days into runs/_archive/<YYYY-MM>/<id>.tar.gz.
if [[ -d "${RUNS_DIR}" ]]; then
  while IFS= read -r -d '' run_dir; do
    run_id="$(basename "${run_dir}")"
    [[ "${run_id}" == "_archive" ]] && continue
    target="${RUNS_ARCHIVE}/${month_utc}/${run_id}.tar.gz"
    if [[ -f "${target}" ]]; then
      log "skip ${run_id} (already archived)"
      continue
    fi
    log "archive ${run_id} -> ${target}"
    tar -czf "${target}" -C "${RUNS_DIR}" "${run_id}" && rm -rf "${run_dir}"
  done < <(find "${RUNS_DIR}" -mindepth 1 -maxdepth 1 -type d -mtime +${RUN_AGE_DAYS} -print0)
fi

# 2. Prune runs archives older than 180 days.
if [[ -d "${RUNS_ARCHIVE}" ]]; then
  find "${RUNS_ARCHIVE}" -type f -name '*.tar.gz' -mtime +${ARCHIVE_AGE_DAYS} -print -delete
fi

# 3. Truncate JSONLs over 10 MB by archiving the full file then starting fresh.
for jsonl in "${TELEMETRY_DIR}/cost_ledger.jsonl" "${TELEMETRY_DIR}/ticks.jsonl" "${TELEMETRY_DIR}/iterations.jsonl"; do
  [[ -f "${jsonl}" ]] || continue
  size=$(stat -c '%s' "${jsonl}")
  if (( size > THRESHOLD_BYTES )); then
    base="$(basename "${jsonl}" .jsonl)"
    archive="${TELEMETRY_ARCHIVE}/${base}-${today_utc}.jsonl.gz"
    log "truncate ${jsonl} (size=${size}) -> ${archive}"
    gzip -c "${jsonl}" > "${archive}"
    : > "${jsonl}"  # truncate in place — preserves inode, no race with active writer
  fi
done

log "done"
