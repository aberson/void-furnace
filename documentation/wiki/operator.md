# Operator runbook

Daily commands for running the void_furnace factory. **All shell commands are PowerShell on the Windows side** unless noted. Read-only diagnostics (`journalctl`, `gh issue list`) can run from any shell.

For the Streamlit operator UI walkthrough, see [`operator-ui.md`](operator-ui.md).

## Quick reference

| # | Action | Command |
|---|---|---|
| 1 | Pre-flight check substrate | `wsl -d Ubuntu -u root -- bash /home/factory/void_furnace/scripts/deploy.sh --check-only` |
| 2 | Deploy current master to substrate | `wsl -d Ubuntu -u root -- bash /home/factory/void_furnace/scripts/deploy.sh` |
| 3 | Reset target — preview | `wsl -d Ubuntu -u root -- bash /home/factory/void_furnace/scripts/reset-target.sh --dry-run` |
| 4 | Reset target — real | `wsl -d Ubuntu -u root -- bash /home/factory/void_furnace/scripts/reset-target.sh` |
| 5 | Enable factory tick timer | `wsl -d Ubuntu -u root -- systemctl enable --now void_furnace.timer` |
| 6 | Seed timer (one-shot tick) | `wsl -d Ubuntu -u root -- systemctl start void_furnace.service` |
| 7 | Open iteration | `wsl -d Ubuntu -u root -- systemd-run --uid=factory --gid=factory --pipe --collect --quiet -p EnvironmentFile=/etc/void_furnace/secrets.env bash -lc 'cd /home/factory/void_furnace && uv run void_furnace iteration start <issues> --notes "<msg>"'` |
| 8 | Watch live logs (any shell) | `journalctl -fu void_furnace.service` |
| 9 | Start operator UI | `wsl -d Ubuntu -u root -- systemctl enable --now void_furnace_ui.service` |
| 10 | Close iteration | `wsl -d Ubuntu -u root -- systemd-run --uid=factory --gid=factory --pipe --collect --quiet -p EnvironmentFile=/etc/void_furnace/secrets.env bash -lc 'cd /home/factory/void_furnace && uv run void_furnace iteration end <id>'` |
| 11 | Aggregate iteration | `wsl -d Ubuntu -u root -- systemd-run --uid=factory --gid=factory --pipe --collect --quiet -p EnvironmentFile=/etc/void_furnace/secrets.env bash -lc 'cd /home/factory/void_furnace && uv run void_furnace iteration aggregate <id>'` |
| 12 | Score iteration | `wsl -d Ubuntu -u root -- systemd-run --uid=factory --gid=factory --pipe --collect --quiet -p EnvironmentFile=/etc/void_furnace/secrets.env bash -lc 'cd /home/factory/void_furnace && uv run void_furnace iteration score <id>'` |
| 13 | Pause factory | `wsl -d Ubuntu -u root -- systemctl disable --now void_furnace.timer` |
| 14 | Browse UI | open `http://localhost:8502` in a Windows browser (see [`operator-ui.md`](operator-ui.md)) |

---

## M1 — Gen-0 substrate UAT (full workflow)

