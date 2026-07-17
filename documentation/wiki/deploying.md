# Deploying

How to ship a factory change to the substrate. The deploy lifecycle is intentionally simple: `git pull` + `uv sync` + restart units. The complexity is in the substrate setup ([`substrate.md`](substrate.md)) and the operator runbook ([`operator.md`](operator.md)).

## The deploy command

```powershell
wsl -d Ubuntu -u root -- bash /home/factory/void_furnace/scripts/deploy.sh
```

That's it. The script:

1. **`git fetch + git pull origin master`** against `/home/factory/void_furnace/`.
2. **`uv sync --extra ui`** to refresh the venv (includes Streamlit deps).
3. **`install-systemd.sh`** to update `void_furnace.service`, `void_furnace.timer`, `void_furnace_ui.service` if their files changed.

Does **NOT** auto-`enable` any unit. The operator opts in via `systemctl enable --now`. This means a fresh deploy doesn't start the timer unbidden; the operator decides when to fire.

After deploy, the factory's tick service picks up new code on its next tick automatically. The UI service does NOT — restart it:

```powershell
wsl -d Ubuntu -u root -- systemctl restart void_furnace_ui.service
```

## The dry-run preview

```powershell
wsl -d Ubuntu -u root -- bash /home/factory/void_furnace/scripts/deploy.sh --check-only
```

Same as `deploy.sh` but with `--dry-run` flags throughout. Runs `git fetch` (network call) + `git diff HEAD origin/master --stat` + `uv sync --extra ui --dry-run`. No mutation; no service restart.

Useful as a health check before an iteration: confirms the substrate's clone is reachable, the master is fetchable, and the lockfile state is clean.

## Common output patterns

- `Already up to date.` → safe no-op, exit 0.
- `Updating <sha>..<sha>` followed by a file list → real changes pulled.
- `[deploy <ts>] uv sync --extra ui ...` followed by package additions → venv refreshed.
- Anything beginning with `ERROR:` → halt, do not proceed. Read the line; the script is verbose about what failed.

## Self-elevation via systemd-run

`deploy.sh` self-elevates from root to `factory` via:

```bash
systemd-run --uid=factory --gid=factory \
  --pipe --collect --quiet \
  -p EnvironmentFile=/etc/void_furnace/secrets.env \
  bash -c "<the actual deploy steps>"
```

This loads `GH_TOKEN` (for credential helper) and `CLAUDE_CODE_OAUTH_TOKEN` into the spawned process without exposing them to the calling shell. The script is launched as root (from PowerShell `wsl -u root`), drops to factory for the actual work.

Running deploy.sh as the operator's own WSL user (`abero`) would fail at the `systemd-run --uid=factory` step (insufficient privilege).

## What changes when

| Change type | Tick service | UI service | Restart needed? |
|---|---|---|---|
| `src/void_furnace/*.py` | Picks up on next tick automatically | N/A | No restart (timer naturally re-fires) |
| `src/void_furnace_ui/*.py` | N/A | Restart required | `systemctl restart void_furnace_ui.service` |
| `systemd/*.service` or `.timer` | Restart required | Restart required | `install-systemd.sh` does `daemon-reload` + the operator must `restart <unit>` |
| `scripts/*.sh` | Picks up on next invocation | Picks up on next invocation | No restart, but see "First deploy after deploy.sh edit" below |
| `pyproject.toml` deps | Picks up on next tick after `uv sync` | Restart required (new packages) | UI restart |
| `documentation/*` | No effect | No effect | No restart |
| `.github/*` | No effect | No effect | No restart |

## First deploy after deploy.sh edit

Known quirk (Issue #41): when `deploy.sh` is itself edited, the first deploy after the change runs the OLD script (loaded in bash memory before the `git pull` step). The new script doesn't take effect until the SECOND deploy.

Workaround: after any deploy that changes `deploy.sh`, re-run `deploy.sh` once.

This is a fundamental shell-execution quirk, not a factory bug. The script can't reload itself mid-execution without a re-spawn.

## Restart procedures

### Restart tick service mid-iteration

```powershell
wsl -d Ubuntu -u root -- systemctl restart void_furnace.service
```

This kills the currently-running tick (if any) and starts a fresh one. The recovery sweep on the next tick reclaims any orphaned state.

Use this when:
- You deployed a fix for a bug the current tick hit.
- The tick service appears hung (no journalctl output for > 5 min while timer is enabled).

### Restart UI service after deploy

```powershell
wsl -d Ubuntu -u root -- systemctl restart void_furnace_ui.service
```

Use this after every deploy that touches `src/void_furnace_ui/` or `pyproject.toml`'s `[project.optional-dependencies] ui`. The Streamlit process holds modules in memory; restarting picks up the new code.

The UI restart is fast (< 5s). Streamlit auto-rebinds to port 8502 cleanly.

### Restart both services

```powershell
wsl -d Ubuntu -u root -- systemctl restart void_furnace.service void_furnace_ui.service
```

Use after a deploy that touches both factory + UI surfaces (a common case during phase changes).

## Rollback

There is no "rollback" command. To revert a factory change:

1. `git log --oneline` to find the previous good commit.
2. `git revert <bad-commit>` on the operator's local checkout.
3. `git push origin master`.
4. Re-run `deploy.sh`.

For a faster revert (in an emergency), `git reset --hard <good-commit>` + force push. Use this only if the factory is actively causing damage; force-pushing master is otherwise frowned upon.

The substrate's clone doesn't preserve un-pulled history — `git pull` against a force-pushed master will fast-forward cleanly. No state to clean up.

## Where logs land

- **Factory tick logs:** `journalctl -u void_furnace.service`. Per-tick log lines, persisted by systemd-journald.
- **UI server logs:** `journalctl -u void_furnace_ui.service`. Streamlit's stdout + stderr.
- **Per-run artifacts:** `/var/lib/void_furnace/runs/<run_id>/transcripts/<role>.log`. Captures the full claude subprocess output including the JSON envelope.
- **Cost ledger:** `/var/lib/void_furnace/telemetry/cost_ledger.jsonl`. One line per role invocation.

journalctl rotation is per systemd defaults (`SystemMaxUse=10%`). Per-run dirs persist indefinitely until the operator archives them (see [`substrate.md`](substrate.md) § Log rotation).

## Verifying a deploy worked

After `deploy.sh` exits 0:

```bash
# Check the substrate is at the expected commit
wsl -d Ubuntu -- bash -lc 'cd /home/factory/void_furnace && git log --oneline -1'
```

Match the SHA against `git log --oneline -1` from the operator's local checkout.

```bash
# Confirm units are loaded with the new file
wsl -d Ubuntu -u root -- systemctl cat void_furnace.service | head
```

If a unit file changed, the loaded version should match the file on disk.

```powershell
# Confirm doctor checks pass
wsl -d Ubuntu -u root -- systemd-run --uid=factory --pipe --collect --quiet -p EnvironmentFile=/etc/void_furnace/secrets.env bash -lc 'cd /home/factory/void_furnace && uv run void_furnace doctor'
```

Exit 0 = substrate is healthy. Exit non-zero = read the doctor's output.

## See also

- [`substrate.md`](substrate.md) for the substrate layout and provisioning.
- [`operator.md`](operator.md) for the broader operator runbook.
- [`monitoring.md`](monitoring.md) for what to watch after deploy.
- `scripts/deploy.sh` — the actual script.
- `scripts/install-systemd.sh` — the systemd unit installer that deploy.sh calls.
