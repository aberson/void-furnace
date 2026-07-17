#!/usr/bin/env bash
# deploy.sh — pull latest void_furnace, sync deps, restart service, run doctor.
# Idempotent.
#
# Invocation patterns:
#   1. As root: `wsl -d Ubuntu -u root -- bash /home/factory/void_furnace/scripts/deploy.sh`
#      Self-elevates to factory via systemd-run with EnvironmentFile=secrets.env.
#   2. As factory with GH_TOKEN already in env: proceed directly. This is the path
#      used by systemd auto-invocations and by callers that already wrap this
#      script in their own systemd-run.
#   3. As factory without GH_TOKEN: errors out with the correct invocation hint.
#      Plain `git pull` against the private repo would otherwise hang on a
#      credential prompt that never arrives in non-interactive mode.
#
# Flags:
#   --check-only   H3 Inv 4: dry-run mode. Runs `git fetch` + `git diff
#                  HEAD origin/master --stat` and `uv sync --dry-run`,
#                  then exits without restarting the service. Uses the
#                  SAME self-elevation + credential helper as the real
#                  deploy path so git auth is exercised end-to-end before
#                  any live deploy.
#
# The git credential helper at /usr/local/bin/vf-git-credential-helper (installed
# by bootstrap-vps.sh step 9) reads ${GH_TOKEN} from env at invocation time;
# git operations Just Work as long as GH_TOKEN is set.
set -euo pipefail

# ---- usage ------------------------------------------------------------------
# Standalone helper so --help renders a stable doc regardless of how the
# header comment grows over time. (Previous `sed -n '2,25p' "$0"` broke
# silently when the comment block drifted past line 25.)
usage() {
    cat <<'USAGE'
deploy.sh — pull latest void_furnace, sync deps, restart service, run doctor.

Usage:
  deploy.sh                Live deploy: git pull, uv sync --extra ui, restart service, run doctor.
  deploy.sh --check-only   Dry-run: git fetch + git diff --stat + uv sync --extra ui --dry-run, no restart.
  deploy.sh --help         This message.

Invocation patterns:
  1. As root: `wsl -d Ubuntu -u root -- bash /home/factory/void_furnace/scripts/deploy.sh`
     Self-elevates to factory via systemd-run with EnvironmentFile=secrets.env.
  2. As factory with GH_TOKEN already in env: proceed directly.
  3. As factory without GH_TOKEN: errors out with the correct invocation hint.

The git credential helper at /usr/local/bin/vf-git-credential-helper (installed
by bootstrap-vps.sh step 9) reads ${GH_TOKEN} from env at invocation time; git
operations Just Work as long as GH_TOKEN is set.
USAGE
}

# ---- argument parsing -------------------------------------------------------
CHECK_ONLY=0
for arg in "$@"; do
    case "${arg}" in
        --check-only)
            CHECK_ONLY=1
            ;;
        --help|-h)
            usage
            exit 0
            ;;
        *)
            echo "ERROR: unknown flag: ${arg}" >&2
            echo "Usage: $0 [--check-only]" >&2
            exit 2
            ;;
    esac
done

# ---- self-elevate when invoked as root --------------------------------------
# bash -l makes the spawned shell a login shell so factory's ~/.profile is
# sourced — which adds ~/.local/bin to PATH (where pipx-installed `uv` and the
# claude CLI live). systemd-run's default env is minimal; without -l, `uv` and
# `claude` are not on PATH.
#
# --check-only uses the SAME self-elevation pattern so git auth is exercised
# in the dry-run path too -- this is what catches a credential-helper
# regression BEFORE the live deploy hits it (Tier 1+2 bug #1 pattern).
if [[ "${EUID}" -eq 0 ]]; then
    exec systemd-run --uid=factory --gid=factory \
        -p EnvironmentFile=/etc/void_furnace/secrets.env \
        --pty --wait --quiet -- bash -l "$0" "$@"
fi

# ---- require GH_TOKEN in env when running as factory ------------------------
if [[ -z "${GH_TOKEN:-}" ]]; then
    cat <<'ERR' >&2
ERROR: deploy.sh requires GH_TOKEN in env.

Invoke as root and let the script self-elevate:

  wsl -d Ubuntu -u root -- bash /home/factory/void_furnace/scripts/deploy.sh

Or wrap manually with secrets injected:

  sudo systemd-run --uid=factory --gid=factory \
      -p EnvironmentFile=/etc/void_furnace/secrets.env \
      --pty --wait --quiet -- bash scripts/deploy.sh
ERR
    exit 1
fi

REPO_DIR="${HOME}/void_furnace"

log() { printf '[deploy] %s\n' "$*"; }

cd "${REPO_DIR}"

# ---- --check-only dry-run path ---------------------------------------------
# Exercises git auth (fetch) and dependency resolution (uv sync --dry-run)
# without restarting the service. Exit 0 means "ready to deploy"; any
# non-zero exit means the live deploy would also fail.
if [[ "${CHECK_ONLY}" -eq 1 ]]; then
    log "check-only: git fetch (verifies credential helper + remote auth)"
    git fetch --quiet origin

    log "check-only: git diff HEAD origin/master --stat"
    git diff HEAD origin/master --stat || true

    # Phase 1.7 ships the operator UI as `void_furnace_ui.service`, which
    # depends on streamlit installed in the factory user's venv. Including
    # `--extra ui` here ensures every redeploy keeps the UI usable. Hosts
    # that don't want the UI can leave `void_furnace_ui.service` disabled
    # — the extra group is cheap to have installed (~30MB) but does not
    # affect the core `void_furnace.service` factory behavior.
    log "check-only: uv sync --extra ui --dry-run"
    uv sync --extra ui --dry-run

    log "check-only: OK (no service restart performed)"
    exit 0
fi

log "git pull --ff-only"
git pull --ff-only

# --extra ui keeps streamlit installed for void_furnace_ui.service (Phase 1.7).
# See the rationale comment in the --check-only path above.
log "uv sync --extra ui"
uv sync --extra ui

log "sudo systemctl restart void_furnace.service"
sudo /bin/systemctl restart void_furnace.service

log "uv run void_furnace doctor"
# Propagate doctor's exit code so a failed deploy is visible to the operator + cron.
exec uv run void_furnace doctor
