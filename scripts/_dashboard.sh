#!/usr/bin/env bash
# _dashboard.sh — Tier 2 observability snapshot for void_furnace.
#
# Aggregates seven surfaces into one render:
#   1. Timer state + next-fire schedule
#   2. Last 5 tick rows from ticks.jsonl
#   3. Open + closed issues and PRs on the target repo, with labels
#   4. Red flags (factory:needs-human, factory:paused, recent SubprocessUnkillable)
#   5. Recent runs/<id>/ dirs with role + age
#   6. Today's usd_signal total + last 3 cost ledger rows
#   7. Last 8 lines of void_furnace.service journal
#
# Run on demand from the host:
#   wsl -d Ubuntu -u root -- bash /home/factory/void_furnace/scripts/_dashboard.sh
#
# Auto-refresh every 30s (Linux):
#   wsl -d Ubuntu -u root -- watch -n 30 -t -c bash /home/factory/void_furnace/scripts/_dashboard.sh
#
# Auto-refresh from PowerShell:
#   while ($true) { Clear-Host; wsl -d Ubuntu -u root -- bash /home/factory/void_furnace/scripts/_dashboard.sh; Start-Sleep -Seconds 30 }
#
# Auth: gh queries run as factory via systemd-run with EnvironmentFile so
# GH_TOKEN reaches the credential helper. Substrate queries (journalctl,
# systemctl, /var/lib/void_furnace/) run directly as the invoking user
# (root, when invoked as documented above).

set -uo pipefail

CALC_REPO="${VF_TARGET_REPO:-aberson/void_furnace_calc}"
FACTORY_REPO="${VF_FACTORY_REPO:-aberson/void_furnace}"

# ── ANSI helpers ────────────────────────────────────────────────────────
if [[ -t 1 ]] && [[ "${TERM:-dumb}" != "dumb" ]]; then
  C_HEADER=$'\033[1;36m'
  C_DIM=$'\033[2m'
  C_RED=$'\033[1;31m'
  C_GREEN=$'\033[1;32m'
  C_YELLOW=$'\033[1;33m'
  C_RESET=$'\033[0m'
else
  C_HEADER=""; C_DIM=""; C_RED=""; C_GREEN=""; C_YELLOW=""; C_RESET=""
fi

section() {
  printf '\n%s── %s ──%s\n' "${C_HEADER}" "$1" "${C_RESET}"
}

# ── Run gh as factory (one shot, batches multiple gh calls) ─────────────
gh_as_factory() {
  systemd-run --uid=factory --gid=factory \
    -p EnvironmentFile=/etc/void_furnace/secrets.env \
    --quiet --pipe -- bash -lc "$1" 2>&1
}

# ── Header ──────────────────────────────────────────────────────────────
printf '%svoid_furnace dashboard%s   %s%s%s\n' \
  "${C_HEADER}" "${C_RESET}" "${C_DIM}" "$(date -u '+%Y-%m-%d %H:%M:%S UTC')" "${C_RESET}"

# ── 1. Timer ────────────────────────────────────────────────────────────
section "1. Timer"
if systemctl is-active --quiet void_furnace.timer 2>/dev/null; then
  echo "  ${C_GREEN}● active${C_RESET}"
  systemctl list-timers void_furnace.timer --no-pager 2>/dev/null | sed -n '2p' | sed 's/^/  /'
else
  echo "  ${C_RED}● INACTIVE${C_RESET}"
fi

# H3 Inv 3: last heartbeat. Written by orchestrator.tick() while a long
# subprocess runs; absence means either the factory hasn't ticked yet
# OR the tick never reached dispatch (paused/budget/no-action).
HEARTBEAT_FILE=/var/lib/void_furnace/lock/tick.heartbeat
if [[ -f "${HEARTBEAT_FILE}" ]]; then
  hb_age_s=$(( $(date +%s) - $(stat -c %Y "${HEARTBEAT_FILE}" 2>/dev/null || echo 0) ))
  hb_color="${C_GREEN}"
  [[ "${hb_age_s}" -gt 120 ]] && hb_color="${C_YELLOW}"
  [[ "${hb_age_s}" -gt 600 ]] && hb_color="${C_RED}"
  hb_payload=$(python3 - <<PYEOF 2>/dev/null || echo "?"
import json
with open("${HEARTBEAT_FILE}") as f:
    r = json.load(f)
print(f"{r.get('action','?')} run_id={r.get('run_id','-')}")
PYEOF
)
  printf '  last heartbeat: %s%ds ago%s  (%s)\n' "${hb_color}" "${hb_age_s}" "${C_RESET}" "${hb_payload}"
