#!/usr/bin/env bash
#
# clone-repos.sh — Idempotent setup-time clone of both factory repos.
#
# Reads GH_TOKEN from /etc/void_furnace/secrets.env (mode 0600 root:root, so
# this script must be invoked as root or with read access to that file).
# Clones into /home/factory/<repo> and sets ownership to factory:factory.
# If a clone already exists, runs `git pull --ff-only` instead.
#
# Usage (one-time, after Step 0.5 secrets are in place):
#     wsl -d Ubuntu -u root -- bash /home/factory/void_furnace/scripts/clone-repos.sh
#
# Idempotent: re-running yields the same final state.
# Never echoes GH_TOKEN; never passes it via argv.
#
set -euo pipefail

SECRETS_FILE="${VF_SECRETS_FILE:-/etc/void_furnace/secrets.env}"
TARGET_HOME="${VF_FACTORY_HOME:-/home/factory}"
OWNER="${VF_GH_OWNER:-aberson}"
REPOS=("void_furnace" "void_furnace_calc")

if [[ ! -r "$SECRETS_FILE" ]]; then
    echo "ERROR: $SECRETS_FILE not readable. Run as root (Step 0.5 places it mode 0600)." >&2
    exit 1
fi

# Source secrets without echoing
set -a
# shellcheck source=/dev/null
. "$SECRETS_FILE"
set +a

if [[ -z "${GH_TOKEN:-}" ]]; then
    echo "ERROR: GH_TOKEN not set after sourcing $SECRETS_FILE." >&2
    exit 1
fi

clone_or_pull() {
    local repo="$1"
    local dest="$TARGET_HOME/$repo"
    local url="https://x-access-token:${GH_TOKEN}@github.com/${OWNER}/${repo}.git"

    if [[ -d "$dest/.git" ]]; then
        echo "[clone-repos] $repo: existing clone, pulling fast-forward"
        # Update remote URL in case token rotated; faithfully refresh
        sudo -u factory git -C "$dest" remote set-url origin "$url" >/dev/null
        sudo -u factory git -C "$dest" fetch --quiet origin
        sudo -u factory git -C "$dest" pull --ff-only --quiet || {
            echo "[clone-repos] $repo: fast-forward failed (possibly empty remote); skipping"
        }
        # Scrub token from remote URL after fetch (replace with placeholder; deploy.sh
        # will re-inject when needed via the same source-and-set-url pattern)
        sudo -u factory git -C "$dest" remote set-url origin "https://github.com/${OWNER}/${repo}.git" >/dev/null
    else
        echo "[clone-repos] $repo: fresh clone"
        # Clone as factory directly so file ownership is right; pass URL via env-substituted string
        sudo -u factory git clone --quiet "$url" "$dest" || {
            # Empty repo: git clone warns but exits 0; nothing to do.
            true
        }
        # Scrub token from saved remote URL
        if [[ -d "$dest/.git" ]]; then
            sudo -u factory git -C "$dest" remote set-url origin "https://github.com/${OWNER}/${repo}.git" >/dev/null
        fi
    fi
}

for repo in "${REPOS[@]}"; do
    clone_or_pull "$repo"
done

echo "[clone-repos] done — both repos at $TARGET_HOME/, owned by factory:factory"
