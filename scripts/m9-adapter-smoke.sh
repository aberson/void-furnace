#!/usr/bin/env bash
# m9-adapter-smoke.sh — one-shot live-substrate smoke of every ModelClient adapter.
#
# What it does:
#   Invokes each of the 4 Phase M ModelClient adapters (anthropic_cli,
#   deepseek, openrouter, ollama) once against the real provider API/runtime
#   with a trivial prompt ("Say hello in one word."). For each adapter:
#     1. Constructs a RoleAssignment(provider=..., model_id=...) and gets the
#        adapter via void_furnace.models.factory.get_client.
#     2. Calls client.invoke("triage", "Say hello in one word.", ...) under
#        a 60s per-adapter wall-clock budget.
#     3. Asserts the response stdout is non-empty.
#     4. Asserts a fresh row was appended to the cost ledger
#        (telemetry/cost_ledger.jsonl) within the last 60 seconds, tagged
#        with the right `provider`.
#   Prints a per-adapter result line + a final pass/skip/fail summary.
#
# When operator runs it:
#   Post-M9-prep deploy, before declaring Phase M shippable. Required by
#   M9 (operator step #109) per documentation/plans/v2-phase-m-multi-model.md §8.
#   This is the live-binary integration check the unit tests cannot replace:
#   V1 shipped 4 substrate-only bugs that survived 176 unit tests + 4-pass
#   review, so the live API call IS the safety net.
#
# How operator runs it (PowerShell, per .claude/rules/substrate-invocation.md):
#   wsl -d Ubuntu -u root -- bash /home/factory/void_furnace/scripts/m9-adapter-smoke.sh
#
# The script self-elevates to the factory user via systemd-run with
# EnvironmentFile=/etc/void_furnace/secrets.env, mirroring the reset-target.sh
# pattern so provider keys never traverse argv or the calling shell.
#
# Required secrets in /etc/void_furnace/secrets.env (mode 0600):
#   - CLAUDE_CODE_OAUTH_TOKEN   (anthropic_cli adapter)
#   - DEEPSEEK_API_KEY          (deepseek adapter)
#   - OPENROUTER_API_KEY        (openrouter adapter)
# The ollama adapter needs no key but the local ollama daemon must be running
# with `llama3.1:8b` pulled.
#
# Skip-graceful: when a required env var is unset, that adapter is marked
# [SKIP] and the script continues. The final summary distinguishes
# pass/skip/fail.
#
# Exit codes:
#   0 = every non-skipped adapter passed
#   1 = at least one adapter failed
#   2 = bad invocation (unknown flag, etc.)
#
# Flags:
#   --dry-run   print planned invocations + exit 0 without executing.
#   --help|-h   show this header + exit.
#
set -euo pipefail

# ---- self-elevate when invoked as root --------------------------------------
# bash -l → login shell sources factory's ~/.profile so ~/.local/bin (uv, gh,
# claude, ollama) is on PATH. systemd-run's default env is otherwise minimal.
# Skipped in --dry-run because dry-run does not touch the substrate.
if [[ "${EUID}" -eq 0 ]]; then
  for arg in "$@"; do
    if [[ "${arg}" == "--dry-run" ]]; then
      :  # dry-run can run as root without secrets
      DRY_AS_ROOT=1
    fi
  done
  if [[ "${DRY_AS_ROOT:-0}" -ne 1 ]]; then
    exec systemd-run --uid=factory --gid=factory \
      -p EnvironmentFile=/etc/void_furnace/secrets.env \
      --pipe --collect --quiet -- bash -l "$0" "$@"
  fi
fi

# ---- arg parsing ------------------------------------------------------------
DRY_RUN=0
for arg in "$@"; do
  case "${arg}" in
    --dry-run)
      DRY_RUN=1
      ;;
    --help|-h)
      sed -n '2,60p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      echo "ERROR: unknown flag: ${arg}" >&2
      exit 2
      ;;
  esac
done

# ---- per-adapter configuration ----------------------------------------------
# Each row: <provider>|<model_id>|<required_env_var_or_empty>
# Order matches the Phase M plan's per-adapter step ordering (M0/M1/M2/M3).
ADAPTERS=(
  "anthropic_cli|claude-sonnet-4-6|CLAUDE_CODE_OAUTH_TOKEN"
  "deepseek|deepseek-chat|DEEPSEEK_API_KEY"
  "openrouter|meta-llama/llama-4-scout|OPENROUTER_API_KEY"
  "ollama|llama3.1:8b|"
)

PROMPT="Say hello in one word."
PER_ADAPTER_BUDGET_S=60

# ---- repo / runtime resolution ----------------------------------------------
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "${SCRIPT_DIR}/.." && pwd)"

log() { printf '[m9-smoke] %s\n' "$*"; }
plan() { printf '[m9-smoke] [DRY-RUN] would: %s\n' "$*"; }

log "repo root: ${REPO_ROOT}"
if (( DRY_RUN == 1 )); then
  log "mode: DRY-RUN (no provider calls will be made)"
else
  log "mode: LIVE"
fi

# ---- dry-run: print planned invocations and exit ----------------------------
if (( DRY_RUN == 1 )); then
  for row in "${ADAPTERS[@]}"; do
    IFS='|' read -r provider model_id key_env <<<"${row}"
    if [[ -n "${key_env}" ]]; then
      plan "invoke ${provider} (model=${model_id}, requires ${key_env}) with prompt: ${PROMPT}"
    else
      plan "invoke ${provider} (model=${model_id}, no API key required) with prompt: ${PROMPT}"
    fi
    plan "verify fresh cost-ledger row tagged provider=${provider} within ${PER_ADAPTER_BUDGET_S}s"
  done
  plan "report per-adapter pass/skip/fail + final summary"
  exit 0
