# Substrate

WSL2 + Ubuntu 24.04 LTS + systemd is the environment the factory runs against. Both production and development run on a WSL2 substrate (Ubuntu 24.04 LTS under Windows 11) on the operator's machine. They ship the same systemd units and the same `factory` user model.

## Layout

| Path | Purpose |
|---|---|
| `/home/factory/void_furnace/` | Factory clone (production code). Owned by `factory` user. |
| `/var/lib/void_furnace/state/state.db` | SQLite state (`per_target_lock`, `fix_attempts`, `role_attempts`, `label_transitions`, `iteration_aggregates`). |
| `/var/lib/void_furnace/runs/<run_id>/` | Per-run dirs: `meta.json`, `prompts/`, `transcripts/`, `exit_codes.json`, `cost.json`. |
| `/var/lib/void_furnace/telemetry/` | JSONL ledgers: `cost_ledger.jsonl`, `ticks.jsonl`, `iterations.jsonl`. |
| `/var/lib/void_furnace/lock/tick.lock` | Tick-overlap lockfile (per-host, not per-iteration). |
| `/etc/void_furnace/secrets.env` | mode 0600 root:root. `GH_TOKEN` + `CLAUDE_CODE_OAUTH_TOKEN`. **Never read directly** — see [`../../.claude/rules/secrets-handling.md`](../../.claude/rules/secrets-handling.md). |
| `/etc/systemd/system/void_furnace.service` | The factory tick service (`Type=simple`, `User=factory`). |
| `/etc/systemd/system/void_furnace.timer` | 10-minute tick trigger. |
| `/etc/systemd/system/void_furnace_ui.service` | Streamlit UI service on `127.0.0.1:8502`. |

## Users