else
  echo "  ${C_DIM}last heartbeat: (none — no tick has reached dispatch yet)${C_RESET}"
fi

# ── 2. Recent ticks ─────────────────────────────────────────────────────
section "2. Last 5 ticks  (ts · action · decision · ms)"
TICKS=/var/lib/void_furnace/telemetry/ticks.jsonl
if [[ -f "${TICKS}" ]]; then
  python3 - <<PYEOF
import json, collections
lines = list(collections.deque(open("${TICKS}"), maxlen=5))
if not lines:
    print("  (ticks.jsonl is empty)")
for line in lines:
    line = line.strip()
    if not line:
        continue
    try:
        r = json.loads(line)
        ts = r.get("ts", "")[:19].replace("T", " ")
        action = r.get("action", "?")
        decision = r.get("decision", "?")
        ms = r.get("duration_ms", "?")
        print(f"  {ts}  {action:<11} {decision:<28} {ms:>5}ms")
    except Exception as e:
        print(f"  (malformed line: {e})")
PYEOF
else
  echo "  ${C_DIM}(no ticks.jsonl yet — timer has not fired)${C_RESET}"
fi

# ── 3 + 4. Issues, PRs, red flags  (batched single gh-as-factory call) ──
section "3+4. ${CALC_REPO}  ·  issues + PRs + red flags"
GH_OUT=$(gh_as_factory "
set -e
echo '__ISSUES__'
gh issue list --repo ${CALC_REPO} --state all --limit 30 \
    --json number,title,labels,state \
    --jq '.[] | \"  #\(.number) [\(.state)] [\(.labels | map(.name) | join(\",\"))] \(.title)\"'
echo '__PRS__'
gh pr list --repo ${CALC_REPO} --state all --limit 30 \
    --json number,title,labels,state \
    --jq '.[] | \"  #\(.number) [\(.state)] [\(.labels | map(.name) | join(\",\"))] \(.title)\"'
echo '__NEEDS_HUMAN__'
gh issue list --repo ${CALC_REPO} --state all --label 'factory:needs-human' --json number --jq 'length'
echo '__PAUSED__'
gh issue list --repo ${CALC_REPO} --state all --label 'factory:paused' --json number --jq 'length'
echo '__END__'
")

issues=$(awk '/^__ISSUES__$/{flag=1;next}/^__PRS__$/{flag=0}flag' <<<"${GH_OUT}")
prs=$(awk '/^__PRS__$/{flag=1;next}/^__NEEDS_HUMAN__$/{flag=0}flag' <<<"${GH_OUT}")
needs_human=$(awk '/^__NEEDS_HUMAN__$/{getline; print; exit}' <<<"${GH_OUT}")
paused=$(awk '/^__PAUSED__$/{getline; print; exit}' <<<"${GH_OUT}")

[[ -z "${issues}" ]] && issues="  ${C_DIM}(no issues)${C_RESET}"
[[ -z "${prs}" ]]    && prs="  ${C_DIM}(no PRs)${C_RESET}"

echo "  Issues:"
echo "${issues}"
echo "  PRs:"
echo "${prs}"

# Red flags
unkillable=$(journalctl -u void_furnace.service --since '24 hours ago' --no-pager 2>/dev/null | grep -ci 'subprocess_unkillable' || true)
echo
if [[ "${needs_human:-0}" -gt 0 ]] || [[ "${paused:-0}" -gt 0 ]] || [[ "${unkillable:-0}" -gt 0 ]]; then
  printf '  ${C_RED}🚩 needs-human: %s · paused: %s · unkillable (24h): %s${C_RESET}\n' \
    "${needs_human:-0}" "${paused:-0}" "${unkillable:-0}"
else
  printf '  %s✓ clean (0 needs-human · 0 paused · 0 unkillable in last 24h)%s\n' \
    "${C_GREEN}" "${C_RESET}"
fi

# ── 5. Recent runs ──────────────────────────────────────────────────────
section "5. Recent runs (last 5)"
RUNS_DIR=/var/lib/void_furnace/runs
if [[ -d "${RUNS_DIR}" ]]; then
  count=$(find "${RUNS_DIR}" -mindepth 1 -maxdepth 1 -type d -not -name '_archive' 2>/dev/null | wc -l)
  if [[ "${count}" -eq 0 ]]; then
    echo "  ${C_DIM}(no runs yet)${C_RESET}"
  else
    find "${RUNS_DIR}" -mindepth 1 -maxdepth 1 -type d -not -name '_archive' \
      -printf '%T@\t%f\n' 2>/dev/null | sort -rn | head -5 | \
      while IFS=$'\t' read -r epoch run_id; do
        ts=$(date -u -d "@${epoch%.*}" '+%H:%M:%S UTC' 2>/dev/null || echo "?")
        meta="${RUNS_DIR}/${run_id}/meta.json"
        role="?"
        if [[ -f "${meta}" ]]; then
          role=$(python3 -c "import json; print(json.load(open('${meta}')).get('role','?'))" 2>/dev/null || echo "?")
        fi
        printf '  %s  %s  role=%s\n' "${ts}" "${run_id}" "${role}"
      done
  fi
else
  echo "  ${C_DIM}(no runs/ dir yet)${C_RESET}"
fi

# ── 6. Cost ledger ──────────────────────────────────────────────────────
section "6. Cost (usd_signal — synthetic, NOT a bill)"
LEDGER=/var/lib/void_furnace/telemetry/cost_ledger.jsonl
TODAY_UTC=$(date -u +%Y-%m-%d)
if [[ -f "${LEDGER}" ]]; then
  python3 - <<PYEOF
import json, collections
total = 0.0
n_today = 0
with open("${LEDGER}") as f:
    for line in f:
        try:
            r = json.loads(line)
            if r.get("ts","").startswith("${TODAY_UTC}"):
                total += float(r.get("usd_signal", 0))
                n_today += 1
        except Exception:
            continue
print(f"  today: \${total:.4f}  ({n_today} role invocations on ${TODAY_UTC})")
print()
print("  last 3 rows:")
lines = list(collections.deque(open("${LEDGER}"), maxlen=3))
if not lines:
    print("    (ledger is empty)")
for line in lines:
    try:
        r = json.loads(line)
        ts = r.get("ts","")[:19].replace("T"," ")
        role = r.get("role","?")
        inp = r.get("input_tokens",0)
        out = r.get("output_tokens",0)
        usd = float(r.get("usd_signal",0))
        print(f"    {ts}  {role:<10} in={inp:>6} out={out:>6} usd_signal=\${usd:.4f}")
    except Exception as e:
        print(f"    (malformed: {e})")
PYEOF
else
  echo "  ${C_DIM}(no cost_ledger.jsonl yet — no claude calls have run)${C_RESET}"
fi

# ── 7. Recent journal ──────────────────────────────────────────────────
section "7. Last 8 lines of journal"
journalctl -u void_furnace.service --no-pager -n 8 -o cat 2>/dev/null | sed 's/^/  /' \
  || echo "  ${C_DIM}(journal unavailable)${C_RESET}"

# ── UI service status (Phase 1.7) ──────────────────────────────────────
# Discoverability footer: absent when the UI service isn't running so the
# bash dashboard stays clean for headless / SSH inspection paths.
if systemctl is-active --quiet void_furnace_ui.service 2>/dev/null; then
  printf '\n%sStreamlit UI:%s http://localhost:8502\n' "${C_DIM}" "${C_RESET}"
fi

# ── Footer ─────────────────────────────────────────────────────────────
echo
printf '%sLive tail:%s journalctl -u void_furnace.service -f\n' "${C_DIM}" "${C_RESET}"
printf '%sRefresh:%s   re-run this script (or wrap with `watch -n 30 -t -c bash %s`)\n' \
  "${C_DIM}" "${C_RESET}" "$0"
