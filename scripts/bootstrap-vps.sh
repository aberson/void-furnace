#!/usr/bin/env bash
# bootstrap-vps.sh — provision a fresh Ubuntu 24.04 host for void_furnace.
# Idempotent: re-running on an already-provisioned host is a no-op.
# Run as root: sudo bash scripts/bootstrap-vps.sh
#
# Pinned versions (also recorded in documentation/runbook.md § "Versions in use"):
#   claude CLI: 2.1.138
#   uv:         0.11.12
#   gh:         2.92.0  (best-effort apt-pin; falls back to latest in stable)
#   python:     3.12.x  (whatever Ubuntu 24.04 ships in the noble repo)
#
# Does NOT clone repos. Step 0.5 (clone-repos.sh) handles that after secrets land.
#
# Idempotency contract:
#   - Exit 0 on a clean fresh-host run AND on re-run against an already-bootstrapped host.
#   - Every state-changing operation has a guard (existence check, --force flag, or
#     naturally-idempotent cmdlet such as `apt-get install`, `install -d`, or
#     `systemctl enable`).
#   - Never errors on "already exists" conditions.
#   - Safe to interrupt and re-run.
#   - Does NOT read, print, or transform any secret content. Secrets land in Step 0.5.
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
    echo "ERROR: bootstrap-vps.sh must run as root (use sudo)" >&2
    exit 1
fi

# ---- Pinned versions --------------------------------------------------------
CLAUDE_VERSION="2.1.138"
UV_VERSION="0.11.12"
GH_VERSION="2.92.0"  # best-effort apt-pin; the gh archive may not retain old versions

log() { echo "[bootstrap-vps] $*"; }

# ---- 1. Timezone + base apt packages ---------------------------------------
log "step 1: timezone + base apt packages"
current_tz="$(timedatectl show --property=Timezone --value 2>/dev/null || echo "")"
if [[ "${current_tz}" != "UTC" ]]; then
    timedatectl set-timezone UTC
fi

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y \
    curl \
    gpg \
    ca-certificates \
    git \
    unzip \
    python3.12 \
    python3.12-venv \
    pipx \
    ufw \
    unattended-upgrades \
    sqlite3 \
    build-essential

# ---- 2. ufw firewall --------------------------------------------------------
log "step 2: ufw firewall"
ufw default deny incoming >/dev/null
ufw default allow outgoing >/dev/null
ufw --force enable >/dev/null

# ---- 3. unattended-upgrades -------------------------------------------------
log "step 3: unattended-upgrades"
auto_upgrades_file="/etc/apt/apt.conf.d/20auto-upgrades"
desired_auto_upgrades='APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
'
if [[ ! -f "${auto_upgrades_file}" ]] || \
   ! diff -q <(printf '%s' "${desired_auto_upgrades}") "${auto_upgrades_file}" >/dev/null 2>&1; then
    printf '%s' "${desired_auto_upgrades}" > "${auto_upgrades_file}"
fi
systemctl enable unattended-upgrades >/dev/null 2>&1 || true

# ---- 4. gh CLI from official apt repo --------------------------------------
log "step 4: gh CLI (pin attempt ${GH_VERSION})"
gh_keyring="/etc/apt/keyrings/githubcli-archive-keyring.gpg"
gh_sources="/etc/apt/sources.list.d/github-cli.list"
if [[ ! -f "${gh_sources}" ]]; then
    install -d -m 0755 /etc/apt/keyrings
    curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
        > "${gh_keyring}"
    chmod go+r "${gh_keyring}"
    echo "deb [arch=amd64 signed-by=${gh_keyring}] https://cli.github.com/packages stable main" \
        > "${gh_sources}"
    apt-get update
fi

if ! command -v gh >/dev/null 2>&1; then
    if ! apt-get install -y "gh=${GH_VERSION}-1" 2>/dev/null; then
        log "WARN: gh=${GH_VERSION}-1 not in apt cache; falling back to latest stable"
        apt-get install -y gh
    fi
fi

# ---- 5. factory user + ssh dir + sudoers -----------------------------------
log "step 5: factory user + ssh dir + sudoers"
if ! id factory >/dev/null 2>&1; then
    useradd -m -s /bin/bash factory
fi
# passwd -l on an already-locked account is a no-op (returns 0).
passwd -l factory >/dev/null

install -d -m 0700 -o factory -g factory /home/factory/.ssh
if [[ -s /root/.ssh/authorized_keys ]]; then
    # Remote-host case: copy operator's root pubkey into factory's authorized_keys.
    log "  copying /root/.ssh/authorized_keys -> /home/factory/.ssh/authorized_keys"
    install -m 0600 -o factory -g factory /root/.ssh/authorized_keys /home/factory/.ssh/authorized_keys
else
    # WSL2 case: operator IS root via `wsl -u root`; no SSH-as-factory needed.
    log "  /root/.ssh/authorized_keys missing or empty; creating empty factory authorized_keys (WSL2 case)"
    install -m 0600 -o factory -g factory /dev/null /home/factory/.ssh/authorized_keys
