# Substrate invocation

Default to **PowerShell on the Windows side** for substrate commands that need the `factory` user, root self-elevation via `systemd-run`, or `/etc/void_furnace/secrets.env`. Do not propose running them from inside a WSL shell as the operator's own user.

## Why

The substrate ships secrets via `/etc/void_furnace/secrets.env` (mode 0600, root-readable). Scripts like `scripts/reset-target.sh` and `scripts/install-systemd.sh` self-elevate via `systemd-run --uid=factory --gid=factory -p EnvironmentFile=/etc/void_furnace/secrets.env`, which pulls `GH_TOKEN` and the OAuth token into the spawned process without exposing them to the calling shell. This relies on the script being launched as root.

Inside a WSL shell as a normal user, getting to root requires `sudo`, which prompts for the operator's Linux password. That password is rarely needed in normal workflows and is easy to forget — friction that has bitten the operator (2026-05-20).

From PowerShell, `wsl -d Ubuntu -u root -- ...` switches users via WSL's Windows-trust model and requires no password. The script then self-elevates to factory cleanly.

## How to apply

When proposing a substrate command, default to this form:

```powershell
# Substrate command needing root / factory / secrets:
wsl -d Ubuntu -u root -- bash /home/factory/void_furnace/scripts/<script>.sh [args]
```

Run from a **Windows PowerShell window**, not from inside an existing `wsl` terminal session.

For read-only diagnostics that the operator's own WSL user can do (no secrets, no factory state), the WSL shell is fine — for example:

```bash
# This is OK from abero@Apex inside WSL:
journalctl -fu void_furnace.service
journalctl -fu void_furnace_ui.service
```

The line: if the command writes to `/var/lib/void_furnace/`, mutates the target repo, deploys systemd units, or reads `/etc/void_furnace/secrets.env`, it must go through PowerShell + `wsl -u root`. If it only reads journals, public state, or operator-owned files, the WSL shell is fine.

## Canonical commands

- **Reset target + file seed issues:** `wsl -d Ubuntu -u root -- bash /home/factory/void_furnace/scripts/reset-target.sh [--dry-run]`
- **Deploy:** `wsl -d Ubuntu -u root -- bash /home/factory/void_furnace/scripts/deploy.sh [--check-only]`
- **Install/refresh systemd units:** `wsl -d Ubuntu -u root -- bash /home/factory/void_furnace/scripts/install-systemd.sh`
- **Open iteration / aggregate / score (CLI lives in factory venv):** these run as the `factory` user; reach them via:
  ```powershell
  wsl -d Ubuntu -u factory -- bash -lc 'cd /home/factory/void_furnace && uv run void_furnace iteration <subcommand> [args]'
  ```
  The `bash -l` ensures factory's `~/.profile` is sourced so `~/.local/bin/uv` is on PATH.

## See also

- Workspace-level rule: `dev/.claude/rules/windows-shell.md` — covers the bash → Windows-native boundary gotchas (PowerShell encoding, file-path visibility, gh from wrong cwd).
- [`secrets-handling.md`](secrets-handling.md) — why secrets MUST flow via systemd's EnvironmentFile, never through shell env.