- **`factory`** — runs all factory subprocesses. Owns `/home/factory/`, `/var/lib/void_furnace/`. Each systemd unit's `User=factory`. The CLI commands the operator runs via `systemd-run --uid=factory ...` self-elevate to this user from root.
- **`root`** — only used as a transition to `factory` via `systemd-run -p EnvironmentFile=/etc/void_furnace/secrets.env`. The operator's PowerShell `wsl -d Ubuntu -u root --` invocations use this path.
- **`abero`** (the operator's WSL user) — for read-only diagnostics. Can `journalctl -fu` without needing factory creds.

The `factory` user has no login shell and no password — it's only reachable via systemd's privilege drop. This prevents the operator's WSL session from being able to act as `factory` directly, which keeps the credential boundary clean.

## Substrate invocation pattern

Default to **PowerShell on the Windows side** for substrate commands that need `factory`, root self-elevation, or `/etc/void_furnace/secrets.env`. Do not propose running them from inside a WSL shell as the operator's own user. The full rationale is at [`../../.claude/rules/substrate-invocation.md`](../../.claude/rules/substrate-invocation.md).

```powershell
# Substrate command needing root / factory / secrets:
wsl -d Ubuntu -u root -- bash /home/factory/void_furnace/scripts/<script>.sh [args]
```

For read-only diagnostics the operator's own WSL user can do (no secrets, no factory state), the WSL shell is fine:

```bash
# OK from abero@Apex inside WSL:
journalctl -fu void_furnace.service
journalctl -fu void_furnace_ui.service
gh -R aberson/void_furnace_calc issue list
```

The line: if the command writes to `/var/lib/void_furnace/`, mutates the target repo, deploys systemd units, or reads `/etc/void_furnace/secrets.env`, it must go through PowerShell + `wsl -u root`. Otherwise the WSL shell is fine.

## First-time provisioning

(High-level sketch. The actual provisioning lives in `scripts/install-systemd.sh` + a hand-curated sequence. The operator runs this once per substrate.)

1. **Install prerequisites**: `apt install git python3.12 systemd`. Install `uv` per [astral-sh/uv](https://github.com/astral-sh/uv) instructions. Install `gh` per [cli.github.com](https://cli.github.com). Install Claude Code CLI per [claude.com/code](https://claude.com/code).
2. **Create the factory user**: `useradd -m -d /home/factory -s /usr/sbin/nologin factory`. No login shell — systemd self-elevation is the only entry point.
3. **Clone the factory**: as factory user (or chown after), `git clone https://github.com/aberson/void_furnace.git /home/factory/void_furnace`.
4. **Sync deps**: `cd /home/factory/void_furnace && uv sync --extra ui`. This populates `.venv` and installs streamlit for the UI.
5. **Seed the secrets file**: write `/etc/void_furnace/secrets.env` (mode 0600, root:root) with `GH_TOKEN=...` and `CLAUDE_CODE_OAUTH_TOKEN=...`. **Use in-place edits** (`sudo install -m 0600 /dev/stdin /etc/void_furnace/secrets.env <<'EOF' ... EOF`); never `cat`/`head`/`echo` the file. See [`../../.claude/rules/secrets-handling.md`](../../.claude/rules/secrets-handling.md).
6. **Install systemd units**: `wsl -d Ubuntu -u root -- bash /home/factory/void_furnace/scripts/install-systemd.sh`. This copies the 3 unit files into `/etc/systemd/system/` and runs `systemctl daemon-reload`.
7. **Verify**: `wsl -d Ubuntu -u root -- bash /home/factory/void_furnace/scripts/deploy.sh --check-only`. Should exit 0.

After step 7, the factory is installed. The operator opts in by enabling the timer (`systemctl enable --now void_furnace.timer`).

## Deploy lifecycle

`scripts/deploy.sh` is the canonical deploy. It:

1. `git fetch + git pull origin master` against `/home/factory/void_furnace/`.
2. `uv sync --extra ui` to refresh the venv.
3. `install-systemd.sh` to refresh unit files if changed.
4. Does NOT auto-`enable` any unit — operator opts in.

`scripts/deploy.sh --check-only` previews steps 1+2 via `--dry-run` flags. No mutation; no service restart. Useful as a health check.

The pattern is: deploy in PowerShell, then restart the UI service to pick up new UI code (`systemctl restart void_furnace_ui.service`). The factory tick service picks up new code on its next tick automatically.

## Systemd unit shape

The three units the factory ships:

**`void_furnace.service`** — the tick service. `Type=simple`, `User=factory`, `EnvironmentFile=/etc/void_furnace/secrets.env`, `ExecStart=/home/factory/void_furnace/.venv/bin/python -m void_furnace tick`. No `Type=oneshot` — V1 sign-off found that `Type=oneshot` + systemd 255 + WSL2 6.6 kills the tick at 14-17s with no log. `Type=simple` survived. The unit's `RuntimeMaxSec=600` caps runaway ticks at 10 minutes.

**`void_furnace.timer`** — fires `void_furnace.service` every 10 minutes via `OnUnitActiveSec=10min`. The 10-minute cadence is conservative; the operator can tighten via systemd unit override if a soak test needs faster turnaround.

**`void_furnace_ui.service`** — Streamlit UI. `Type=simple`, `User=factory`, `EnvironmentFile=/etc/void_furnace/secrets.env` (same file but the UI doesn't read tokens; it just inherits PATH), `After=network.target void_furnace.timer` (After NOT Requires — UI must work when factory paused). `ExecStart` runs streamlit with `--server.address 127.0.0.1 --server.port 8502 --server.headless true --browser.gatherUsageStats false --server.fileWatcherType none`.

**PATH discipline:** the UI service's `Environment="PATH=..."` is byte-for-byte identical to `void_furnace.service`'s. This is regression-guarded by `tests/test_systemd_unit_ui.py::test_path_environment_matches_factory_unit_byte_for_byte`. The lesson came from 2026-05-13 when a shorter PATH crashed validator subprocesses with `FileNotFoundError: 'uv'`.

## Secrets file

`/etc/void_furnace/secrets.env` holds two tokens:

```
GH_TOKEN=ghp_...
CLAUDE_CODE_OAUTH_TOKEN=sk-ant-oat...
```

Mode 0600, root:root. Read by `systemd-run --uid=factory ... -p EnvironmentFile=/etc/void_furnace/secrets.env` (which loads the env into the spawned process without exposing it to the calling shell). Never read directly — see [`../../.claude/rules/secrets-handling.md`](../../.claude/rules/secrets-handling.md).

Token rotation: use `sudo install -m 0600 /dev/stdin /etc/void_furnace/secrets.env` from a heredoc, or `sudo sed -i 's/^GITHUB_TOKEN=.*$/GITHUB_TOKEN=<new>/' /etc/void_furnace/secrets.env`. Effect-verify with `gh repo view aberson/void_furnace_calc` (PAT check) and `claude -p ok` (OAuth check).

The workspace has rotated tokens twice from filter-based defenses leaking content (2026-05-09). The discipline is "metadata-only checks + effect-based verification; never bytes."

## Backup + restore

`state.db` is the only mutable substrate state worth backing up. Everything else is either operator-recreatable (clone the repo, re-sync deps) or derivable from `state.db` + the immutable `runs/` directory.

```bash
# Backup
wsl -d Ubuntu -u root -- sqlite3 /var/lib/void_furnace/state/state.db ".backup '/var/backups/void_furnace_state_$(date +%Y%m%d).db'"

# Restore
wsl -d Ubuntu -u root -- systemctl stop void_furnace.timer void_furnace.service
wsl -d Ubuntu -u root -- cp /var/backups/void_furnace_state_<date>.db /var/lib/void_furnace/state/state.db
wsl -d Ubuntu -u root -- chown factory:factory /var/lib/void_furnace/state/state.db
wsl -d Ubuntu -u root -- systemctl start void_furnace.timer
```

`runs/<run_id>/` directories are append-only after creation. They can be tar'd and archived after an iteration ends; the factory only reads from them via forensics + retro_inventory.

## Version tracking — substrate / factory / target

Three different "versions" matter on a running substrate:

- **Substrate version** — the OS + WSL + systemd combination. Currently Ubuntu 24.04 LTS on WSL2 2.6.x with Win11 26200. Not under factory control; the operator manages it via `apt upgrade` + `wsl --update`.
- **Factory version** — the commit SHA of `/home/factory/void_furnace/`. Set by `scripts/deploy.sh`. Recorded per-run in `runs/<run_id>/meta.json` as `factory_version`. The Iterations table aggregates this across all runs in an iteration.
- **Target version** — the commit SHA of `aberson/void_furnace_calc` master at iteration start. Captured by `gh api` during `void_furnace iteration start`. Recorded in the `iteration` SQLite row as `target_version`.
- **Governance SHA** — the commit SHA where the target's three governance docs (`MISSION.md`, `FACTORY_RULES.md`, `CLAUDE.md`) lived at iteration start. Often the same as target_version, but tracked separately so a mid-iteration governance edit is visible.

These four fields let retros answer "which version of MISSION.md was iteration N measured against?" without re-deriving from git history.

## Log rotation

journalctl handles its own rotation per systemd defaults (`SystemMaxUse=10%`, `SystemMaxFileSize=...`). The factory doesn't manage journalctl rotation.

`runs/<run_id>/` directories accumulate indefinitely. The operator can archive old runs after an iteration ends:

```bash
wsl -d Ubuntu -u root -- tar czf /var/backups/runs-iter<N>.tar.gz /var/lib/void_furnace/runs/
wsl -d Ubuntu -u root -- find /var/lib/void_furnace/runs -mtime +30 -type d -exec rm -rf {} +
```

There's no automatic rotation policy — the operator decides retention. The `iterations` SQLite table holds the per-iteration aggregates independently, so deleting old `runs/<run_id>/` doesn't lose iteration-level data; it just makes per-run forensics impossible.

## Known issues

### Issue #32 — WSL idle-shutdown

WSL 2.6.3 + Win11 26200 ignores `.wslconfig vmIdleTimeout=-1`; the host kills the WSL distro ~30-60s after the last foreground `wsl.exe` session closes. This kills any mid-tick `void_furnace.service`.

**Workaround:** hold a foreground `journalctl -fu` shell open (`wsl -d Ubuntu -u root -- journalctl -fu void_furnace.service` in a PowerShell window, or `journalctl -fu void_furnace_ui.service` if monitoring the UI).

**Long-term fix:** a Task Scheduler keep-alive on the Windows host to keep the WSL2 substrate from idling out. Phase 1.8 R8a/R8b ships the Task Scheduler path.

### Issue #40 — Timer NextElapseUSecMonotonic=infinity after long disable

After `systemctl disable --now void_furnace.timer` (paused state) + later `enable --now`, the timer shows `NextElapseUSecMonotonic=infinity` until the service has been activated at least once. Then `OnUnitActiveSec=10min` starts scheduling normally.

**Workaround:** after re-enabling, fire one manual tick: `systemctl start void_furnace.service`. The timer's NextElapse field populates.

This is a systemd quirk, not a factory bug. Filed as low-priority follow-up; the workaround is one line.

### Issue #41 — First deploy after deploy.sh edit runs the old script

`deploy.sh` is loaded into bash memory before the `git pull` step runs. If the pull updates `deploy.sh` itself, the currently-running script is the OLD version. First run after a deploy.sh edit needs a second run to actually use the new script.

**Workaround:** after any deploy that changes `deploy.sh`, re-run `deploy.sh` once.

## Doctor command

`uv run void_furnace doctor` exercises the substrate's health invariants end-to-end. The operator runs it before any iteration:

- Lockfile path readable + writable by `factory`.
- `state.db` reachable + WAL mode enabled.
- `runs/`, `telemetry/`, `lock/` directories exist.
- `gh` authenticated against `void_furnace_calc` (a `gh repo view` exit-0 check).
- `claude -p ok` returns successfully (OAuth token valid).
- The 9 `factory:*` labels exist on the target repo.

Exit non-zero on any failure. The doctor's output is the operator's "is the substrate ready?" check before running `iteration start`.

## See also

- [`developer.md`](developer.md) — local factory dev.
- [`deploying.md`](deploying.md) — `deploy.sh` lifecycle in detail.
- [`monitoring.md`](monitoring.md) — what to watch on a running substrate.
- [`../../.claude/rules/substrate-invocation.md`](../../.claude/rules/substrate-invocation.md) — PowerShell + `wsl -u root` invocation pattern.
- [`../../.claude/rules/secrets-handling.md`](../../.claude/rules/secrets-handling.md) — secrets file discipline.
- [`troubleshooting.md`](troubleshooting.md) — common substrate errors.
