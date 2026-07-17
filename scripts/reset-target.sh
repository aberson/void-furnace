#!/usr/bin/env bash
# reset-target.sh — reset the void_furnace_calc target repo to its seed state
# for a clean V1 iteration-2 run.
#
# Actions (all idempotent):
#   1. Close all open PRs and issues on the target repo (best-effort).
#   2. Force-push master to the seed commit (recorded below).
#   3. Re-run scripts/seed-labels.sh from the seed-state target clone
#      (idempotent: gh label create -f).
#   4. Re-file the 3 seed issues from seed-issues/<NN>-<name>.md (skipped
#      with a log line if seed-issues/ does not yet exist; Step 2.1 deferred).
#
# Run as factory user from the void_furnace factory repo:
#   bash scripts/reset-target.sh                # default target: aberson/void_furnace_calc
#   bash scripts/reset-target.sh aberson/X      # explicit target
#   bash scripts/reset-target.sh --dry-run      # preview
#   VF_TARGET_REPO=aberson/X bash scripts/reset-target.sh
#
# The seed commit MUST point to a void_furnace_calc commit representing the
# desired starting state for the next factory iteration: scaffold + governance
# (MISSION.md, FACTORY_RULES.md, CLAUDE.md) but NO factory-built code.
# Initial value (Step 0.2): 7291d61 (root scaffold).
# Iter-2 update (2026-05-15): 1d12f47 (scaffold + retro target edits 1+2 +
# pre-build sharpenings; preserved on remote branch iter-2-seed).
#
# Auth: requires GH_TOKEN in env. Token lives in /etc/void_furnace/secrets.env
# (mode 0600 root:root). Two invocation patterns:
#   1. As root: `wsl -d Ubuntu -u root -- bash <path>/reset-target.sh [args]`
#      Self-elevates to factory via systemd-run with EnvironmentFile.
#   2. As factory with GH_TOKEN already in env: proceed directly. Used by
#      systemd auto-invocations and callers that wrap externally.
# A factory user without GH_TOKEN exits early with an explanatory error.
# git credential helper installed by bootstrap-vps.sh handles git push auth.
set -euo pipefail

# ---- self-elevate when invoked as root --------------------------------------
# bash -l → login shell sources factory's ~/.profile so ~/.local/bin (uv, gh,
# claude) is on PATH. systemd-run's default env is otherwise minimal.
if [[ "${EUID}" -eq 0 ]]; then
  exec systemd-run --uid=factory --gid=factory \
    -p EnvironmentFile=/etc/void_furnace/secrets.env \
    --pty --wait --quiet -- bash -l "$0" "$@"
fi

# ---- require GH_TOKEN in env when running as factory ------------------------
if [[ -z "${GH_TOKEN:-}" ]]; then
  cat <<'ERR' >&2
ERROR: reset-target.sh requires GH_TOKEN in env.

Invoke as root and let the script self-elevate:

  wsl -d Ubuntu -u root -- bash /home/factory/void_furnace/scripts/reset-target.sh [args]

Or wrap manually with secrets injected:

  sudo systemd-run --uid=factory --gid=factory \
      -p EnvironmentFile=/etc/void_furnace/secrets.env \
      --pty --wait --quiet -- bash scripts/reset-target.sh [args]
ERR
  exit 1
fi

SEED_COMMIT="1d12f47"
DEFAULT_TARGET="${VF_TARGET_REPO:-aberson/void_furnace_calc}"

# ---- arg parsing -----------------------------------------------------------
DRY_RUN=0
TARGET=""
for arg in "$@"; do
  case "${arg}" in
    --dry-run)
      DRY_RUN=1
      ;;
    --help|-h)
      sed -n '2,24p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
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
TARGET="${TARGET:-${DEFAULT_TARGET}}"

if [[ ! "${TARGET}" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]]; then
  echo "ERROR: target repo must be in <owner>/<name> form (got: ${TARGET})" >&2
  exit 2
fi

log() { printf '[reset-target] %s\n' "$*"; }
plan() { printf '[reset-target] [DRY-RUN] would: %s\n' "$*"; }

log "target repo: ${TARGET}"
log "seed commit: ${SEED_COMMIT}"
if (( DRY_RUN == 1 )); then
  log "mode: DRY-RUN (no remote mutations will be performed)"
else
  log "mode: LIVE"
fi

# ---- preflight: gh auth + repo reachable -----------------------------------
if ! command -v gh >/dev/null 2>&1; then
  echo "ERROR: gh CLI not found on PATH" >&2
  exit 1
fi
if ! command -v git >/dev/null 2>&1; then
  echo "ERROR: git not found on PATH" >&2
  exit 1
fi

if ! gh auth status >/dev/null 2>&1; then
  echo "ERROR: gh is not authenticated; expected GH_TOKEN or 'gh auth login'" >&2
  exit 1
fi

# Resolve repo root (script lives in $REPO/scripts/).
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "${SCRIPT_DIR}/.." && pwd)"

# ---- temp clone dir (cleaned up on exit) -----------------------------------
CLONE_DIR="$(mktemp -d -t reset-target-clone.XXXXXX)"
cleanup() { rm -rf "${CLONE_DIR}"; }
trap cleanup EXIT

# ---- 1. close all open PRs (best-effort) -----------------------------------
log "step 1: closing open PRs on ${TARGET}"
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

# ---- 2. close all open issues (best-effort) --------------------------------
log "step 2: closing open issues on ${TARGET}"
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

