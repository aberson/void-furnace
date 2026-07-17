#!/usr/bin/env bash
# Session-end cleanup: stop+disable factory, clear state, verify shutdown.
set -uo pipefail
systemctl stop void_furnace.timer void_furnace.service
systemctl disable void_furnace.timer 2>&1 | sed 's/^/  /'
sqlite3 /var/lib/void_furnace/state/state.db "DELETE FROM fix_attempts; DELETE FROM per_target_lock;"
rm -f /var/lib/void_furnace/lock/tick.pid

echo
echo "=== final state ==="
echo "timer-active:    $(systemctl is-active void_furnace.timer)"
echo "timer-enabled:   $(systemctl is-enabled void_furnace.timer 2>&1)"
echo "service-active:  $(systemctl is-active void_furnace.service)"
echo "fix_attempts:    $(sqlite3 /var/lib/void_furnace/state/state.db 'SELECT count(*) FROM fix_attempts;')"
echo "per_target_lock: $(sqlite3 /var/lib/void_furnace/state/state.db 'SELECT count(*) FROM per_target_lock;')"
echo "lockfile-dir:"
ls -la /var/lib/void_furnace/lock/