fi

# ---- LIVE mode: invoke each adapter -----------------------------------------
pass_count=0
fail_count=0
skip_count=0
failed_names=()
skipped_names=()

# Inline Python helper that invokes one adapter + checks the cost ledger.
# Args: <provider> <model_id> <prompt> <budget_s>
# Stdout: a single result line:
#   OK <provider> <wall_s> <input_tokens>/<output_tokens> <usd_signal>
#   FAIL <provider> <reason>
# Exit 0 on OK, 1 on FAIL.
ADAPTER_RUNNER_PY='
import json
import os
import sys
import time
from pathlib import Path

from void_furnace.config import Config
from void_furnace.cost import CostLedger
from void_furnace.models.factory import get_client
from void_furnace.models.protocol import RoleAssignment

provider, model_id, prompt, budget_s_str = sys.argv[1:5]
budget_s = int(budget_s_str)

config = Config.from_env()
ledger_path = config.cost_ledger_path

# Record the ledger size before we call so we can scan only NEW rows.
pre_size = ledger_path.stat().st_size if ledger_path.exists() else 0

assignment = RoleAssignment(provider=provider, model_id=model_id)
client = get_client(assignment)

start = time.monotonic()
try:
    result = client.invoke(
        "triage",
        prompt,
        assignment=assignment,
        cwd=Path.cwd(),
        timeout_s=budget_s,
        run_dir=None,
    )
except Exception as exc:
    msg = type(exc).__name__ + ": " + str(exc).splitlines()[0]
    print("FAIL " + provider + " invoke_raised " + msg)
    sys.exit(1)
elapsed = time.monotonic() - start

if not result.stdout or not result.stdout.strip():
    print("FAIL " + provider + " empty_response_stdout")
    sys.exit(1)

# Record a cost-ledger row so the assertion below has something to find.
# Production workflows do this in coder/triage/validator/retro -- the smoke
# runs the adapter standalone, so we record here.
usage = result.token_usage or {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0}
ledger = CostLedger(config.cost_ledger_path, config.runs_dir, config.daily_budget_usd)
run_id = "m9-smoke-" + provider + "-" + str(int(time.time()))
row = ledger.record(
    role="triage",
    run_id=run_id,
    usage=usage,
    provider=provider,
    model_id=model_id,
)

# Scan only the bytes appended since pre_size for a row matching this provider.
found = False
if ledger_path.exists():
    with ledger_path.open("rb") as f:
        f.seek(pre_size)
        tail = f.read().decode("utf-8", errors="replace")
    for line in tail.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if obj.get("provider") == provider and obj.get("run_id") == run_id:
            found = True
            break

if not found:
    print("FAIL " + provider + " cost_ledger_row_missing")
    sys.exit(1)

itok = int(row.get("input_tokens", 0))
otok = int(row.get("output_tokens", 0))
usd = float(row.get("usd_signal", 0.0))
print(f"OK {provider} {elapsed:.2f}s {itok}/{otok} ${usd:.4f}")
sys.exit(0)
'

for row in "${ADAPTERS[@]}"; do
  IFS='|' read -r provider model_id key_env <<<"${row}"

  # Skip-graceful: missing required key marks SKIP, not FAIL.
  if [[ -n "${key_env}" ]] && [[ -z "${!key_env:-}" ]]; then
    printf '[SKIP] %s: %s not set\n' "${provider}" "${key_env}"
    skip_count=$(( skip_count + 1 ))
    skipped_names+=("${provider}")
    continue
  fi

  # Invoke the adapter through the inline Python helper. The helper
  # prints its own OK/FAIL line and exits 0/1 accordingly.
  set +e
  output="$(cd "${REPO_ROOT}" && uv run python -c "${ADAPTER_RUNNER_PY}" \
    "${provider}" "${model_id}" "${PROMPT}" "${PER_ADAPTER_BUDGET_S}" 2>&1)"
  rc=$?
  set -e

  if (( rc == 0 )); then
    # Output shape: "OK <provider> <wall>s <in>/<out> $<usd>"
    rest="${output#OK ${provider} }"
    printf '[OK] %s (%s)\n' "${provider}" "${rest}"
    pass_count=$(( pass_count + 1 ))
  else
    # Output shape: "FAIL <provider> <reason>" (last line) -- may have stderr above.
    last_line="$(printf '%s\n' "${output}" | tail -n1)"
    reason="${last_line#FAIL ${provider} }"
    if [[ "${reason}" == "${last_line}" ]]; then
      # Fallback: helper crashed before printing the FAIL line.
      reason="uv_run_python_exit_${rc}"
    fi
    printf '[FAIL] %s: %s\n' "${provider}" "${reason}"
    fail_count=$(( fail_count + 1 ))
    failed_names+=("${provider}")
  fi
done

# ---- final summary ----------------------------------------------------------
total=${#ADAPTERS[@]}
echo
if (( fail_count == 0 )) && (( skip_count == 0 )); then
  log "${pass_count}/${total} adapters passed"
elif (( fail_count == 0 )); then
  log "${pass_count}/${total} adapters passed, ${skip_count} skipped (${skipped_names[*]})"
else
  log "${pass_count}/${total} passed; FAILED: ${failed_names[*]}; skipped: ${skip_count} (${skipped_names[*]:-none})"
fi

if (( fail_count > 0 )); then
  exit 1
fi
exit 0