Validates Phase A scoring end-to-end against a real substrate iteration. Wall-clock budget: **<8h** for a clean run. Operator must keep the WSL VM alive throughout (Issue #32 workaround: hold a `journalctl -fu` tail open).

Run these in order. Each step is one PowerShell line.

### 1. Deploy current master to substrate
```powershell
wsl -d Ubuntu -u root -- bash /home/factory/void_furnace/scripts/deploy.sh --check-only
```
Expect: commits-ahead listed, `uv sync --dry-run` plan, exit 0. If clean:
```powershell
wsl -d Ubuntu -u root -- bash /home/factory/void_furnace/scripts/deploy.sh
```

### 2. Start (or restart) the UI service
```powershell
wsl -d Ubuntu -u root -- systemctl restart void_furnace_ui.service
```
(Use `enable --now` instead if it's never been started.) See [`operator-ui.md`](operator-ui.md) for which pages to watch during M1.

### 3. Preview the target reset
```powershell
wsl -d Ubuntu -u root -- bash /home/factory/void_furnace/scripts/reset-target.sh --dry-run
```
Expect: 4 `[DRY-RUN] would: gh issue create …` lines, force-push plan to seed commit `1d12f47`, no `ERROR:`, no `skipping`. If you see `skipping`, the seed-issues titles collide with closed historical issues — rename them with a unique suffix and re-deploy.

### 4. Real reset
```powershell
wsl -d Ubuntu -u root -- bash /home/factory/void_furnace/scripts/reset-target.sh
```
Capture the 4 issue numbers it prints — feed them to step 7.

### 5. Open a journalctl tail (keeps WSL alive)
Open a **second terminal** — any WSL shell will do (`abero@Apex:~$`). Run:
```bash
journalctl -fu void_furnace.service
```
Leave this terminal open the entire time the factory is running. Closing it lets WSL's host-side idle shutdown kill the tick timer (Issue #32).

### 6. Enable + seed the factory timer
From PowerShell:
```powershell
wsl -d Ubuntu -u root -- systemctl enable --now void_furnace.timer
```
Then manually fire one tick so systemd computes `NextElapseUSecMonotonic` (Issue #40):
```powershell
wsl -d Ubuntu -u root -- systemctl start void_furnace.service
```
Your journalctl tail in step 5 should show new entries within seconds.

### 7. Open the iteration
Substitute the 4 issue numbers from step 4 for `<i1> <i2> <i3> <i4>`:
```powershell
wsl -d Ubuntu -u root -- systemd-run --uid=factory --gid=factory --pipe --collect --quiet -p EnvironmentFile=/etc/void_furnace/secrets.env bash -lc 'cd /home/factory/void_furnace && uv run void_furnace iteration start <i1> <i2> <i3> <i4> --notes "iteration 2 / Generation 0 — Phase A baseline"'
```
Capture the printed `iteration_id`. You'll need it in steps 9, 10, 11.

**Why the long `systemd-run` envelope:** the iteration CLI needs `GH_TOKEN` to capture `target_version` + `governance_sha` via `gh api`. `systemd-run -p EnvironmentFile=/etc/void_furnace/secrets.env` loads the token into the spawned process without exposing it to the calling shell.

### 8. Wait
The factory tick fires every minute. Each issue walks `triaging → accepted → in-progress → needs-review → approved → closed`. Watch progress in the UI (Flow + Iterations + Health pages — see [`operator-ui.md`](operator-ui.md)) and the journalctl tail.

Budget: <8h. If a single issue is stuck >2h in one stage, check `factory:needs-human` label on the target — recovery sweep escalates blocked issues there.

### 9. Close the iteration
Once all 4 PRs are merged (or the wall-clock budget expires):
```powershell
wsl -d Ubuntu -u root -- systemd-run --uid=factory --gid=factory --pipe --collect --quiet -p EnvironmentFile=/etc/void_furnace/secrets.env bash -lc 'cd /home/factory/void_furnace && uv run void_furnace iteration end <iteration_id>'
```

### 10. Inspect aggregates
```powershell
wsl -d Ubuntu -u root -- systemd-run --uid=factory --gid=factory --pipe --collect --quiet -p EnvironmentFile=/etc/void_furnace/secrets.env bash -lc 'cd /home/factory/void_furnace && uv run void_furnace iteration aggregate <iteration_id>'
```
For a CLEAN run: `issues_processed=4`, `prs_merged=4`, `total_usd_signal > 0`, `escalations_needs_human=0`.

### 11. Score the iteration
```powershell
wsl -d Ubuntu -u root -- systemd-run --uid=factory --gid=factory --pipe --collect --quiet -p EnvironmentFile=/etc/void_furnace/secrets.env bash -lc 'cd /home/factory/void_furnace && uv run void_furnace iteration score <iteration_id>'
```
For a CLEAN run, expect exit 0 with `provisional=false`, `gates_passed=true`, `hi_compliance_ratio ∈ [0, 1]`, and a populated `hi_breakdown` per HI.

Exit code meanings:
- `0` = real, non-provisional score
- `1` = score is provisional (all HIs N/A, OR no merged PRs)
- `2` = at least one gate failed (score is meaningful but iteration is invalid)
- `3` = iteration_id not found

### 12. Write the runlog
Capture the M1 deliverable to `documentation/iteration-2-runlog.md`:
- `iteration_id` + `iteration score` output verbatim + per-HI breakdown commentary
- Anomalies in the journalctl tail; total wall-clock; total `usd_signal`
- Classification: CLEAN (all 4 closed, no escalations) or ESCALATED (≥1 `factory:needs-human`)

### 13. Pause the factory (post-M1)
```powershell
wsl -d Ubuntu -u root -- systemctl disable --now void_furnace.timer
```

---

## Per-command details

### Deploy

**Pull current master + sync deps + restart systemd units on the substrate.**

```powershell
# Preview — git fetch + diff + uv sync --dry-run, no mutation.
wsl -d Ubuntu -u root -- bash /home/factory/void_furnace/scripts/deploy.sh --check-only

# Real deploy.
wsl -d Ubuntu -u root -- bash /home/factory/void_furnace/scripts/deploy.sh
```

What it does: `git pull` against `/home/factory/void_furnace/`, `uv sync --extra ui` to refresh the venv, `install-systemd.sh` to update unit files if changed. Does NOT auto-`enable` any unit. After deploy, restart the UI service to pick up new code.

Common output patterns:
- `Already up to date.` → safe no-op, exit 0
- `Updating <sha>..<sha>` followed by a file list → real changes pulled
- Anything beginning with `ERROR:` → halt, do not proceed, paste the line to triage

### Reset target

**Force-push `aberson/void_furnace_calc` master to the seed commit + re-file the 4 seed issues + re-create `factory:*` labels.**

```powershell
wsl -d Ubuntu -u root -- bash /home/factory/void_furnace/scripts/reset-target.sh --dry-run
wsl -d Ubuntu -u root -- bash /home/factory/void_furnace/scripts/reset-target.sh
```

The script reads from `/home/factory/void_furnace/seed-issues/` on the substrate. Edit-and-deploy if you want different seed bodies/titles.

### Iteration CLI subcommands

All run as the `factory` user with `GH_TOKEN` loaded from `/etc/void_furnace/secrets.env`. The envelope is `wsl -d Ubuntu -u root -- systemd-run --uid=factory --gid=factory --pipe --collect --quiet -p EnvironmentFile=/etc/void_furnace/secrets.env bash -lc 'cd /home/factory/void_furnace && <cmd>'`. Long but mechanical — only the `uv run void_furnace iteration <subcommand>` tail varies.

The 5 subcommands: `start <issues...> --notes "<msg>"`, `current`, `list`, `end <id>`, `aggregate <id>`, `score <id>`.

**Why the envelope is so long:** `gh api` calls inside `iteration start` need `GH_TOKEN`. `systemd-run -p EnvironmentFile=…` loads `secrets.env` into the spawned process without exposing the token to the operator's shell (per [`../../.claude/rules/secrets-handling.md`](../../.claude/rules/secrets-handling.md)). Plain `wsl -u factory` skips this and the version-capture helpers fail with non-fatal warnings.

### Factory timer + manual ticks

```powershell
# Enable timer + start it
wsl -d Ubuntu -u root -- systemctl enable --now void_furnace.timer

# Fire a manual tick anytime
wsl -d Ubuntu -u root -- systemctl start void_furnace.service

# Check next scheduled tick
wsl -d Ubuntu -u root -- systemctl list-timers void_furnace.timer --no-pager

# Pause: disable + stop
wsl -d Ubuntu -u root -- systemctl disable --now void_furnace.timer
```

### Diagnostics (read-only — any shell)

```bash
# Live factory ticks
journalctl -fu void_furnace.service

# Recent factory output
journalctl -u void_furnace.service -n 100 --no-pager

# Issue state on target repo
gh -R aberson/void_furnace_calc issue list --state open --json number,title,labels -q '.[] | "\(.number) [\([.labels[].name] | join(","))] \(.title)"'

# Open PRs on target
gh -R aberson/void_furnace_calc pr list --state open

# Check what the substrate is deployed at
wsl -d Ubuntu -- bash -lc 'cd /home/factory/void_furnace && git log --oneline -1'
```

---

## When to escalate

- **Reset, but factory isn't progressing.** Check that the timer is enabled. Check the Flow page in the UI. Check `journalctl -fu` for errors. If a single issue is stuck >2h in one stage, look for `factory:needs-human`.
- **Cost climbing fast.** Check the Health page. Pause the timer if `usd_signal` for the current iteration is well above prior baselines.
- **Tests passing but iteration produces wrong code.** File a retro (see [`../../.claude/skills/target-retro/SKILL.md`](../../.claude/skills/target-retro/SKILL.md)) — the issue is governance, not code.
- **Factory dies and recovery sweep can't reclaim.** Open an issue on `aberson/void_furnace` with `.github/ISSUE_TEMPLATE/factory-bug.yml`.

## Common failure modes

See [`troubleshooting.md`](troubleshooting.md) for the full list.

| Symptom | Likely cause | Quick fix |
|---|---|---|
| `reset-target.sh` skips 3 of 4 issues | Seed-issue titles collide with closed historical issues | Append `— iter-N` suffix to colliding titles, re-deploy |
| `Flow` page shows "No open issues" but you ran the reset | Reset succeeded but factory timer is disabled | Enable timer (step 6 above) |
| `iteration score` exits 1 (provisional) on a CLEAN run | All HIs were N/A | Check PRs cite `HI-N` in body; check `seed-issues/*.md` references match `MISSION.md` HI labels |
| Factory dies mid-iteration with no journal output | WSL idle-shutdown killed the VM (Issue #32) | Hold `journalctl -fu` open in a second WSL terminal next time |
| `wsl -u root` works but `wsl -u factory` fails | Factory user not provisioned on substrate | See [`substrate.md`](substrate.md) |
