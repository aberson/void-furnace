# Monitoring

How to watch a running factory. The operator UI's Health page is the at-a-glance answer; everything below is for cases where the UI isn't enough.

## Operator UI — `http://127.0.0.1:8502`

See [`operator-ui.md`](operator-ui.md) for the full walkthrough. For monitoring specifically:

| Page | When to look |
|---|---|
| `/Health` | Always-on. Heartbeat color is the first signal. Daily cost rollup catches runaway spend. Iteration table sits inside this page; after `iteration score <id>` ran, expand the row to see gate verdicts and HI breakdown. |
| `/` (Flow — the landing page) | When an issue is mid-progress and you want to see which stage it's in. |

## Journal

The substrate's primary monitoring surface. The factory service emits structured JSON for dispatch events plus terser line markers for workflow surfaces.

```bash
# Live factory ticks (any shell, including operator's own WSL session)
journalctl -fu void_furnace.service

# Live UI server
journalctl -fu void_furnace_ui.service

# Last 100 lines, no follow
journalctl -u void_furnace.service -n 100 --no-pager

# Since a specific time
journalctl -u void_furnace.service --since "2026-05-22 10:00"

# Filter for a specific issue (the event lines include issue numbers as integers)
journalctl -u void_furnace.service | grep '"issue": 17'
```

## Structured event keys

Each role posts a structured JSON line via Python's `logging.JsonFormatter`. Common keys:

```json
{"event": "orchestrator.dispatch", "action": "triage", "issue": 17, "pr": null, "run_id": "<ulid>", "iteration_id": <id>}
{"event": "coder.no_diff", "issue_number": 17, "run_id": "<ulid>", "branch": "<branch>", "tick_start_sha": "<sha>", "provider": "anthropic_cli", "model_id": "claude-sonnet-4-6"}
{"event": "validator.verdict", "verdict": "NEEDS_FIX", "pr": 42, "head_sha": "<sha>", "run_id": "<ulid>"}
{"event": "auto_merge.merged", "pr": 42, "run_id": "<ulid>"}
{"event": "recovery.case3_exhausted_fix_budget", "issue": 17, "fix_attempts": 2}
```

Plus terser line markers:

```
recovery.case1_stranded_in_progress: removed factory:in-progress from issue #17
recovery.case2.unverdicted_pr_detected: PR #42 head=<sha>
validator.checks_fetch_failed: gh pr checks returned <error>
validator.missing_named_artifact: src/mathops.py per MISSION.md
```

The structured-JSON shape is preferred for new code; legacy line markers stay as-is. Both work with `journalctl | grep`.

## SQLite state

State DB at `/var/lib/void_furnace/state/state.db`. Read-only from any user (the file is world-readable; writes are factory-only via WAL mode).

**Always verify path first** — `sqlite3 <path>` creates an empty file if the path doesn't exist, owned by the invoking user. Saw this confuse a session 2026-05-20:

```bash
wsl -d Ubuntu -- ls -la /var/lib/void_furnace/state/state.db
```

### Common queries

Most recent iterations:
```bash
wsl -d Ubuntu -- sqlite3 /var/lib/void_furnace/state/state.db \
  'SELECT iteration_id, started_at, ended_at, seed_issues, notes FROM iteration ORDER BY iteration_id DESC LIMIT 5;'
```

Currently in-flight issues (have a label transition added but not removed):
```bash
wsl -d Ubuntu -- sqlite3 /var/lib/void_furnace/state/state.db \
  "SELECT issue_number, label, MAX(at) FROM label_transitions WHERE op='add' AND label LIKE 'factory:%' GROUP BY issue_number, label HAVING MAX(at) > COALESCE((SELECT MAX(at) FROM label_transitions lt2 WHERE lt2.issue_number=label_transitions.issue_number AND lt2.label=label_transitions.label AND op='remove'), '');"
```

