#!/usr/bin/env bash
# shutdown-factory.sh — Big Red Button.
#
# Actions:
#   1. Disable + stop void_furnace.timer (no further factory ticks).
#   2. Close all open PRs on the target repo (best-effort).
#   3. Close all open issues on the target repo (best-effort).
#   4. End all open iterations (best-effort). Each end fires its retro per
#      Phase 1.8 R6; retros are best-effort and never block end.
#
# Unlike reset-target.sh, this does NOT refile seed issues and does NOT
# force-push master. The substrate stays at whatever commit it's on; flow
# items go to zero, iterations drain, and the timer is idle until the
# operator re-enables it.
#
# Run as root from PowerShell (self-elevates to factory for gh):
#   wsl -d Ubuntu -u root -- bash /home/factory/void_furnace/scripts/shutdown-factory.sh
#   wsl -d Ubuntu -u root -- bash /home/factory/void_furnace/scripts/shutdown-factory.sh --dry-run
#
# Auth: requires GH_TOKEN. Lives in /etc/void_furnace/secrets.env. The root
# branch self-elevates to factory via systemd-run with EnvironmentFile.
set -euo pipefail

# ---- arg parsing -----------------------------------------------------------
DRY_RUN=0
TARGET=""
for arg in "$@"; do
  case "${arg}" in
    --dry-run)
      DRY_RUN=1
      ;;
    --help|-h)
      sed -n '2,17p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    -*)
      echo "ERROR: unknown flag: ${arg}" >&2
      exit 2
      ;;
    *)
      if [[ -n "${TARGET}" ]]; then
        echo "ERROR: only one target repo allowed (got '${TARGET}' and '${arg}')" >&2
        exit 2
      fi
      TARGET="${arg}"
      ;;
  esac
done
TARGET="${TARGET:-${VF_TARGET_REPO:-aberson/void_furnace_calc}}"

log() { printf '[shutdown-factory] %s\n' "$*"; }
plan() { printf '[shutdown-factory] [DRY-RUN] would: %s\n' "$*"; }

# ---- root branch: stop the timer, then self-elevate to factory --------------
if [[ "${EUID}" -eq 0 ]]; then
  log "step 1: disable + stop void_furnace.timer"
  if (( DRY_RUN == 1 )); then
    plan "systemctl disable --now void_furnace.timer"
  else
    if systemctl disable --now void_furnace.timer >/dev/null 2>&1; then
      log "  timer disabled + stopped"
    else
      log "  WARN: failed to disable timer (may already be disabled; continuing)"
    fi
  fi
  exec systemd-run --uid=factory --gid=factory \
    -p EnvironmentFile=/etc/void_furnace/secrets.env \
    --pty --wait --quiet -- bash -l "$0" "$@"
fi

# ---- factory branch: close all open PRs + issues ---------------------------
if [[ -z "${GH_TOKEN:-}" ]]; then
  cat <<'ERR' >&2
ERROR: shutdown-factory.sh requires GH_TOKEN in env.

Invoke as root and let the script self-elevate:

  wsl -d Ubuntu -u root -- bash /home/factory/void_furnace/scripts/shutdown-factory.sh [args]
ERR
  exit 1
fi

if [[ ! "${TARGET}" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]]; then
  echo "ERROR: target repo must be in <owner>/<name> form (got: ${TARGET})" >&2
  exit 2
fi

log "target repo: ${TARGET}"
if (( DRY_RUN == 1 )); then
  log "mode: DRY-RUN (no remote mutations)"
else
  log "mode: LIVE"
fi

if ! command -v gh >/dev/null 2>&1; then
  echo "ERROR: gh CLI not found on PATH" >&2
  exit 1
fi
if ! gh auth status >/dev/null 2>&1; then
  echo "ERROR: gh is not authenticated; expected GH_TOKEN or 'gh auth login'" >&2
  exit 1
fi

# ---- step 2: close open PRs ------------------------------------------------
log "step 2: closing open PRs on ${TARGET}"
pr_numbers=()
if pr_list_json="$(gh pr list --repo "${TARGET}" --state open --json number --jq '.[].number' 2>/dev/null)"; then
  while IFS= read -r n; do
    [[ -n "${n}" ]] && pr_numbers+=("${n}")
  done <<<"${pr_list_json}"
fi

if (( ${#pr_numbers[@]} == 0 )); then
  log "  no open PRs"
else
  log "  found ${#pr_numbers[@]} open PR(s): ${pr_numbers[*]}"
  for n in "${pr_numbers[@]}"; do
    if (( DRY_RUN == 1 )); then
      plan "gh pr close --repo ${TARGET} ${n}"
    else
      if gh pr close --repo "${TARGET}" "${n}" >/dev/null 2>&1; then
        log "  closed PR #${n}"
      else
        log "  WARN: failed to close PR #${n} (continuing)"
      fi
    fi
  done
fi

# ---- step 3: close open issues ---------------------------------------------
log "step 3: closing open issues on ${TARGET}"
issue_numbers=()
if issue_list_json="$(gh issue list --repo "${TARGET}" --state open --json number --jq '.[].number' 2>/dev/null)"; then
  while IFS= read -r n; do
    [[ -n "${n}" ]] && issue_numbers+=("${n}")
  done <<<"${issue_list_json}"
fi

if (( ${#issue_numbers[@]} == 0 )); then
  log "  no open issues"
else
  log "  found ${#issue_numbers[@]} open issue(s): ${issue_numbers[*]}"
  for n in "${issue_numbers[@]}"; do
    if (( DRY_RUN == 1 )); then
      plan "gh issue close --repo ${TARGET} ${n}"
    else
      if gh issue close --repo "${TARGET}" "${n}" >/dev/null 2>&1; then
        log "  closed issue #${n}"
      else
        log "  WARN: failed to close issue #${n} (continuing)"
      fi
    fi
  done
fi

# ---- step 4: end open iterations -------------------------------------------
log "step 4: ending open iterations"
open_ids=()
while IFS= read -r id; do
  [[ -n "${id}" ]] && open_ids+=("${id}")
done < <(uv run void_furnace iteration list 2>/dev/null | python3 -c "
import sys, json
try:
    for it in json.load(sys.stdin):
        if it.get('ended_at') is None:
            print(it['iteration_id'])
except Exception:
    pass
" 2>/dev/null || true)

if (( ${#open_ids[@]} == 0 )); then
  log "  no open iterations"
else
  log "  found ${#open_ids[@]} open iteration(s): ${open_ids[*]}"
  for id in "${open_ids[@]}"; do
    if (( DRY_RUN == 1 )); then
      plan "uv run void_furnace iteration end ${id} --notes shutdown-factory"
    else
      if uv run void_furnace iteration end "${id}" --notes "shutdown-factory" >/dev/null 2>&1; then
        log "  ended iteration #${id}"
      else
        log "  WARN: failed to end iteration #${id} (continuing)"
      fi
    fi
  done
fi

log "done. Factory paused; flow drained; iterations closed."
