#!/usr/bin/env bash
# backup-state.sh — daily state.db snapshot via sqlite3 .backup.
# Keeps last 7 snapshots; older ones pruned.
# Idempotent. Cron-driven daily at 02:05 UTC.
# Run as factory user (state.db lives under /var/lib/void_furnace which is factory-owned).
set -euo pipefail

VF_ROOT="/var/lib/void_furnace"
STATE_DB="${VF_ROOT}/state/state.db"
BACKUP_DIR="${VF_ROOT}/state"

KEEP=7

today_utc="$(date -u +%Y%m%d)"
backup="${BACKUP_DIR}/state.db.bak.${today_utc}"

log() { printf '[backup-state] %s\n' "$*"; }

if [[ ! -f "${STATE_DB}" ]]; then
  log "skip: ${STATE_DB} does not exist (factory not yet initialized)"
  exit 0
fi

log "snapshot ${STATE_DB} -> ${backup}"
sqlite3 "${STATE_DB}" ".backup '${backup}'"

# Prune all but the last ${KEEP} backups (sorted by name; date-stamped names sort
# chronologically as long as YYYYMMDD format is preserved).
log "pruning old backups (keep last ${KEEP})"
ls -1 "${BACKUP_DIR}"/state.db.bak.* 2>/dev/null \
  | sort \
  | head -n -${KEEP} \
  | xargs -r rm -v

log "done"
