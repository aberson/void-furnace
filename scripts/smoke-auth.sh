#!/usr/bin/env bash
#
# smoke-auth.sh — Verify CLAUDE_CODE_OAUTH_TOKEN is live before systemd takes over.
#
# Uses systemd-run to invoke `claude -p "..."` as the factory user with the
# secrets file injected via EnvironmentFile= — the token never appears in argv,
# never appears in this script's environment, and is dropped after the child
# process exits.
#
# Usage (operator, after Step 0.5 secrets are in place):
#     wsl -d Ubuntu -u root -- bash /home/factory/void_furnace/scripts/smoke-auth.sh
#
# Exit 0 on a successful response; non-zero otherwise.
#
set -euo pipefail

SECRETS_FILE="${VF_SECRETS_FILE:-/etc/void_furnace/secrets.env}"
CLAUDE_BIN="${VF_CLAUDE_BIN:-/home/factory/.local/bin/claude}"
PROMPT="${1:-say hello in three words}"

if [[ ! -f "$SECRETS_FILE" ]]; then
    echo "ERROR: $SECRETS_FILE not found." >&2
    exit 1
fi

if [[ ! -x "$CLAUDE_BIN" ]]; then
    echo "ERROR: $CLAUDE_BIN not executable. Was bootstrap-vps.sh run?" >&2
    exit 1
fi

# systemd-run drops privileges to factory and reads the token from the secrets
# file as root; the token never traverses argv or this script's env.
systemd-run \
    --quiet \
    --wait \
    --pipe \
    --uid=factory \
    --gid=factory \
    --working-directory=/home/factory \
    -p "EnvironmentFile=$SECRETS_FILE" \
    "$CLAUDE_BIN" -p "$PROMPT" </dev/null