fi

# Sudoers entry — atomic write via install(1).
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
fi

# ---- 6. void_furnace state tree --------------------------------------------
log "step 6: void_furnace state tree"
install -d -m 0755 -o root -g root /etc/void_furnace
install -d -o factory -g factory /var/lib/void_furnace
for sub in state telemetry telemetry/_archive runs runs/_archive lock; do
    install -d -o factory -g factory "/var/lib/void_furnace/${sub}"
done

# ---- 7. claude CLI pinned for factory user ---------------------------------
log "step 7: claude CLI (pin ${CLAUDE_VERSION})"
claude_already_pinned=0
if sudo -u factory bash -lc 'command -v claude >/dev/null 2>&1'; then
    claude_installed_version="$(sudo -u factory bash -lc 'claude --version 2>&1' | awk '{print $1}')"
    if [[ "${claude_installed_version}" == "${CLAUDE_VERSION}" ]]; then
        claude_already_pinned=1
    fi
fi

if [[ "${claude_already_pinned}" -eq 0 ]]; then
    # The official installer accepts a version argument; if the flag is unsupported on
    # a future release the installer falls back to latest and we surface a warning.
    if ! sudo -u factory bash -lc \
        "curl -fsSL https://claude.ai/install.sh | bash -s -- --version '${CLAUDE_VERSION}'"; then
        log "WARN: pinned-version install failed; retrying without version flag"
        sudo -u factory bash -lc "curl -fsSL https://claude.ai/install.sh | bash"
    fi
fi

# ---- 8. uv pinned for factory user via pipx --------------------------------
log "step 8: uv (pin ${UV_VERSION})"
uv_already_pinned=0
if sudo -u factory bash -lc 'command -v uv >/dev/null 2>&1'; then
    # `uv --version` prints e.g. "uv 0.11.12"
    uv_installed_version="$(sudo -u factory bash -lc 'uv --version 2>&1' | awk '{print $2}')"
    if [[ "${uv_installed_version}" == "${UV_VERSION}" ]]; then
        uv_already_pinned=1
    fi
fi

if [[ "${uv_already_pinned}" -eq 0 ]]; then
    sudo -u factory bash -lc "pipx install --force 'uv==${UV_VERSION}'"
    sudo -u factory bash -lc "pipx ensurepath" >/dev/null
fi

# ---- 9. git credential helper for factory user ------------------------------
# Install a tiny credential helper that reads GH_TOKEN from env at invocation
# time. Configure git globally for factory user to use it for github.com URLs.
# After this, every git operation (pull/push/fetch) against github.com Just
# Works whenever GH_TOKEN is in env — which it always is when invoked via
# systemd EnvironmentFile=/etc/void_furnace/secrets.env. The helper script
# contains no secrets; it just echoes ${GH_TOKEN}. Token stays in secrets.env.
log "step 9: git credential helper for factory user"
helper_path="/usr/local/bin/vf-git-credential-helper"
helper_content='#!/bin/sh
# void_furnace git credential helper. Reads GH_TOKEN from env at invocation
# time. Token is never on disk in this file (it lives only in
# /etc/void_furnace/secrets.env, injected via systemd EnvironmentFile=).
echo "username=x-access-token"
echo "password=${GH_TOKEN:-}"
'
if [[ ! -f "${helper_path}" ]] || \
   ! diff -q <(printf '%s' "${helper_content}") "${helper_path}" >/dev/null 2>&1; then
    tmp_helper="$(mktemp)"
    printf '%s' "${helper_content}" > "${tmp_helper}"
    install -m 0755 -o root -g root "${tmp_helper}" "${helper_path}"
    rm -f "${tmp_helper}"
fi

# Configure git globally for factory: use the helper for github.com URLs.
# Scope to https://github.com/ specifically so non-GitHub remotes are unaffected.
desired_helper_value="${helper_path}"
current_helper_value="$(sudo -u factory git config --global --get \
    credential.https://github.com.helper 2>/dev/null || echo '')"
if [[ "${current_helper_value}" != "${desired_helper_value}" ]]; then
    sudo -u factory git config --global \
        credential.https://github.com.helper "${desired_helper_value}"
fi

# ---- 10. final report -------------------------------------------------------
log "step 10: final report"
claude_v="$(sudo -u factory bash -lc 'claude --version 2>/dev/null' || echo 'unknown')"
uv_v="$(sudo -u factory bash -lc 'uv --version 2>/dev/null' || echo 'unknown')"
gh_v="$(gh --version 2>/dev/null | head -n1 || echo 'unknown')"

cat <<EOF
bootstrap-vps.sh: complete
  claude: ${claude_v}
  uv:     ${uv_v}
  gh:     ${gh_v}
  git credential helper: ${helper_path}

Next: run scripts/clone-repos.sh once /etc/void_furnace/secrets.env is in place
(see documentation/runbook.md § Secrets).
EOF