# ---- 3. force-push master to the seed commit -------------------------------
log "step 3: force-push master to seed commit ${SEED_COMMIT}"
log "  cloning ${TARGET} into ${CLONE_DIR}"
# Clone with gh so credentials propagate naturally. gh clone respects the
# GH_TOKEN env var without ever materializing it on argv.
if ! gh repo clone "${TARGET}" "${CLONE_DIR}/repo" -- --quiet >/dev/null 2>&1; then
  echo "ERROR: failed to clone ${TARGET}" >&2
  exit 1
fi

# Verify the seed commit exists in the clone before any destructive action.
if ! git -C "${CLONE_DIR}/repo" cat-file -e "${SEED_COMMIT}^{commit}" 2>/dev/null; then
  echo "ERROR: seed commit ${SEED_COMMIT} not present in ${TARGET}; aborting before force-push" >&2
  exit 1
fi

if (( DRY_RUN == 1 )); then
  plan "git -C ${CLONE_DIR}/repo push --force origin ${SEED_COMMIT}:refs/heads/master"
else
  if ! git -C "${CLONE_DIR}/repo" push --force origin "${SEED_COMMIT}:refs/heads/master" >/dev/null 2>&1; then
    echo "ERROR: force-push to ${TARGET} master failed" >&2
    exit 1
  fi
  log "  master is now at ${SEED_COMMIT}"
fi

# ---- 4. re-run seed-labels.sh ----------------------------------------------
log "step 4: re-run seed-labels.sh against ${TARGET}"
# After the force-push, the seed commit IS the tip of master. Reset the
# clone's working tree to that commit so we can find seed-labels.sh in the
# expected layout. Skip checkout in dry-run if the working tree is already
# at the right tree (clones default to master).
seed_labels_script="${CLONE_DIR}/repo/scripts/seed-labels.sh"
if (( DRY_RUN == 1 )); then
  # In dry-run mode we did not force-push, so master may be ahead of the seed
  # commit. Check out the seed commit explicitly to read the seed-state script.
  git -C "${CLONE_DIR}/repo" checkout --quiet "${SEED_COMMIT}" -- 2>/dev/null || \
    git -C "${CLONE_DIR}/repo" checkout --quiet "${SEED_COMMIT}" 2>/dev/null || true
fi

if [[ -f "${seed_labels_script}" ]]; then
  if (( DRY_RUN == 1 )); then
    plan "bash ${seed_labels_script} ${TARGET}"
  else
    log "  invoking ${seed_labels_script}"
    if ! bash "${seed_labels_script}" "${TARGET}"; then
      echo "ERROR: seed-labels.sh failed" >&2
      exit 1
    fi
  fi
else
  log "  WARN: scripts/seed-labels.sh not present at seed commit; skipping label seed"
fi

# ---- 5. re-file 3 seed issues ----------------------------------------------
log "step 5: re-file seed issues from ${REPO_ROOT}/seed-issues/"
seed_issues_dir="${REPO_ROOT}/seed-issues"
if [[ ! -d "${seed_issues_dir}" ]]; then
  log "  seed-issues/ directory not yet present (Step 2.1 deferred); skipping issue refile"
else
  # Glob seed-issues/*.md in lexical order (NN-name.md sorts naturally).
  shopt -s nullglob
  seed_files=("${seed_issues_dir}"/*.md)
  shopt -u nullglob

  if (( ${#seed_files[@]} == 0 )); then
    log "  seed-issues/ exists but contains no *.md files; nothing to refile"
  else
    log "  found ${#seed_files[@]} seed issue file(s)"
    for f in "${seed_files[@]}"; do
      base="$(basename "${f}" .md)"
      # Derive title from the filename: 01-lib -> "lib"; strip a leading NN-.
      title_slug="${base#[0-9]*-}"
      # First H1 of the file (if any) overrides the slug-derived title.
      first_h1=""
      if first_h1_line="$(grep -m1 -E '^# ' "${f}" 2>/dev/null)"; then
        first_h1="${first_h1_line# }"   # strip leading "# "
        first_h1="${first_h1#\# }"
      fi
      if [[ -n "${first_h1}" ]]; then
        title="${first_h1}"
      else
        title="${title_slug}"
      fi

      # Idempotency: skip if an issue with this exact title is currently OPEN.
      # Closed prior-iteration issues with matching titles MUST NOT block
      # reseed -- iteration boundaries (R9b two-iteration UAT, manual factory
      # resets) require this script to file a fresh seed even when the prior
      # iteration's same-titled issue is closed. Bug #53 was the regression
      # from a prior --state all that conflated double-click protection
      # (intended) with reseed-blocking (broken).
      # Note: gh's search may be eventually-consistent; this is best-effort
      # de-dup, which is acceptable for a reset script.
      existing=""
      if existing="$(gh issue list --repo "${TARGET}" --state open \
            --search "in:title \"${title}\"" --json title,number \
            --jq ".[] | select(.title == \"${title}\") | .number" 2>/dev/null)"; then
        :
      fi

      if [[ -n "${existing}" ]]; then
        log "  issue with title '${title}' already exists (#${existing}); skipping"
        continue
      fi

      if (( DRY_RUN == 1 )); then
        plan "gh issue create --repo ${TARGET} --title '${title}' --body-file ${f} --label factory:triaging"
      else
        if gh issue create --repo "${TARGET}" \
            --title "${title}" \
            --body-file "${f}" \
            --label "factory:triaging" >/dev/null 2>&1; then
          log "  filed issue: '${title}' (from $(basename "${f}"))"
        else
          log "  WARN: failed to file issue '${title}' from $(basename "${f}") (continuing)"
        fi
      fi
    done
  fi
fi

log "done."
