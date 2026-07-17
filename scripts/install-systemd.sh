#!/usr/bin/env bash
# install-systemd.sh — install void_furnace systemd units + enable the timer.
# Idempotent: re-running on an already-installed host is a no-op.
# Run as root: sudo bash scripts/install-systemd.sh
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "ERROR: install-systemd.sh must run as root (use sudo)" >&2
  exit 1
fi

log() { printf '[install-systemd] %s\n' "$*"; }

# Resolve repo root (script lives in $REPO/scripts/).
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "${SCRIPT_DIR}/.." && pwd)"
SYSTEMD_SRC="${REPO_ROOT}/systemd"

if [[ ! -f "${SYSTEMD_SRC}/void_furnace.service" ]] \
    || [[ ! -f "${SYSTEMD_SRC}/void_furnace.timer" ]] \
    || [[ ! -f "${SYSTEMD_SRC}/void_furnace_ui.service" ]]; then
  log "ERROR: expected systemd/void_furnace.{service,timer} and systemd/void_furnace_ui.service under ${REPO_ROOT}"
  exit 1
fi

# Compare-then-install: only restart daemon-reload if a unit changed.
# void_furnace_ui.service (Phase 1.7) is installed alongside the factory
# units but NOT auto-enabled — operator opts in via the runbook.
changed=0
for unit in void_furnace.service void_furnace.timer void_furnace_ui.service; do
  src="${SYSTEMD_SRC}/${unit}"
  dst="/etc/systemd/system/${unit}"
  if [[ -f "${dst}" ]] && diff -q "${src}" "${dst}" >/dev/null 2>&1; then
    log "${unit} already up-to-date; skipping"
  else
    log "installing ${unit}"
    install -m 0644 -o root -g root "${src}" "${dst}"
    changed=1
  fi
done

if (( changed == 1 )); then
  log "running systemctl daemon-reload"
  systemctl daemon-reload
fi

# Enable + start the timer (idempotent: --now starts if not already running).
log "enabling + starting void_furnace.timer"
systemctl enable --now void_furnace.timer

log "verifying timer state"
systemctl is-active --quiet void_furnace.timer && log "timer active" || {
  log "ERROR: void_furnace.timer failed to activate; check 'systemctl status void_furnace.timer'"
  exit 1
}

log "void_furnace_ui.service installed (not started). Start with: systemctl enable --now void_furnace_ui.service"

log "done. Inspect with:"
log "  systemctl status void_furnace.timer"
log "  systemctl list-timers void_furnace.timer"
log "  journalctl -u void_furnace.service -f"