(Yes that's ugly. The Flow page does it better; this is the substrate-only fallback.)

Cost per iteration:
```bash
wsl -d Ubuntu -- sqlite3 /var/lib/void_furnace/state/state.db \
  'SELECT iteration_id, total_usd_signal, issues_processed, prs_merged, escalations_needs_human FROM iteration_aggregates ORDER BY iteration_id DESC;'
```

Stuck `factory:needs-human` issues:
```bash
wsl -d Ubuntu -u root -- gh -R aberson/void_furnace_calc issue list --label factory:needs-human --json number,title,updatedAt
```

Issues with high `fix_attempts.count` (about to escalate):
```bash
wsl -d Ubuntu -- sqlite3 /var/lib/void_furnace/state/state.db \
  'SELECT issue_number, count, last_attempt_at FROM fix_attempts WHERE count >= 1 ORDER BY count DESC;'
```

`role_attempts` (triage/validator silent-loop detection):
```bash
wsl -d Ubuntu -- sqlite3 /var/lib/void_furnace/state/state.db \
  'SELECT issue_number, role, count, last_attempt_at FROM role_attempts WHERE count >= 1 ORDER BY count DESC;'
```

## Cost ledger

`telemetry/cost_ledger.jsonl` is append-only. One line per role invocation. Format:

```json
{"ts": "<iso>", "run_id": "<ulid>", "iteration_id": <id>, "role": "triage", "input_tokens": 1234, "output_tokens": 567, "usd_signal": 0.012, "model": "claude-sonnet-4-6"}
```

Quick analysis with `jq`:

```bash
# Total cost across all time
wsl -d Ubuntu -- jq -s '[.[] | .usd_signal] | add' /var/lib/void_furnace/telemetry/cost_ledger.jsonl

# Today's cost
wsl -d Ubuntu -- jq -s --arg today "$(date +%Y-%m-%d)" \
  '[.[] | select(.ts | startswith($today)) | .usd_signal] | add' \
  /var/lib/void_furnace/telemetry/cost_ledger.jsonl

# Per-iteration cost rollup
wsl -d Ubuntu -- jq -s 'group_by(.iteration_id) | map({iteration_id: .[0].iteration_id, total: ([.[].usd_signal] | add), count: length})' \
  /var/lib/void_furnace/telemetry/cost_ledger.jsonl
```

For more complex queries, the Iterations page already does this aggregation in the UI.

## Heartbeat

`/var/lib/void_furnace/lock/tick.heartbeat` is written every 30s by a daemon thread while a tick is mid-run. Stat the file to see how fresh:

```bash
wsl -d Ubuntu -- stat -c '%y %n' /var/lib/void_furnace/lock/tick.heartbeat
```

The UI's Health page color-codes this:

- **Green** — heartbeat written < 60s ago. Healthy.
- **Yellow** — 60-300s. The current tick is mid-run; a long claude call or systemd start delay can take this long.
- **Red** — > 300s or absent. Heartbeat daemon died OR no tick has fired in 5+ minutes. Either way, investigate.

For factory-paused state (`systemctl disable --now void_furnace.timer`), the heartbeat file doesn't exist at all. The UI handles this case (shows "factory paused" instead of red).

## Run-directory forensics

After a tick fires, `/var/lib/void_furnace/runs/<run_id>/` has the full picture. The `forensics.py` module rebuilds a tick's timeline:

```bash
wsl -d Ubuntu -u root -- systemd-run --uid=factory --pipe --collect --quiet -p EnvironmentFile=/etc/void_furnace/secrets.env bash -lc 'cd /home/factory/void_furnace && uv run void_furnace forensics rebuild <run_id>'
```

Or read the files directly:

```bash
wsl -d Ubuntu -- cat /var/lib/void_furnace/runs/<run_id>/meta.json | jq
wsl -d Ubuntu -- cat /var/lib/void_furnace/runs/<run_id>/transcripts/coder.log
wsl -d Ubuntu -- cat /var/lib/void_furnace/runs/<run_id>/exit_codes.json | jq
wsl -d Ubuntu -- cat /var/lib/void_furnace/runs/<run_id>/cost.json | jq
```

`transcripts/<role>.log` is the load-bearing artifact for debugging "why did the coder fail?" — it's the full claude subprocess output including the JSON envelope.

## Dashboard one-pager

`scripts/_dashboard.sh` prints a one-screen factory status:

```bash
wsl -d Ubuntu -- bash /home/factory/void_furnace/scripts/_dashboard.sh
```

Output sections:

- Substrate health (timer enabled? service active? UI active?)
- Lockfile state + heartbeat freshness
- Label counts on `void_furnace_calc`
- Recent 5 ticks (role + outcome)
- Iteration summary (current iteration_id + in-flight)
- Cost today

The Health page in the UI shows the same data with autorefresh; the dashboard script is useful for terminal sessions where the UI isn't open.

## What "healthy" looks like

A healthy factory:

- Heartbeat **green** when a tick is mid-run, absent when paused.
- Zero `factory:needs-human` issues OR the operator knows about each one.
- `fix_attempts.count` stays ≤ 1 — issues that hit 2 escalate, count drops.
- `role_attempts.count` stays ≤ 1 — same shape.
- `cost_ledger.jsonl` grows slowly (sub-second per role invocation, ~$0.01-0.05 per run).
- `runs/<run_id>/` directories accumulate; old ones can be archived after their iteration ends.

A degraded factory:

- Heartbeat **red** with timer enabled. Means heartbeat daemon died or systemd is failing to start the service. Check journalctl.
- Multiple `factory:needs-human` issues. Means recovery sweep is escalating; check what's wrong with the seed issues or the target governance.
- `fix_attempts.count >= 2` for any issue. Means recovery case 3 should have escalated; if it hasn't, the recovery sweep itself is broken.
- Cost spiking (today's cost >> recent baseline). Pause the timer and investigate.

## See also

- [`operator-ui.md`](operator-ui.md) — the UI walkthrough.
- [`tick-lifecycle.md`](tick-lifecycle.md) — what a tick actually does.
- [`recovery-sweep.md`](recovery-sweep.md) — the 6 cases the sweep handles.
- [`troubleshooting.md`](troubleshooting.md) — symptom → cause → fix.
