#!/usr/bin/env bash
# extend-factory-sudoers.sh — re-apply just the /etc/sudoers.d/factory-systemctl
# block to a live substrate, without running a full bootstrap reprovision.
#
# Use case: operator has already run bootstrap-vps.sh on the substrate. A later
# delta to the NOPASSWD command list (e.g. adding timer enable/disable) needs
# to land on the host. This script applies ONLY that sudoers block, idempotently.
#
# Idempotency contract: same as bootstrap-vps.sh's step 5 sudoers block —
# only writes if the on-disk content differs from the desired content. Safe to
# re-run.
#
# CRITICAL: The `sudoers_content` heredoc below MUST stay byte-identical to the
# one in scripts/bootstrap-vps.sh. The drift-guard test
# tests/test_sudoers_drift_guard.py enforces this. If the two diverge, running
# the scripts alternately would thrash /etc/sudoers.d/factory-systemctl.
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
    echo "ERROR: extend-factory-sudoers.sh must run as root (use sudo)" >&2
    exit 1
fi

log() { echo "[extend-factory-sudoers] $*"; }

sudoers_file="/etc/sudoers.d/factory-systemctl"
# Canonical shape required by tests/test_sudoers_drift_guard.py — do not reformat (heredoc body must end with newline + closing quote on its own line).
sudoers_content='factory ALL=(root) NOPASSWD: /bin/systemctl restart void_furnace.service, /bin/systemctl status void_furnace.service, /bin/systemctl status void_furnace.timer, /bin/systemctl is-active void_furnace.timer, /bin/systemctl disable --now void_furnace.timer, /bin/systemctl enable --now void_furnace.timer
'
if [[ ! -f "${sudoers_file}" ]] || \
   ! diff -q <(printf '%s' "${sudoers_content}") "${sudoers_file}" >/dev/null 2>&1; then
    tmp_sudoers="$(mktemp)"
    printf '%s' "${sudoers_content}" > "${tmp_sudoers}"
    if ! visudo -cf "${tmp_sudoers}" >/dev/null; then
        rm -f "${tmp_sudoers}"
        log "ERROR: sudoers file failed visudo validation; aborting before write"
        exit 1
    fi
    install -m 0440 -o root -g root "${tmp_sudoers}" "${sudoers_file}"
    rm -f "${tmp_sudoers}"
    log "applied updated sudoers block to ${sudoers_file}"
else
    log "no change needed; ${sudoers_file} already matches desired content"
fi
