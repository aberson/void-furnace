#!/usr/bin/env bash
# install-llama-runtime.sh — install the llama-swap runtime systemd unit
# + (re)generate its llama-swap config from the topology TOML.
#
# Phase OMR Step 1. Mirrors scripts/install-systemd.sh: compare-then-install
# (only daemon-reload on change), idempotent re-runs are a no-op.
#
# This script does NOT download llama.cpp binaries or GGUF models — that is
# Step 2 (operator). It installs the unit + generates the config so the
# service is ready once the binaries land.
#
# Substrate-invocation rule: run from a Windows PowerShell window via
#   wsl -d Ubuntu -u root -- bash /home/factory/void_furnace/scripts/llama_server/install-llama-runtime.sh
# NOT `sudo bash ...` from inside a WSL shell (see
# .claude/rules/substrate-invocation.md).
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "ERROR: install-llama-runtime.sh must run as root" >&2
  echo "  wsl -d Ubuntu -u root -- bash /home/factory/void_furnace/scripts/llama_server/install-llama-runtime.sh" >&2
  exit 1
fi

log() { printf '[install-llama-runtime] %s\n' "$*"; }

# Resolve repo root (script lives in $REPO/scripts/llama_server/).
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "${SCRIPT_DIR}/../.." && pwd)"

UNIT_SRC="${SCRIPT_DIR}/llama-swap.service"
UNIT_DST="/etc/systemd/system/llama-swap.service"
TOPOLOGY="${SCRIPT_DIR}/topology.toml"
RUNTIME_DIR="${REPO_ROOT}/runtime"
SWAP_CONFIG="${RUNTIME_DIR}/llama-swap.yaml"

if [[ ! -f "${UNIT_SRC}" ]]; then
  log "ERROR: expected unit template at ${UNIT_SRC}"
  exit 1
fi
if [[ ! -f "${TOPOLOGY}" ]]; then
  log "ERROR: expected topology TOML at ${TOPOLOGY}"
  exit 1
fi

# 1. Generate the llama-swap config from the topology (maps each model_id to
#    its resolved llama-server command). Runs as the factory user's uv so the
#    generated paths/perms match the service user.
log "generating llama-swap config from ${TOPOLOGY}"
mkdir -p "${RUNTIME_DIR}"
# gen-swap-config runs AS the factory user (runuser below); the mkdir above
# ran as root, so the dir is root-owned and the factory write would fail with
# PermissionError. Make it factory-writable first (substrate-confirmed, OMR
# Step 2).
chown factory:factory "${RUNTIME_DIR}"
runuser -u factory -- bash -lc \
  "cd '${REPO_ROOT}' && uv run python -m scripts.llama_server.cli gen-swap-config --out '${SWAP_CONFIG}'"
chown factory:factory "${SWAP_CONFIG}"
log "wrote ${SWAP_CONFIG}"

# 2. Compare-then-install the systemd unit (only daemon-reload if it changed).
changed=0
if [[ -f "${UNIT_DST}" ]] && diff -q "${UNIT_SRC}" "${UNIT_DST}" >/dev/null 2>&1; then
  log "llama-swap.service already up-to-date; skipping"
else
  log "installing llama-swap.service"
  install -m 0644 -o root -g root "${UNIT_SRC}" "${UNIT_DST}"
  changed=1
fi

if (( changed == 1 )); then
  log "running systemctl daemon-reload"
  systemctl daemon-reload
fi

# 3. Enable (do NOT auto-start): the binaries + GGUFs are pulled in Step 2.
#    Starting before they exist would crash-loop the unit. The operator
#    starts it in Step 2 after the binaries land.
log "enabling llama-swap.service (NOT started — binaries land in OMR Step 2)"
systemctl enable llama-swap.service

log "done. Once Step 2 has installed llama-server + the GGUFs, start with:"
log "  systemctl start llama-swap.service"
log "  systemctl status llama-swap.service"
log "  curl -s http://127.0.0.1:8080/health"
