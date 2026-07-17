# void_furnace runbook

> Operator runbook for the void_furnace dark factory. Build steps under [`plans/`](archive/plans/) fill in named sections of this document as their `Files:` deliverable.

## Table of contents

- [Substrate provisioning](#substrate-provisioning)
- [WSL2 setup (V1 substrate)](#wsl2-setup-v1-substrate)
- [VPS bootstrap](#vps-bootstrap) *(filled by Step 0.4)*
- [Versions in use](#versions-in-use) *(filled by Step 0.4 / 1.1)*
- [Secrets](#secrets) *(filled by Step 0.5)*
- [OAuth token bootstrap](#oauth-token-bootstrap) *(filled by Step 0.5)*
- [Acceptable use](#acceptable-use) *(filled by Step 0.5)*
- [Upgrade](#upgrade) *(filled by Step 0.7)*
- [Log rotation](#log-rotation) *(filled by Step 0.7)*
- [State backup](#state-backup) *(filled by Step 0.7)*
- [Schema](#schema) *(filled by Phase 1.5 H2)*
- [Operator UI (Streamlit, Phase 1.7)](#operator-ui-streamlit-phase-17) *(filled by Step U3)*
- [WSL keep-alive (issue #32 mitigation)](#wsl-keep-alive-issue-32-mitigation) *(filled by Step R8a)*
- [A1: native-Windows inference (Phase CV Step 12)](#a1-native-windows-inference-phase-cv-step-12) *(filled by Step 12-prep)*
- [Ollama setup (R5 / R6 retro role)](#ollama-setup-r5--r6-retro-role) *(filled by Step R5)*
- [Harness versioning](#harness-versioning) *(filled by Phase M Step M5)*
- [Harness rollback](#harness-rollback) *(filled by Phase M Step M5)*
- [Harness A/B comparison](#harness-ab-comparison) *(filled by Phase M Step M10)*
- [Autoresearch operator workflow](#autoresearch-operator-workflow) *(filled by Phase N Step N10)*
- [Troubleshooting](#troubleshooting) *(filled by Step 0.7)*
- [Target reset](#target-reset) *(filled by Step 3.1)*

## Substrate provisioning

The factory runs inside **WSL2 Ubuntu 24.04 LTS** on the operator's Windows 11 machine, for both development and production. The substrate is a standard Ubuntu 24.04 + systemd environment, so the bootstrap and deploy steps below are host-agnostic.

### WSL2 setup (V1 substrate)

**Pre-requisites:** Windows 11 with WSL2 enabled.

**Steps:**
1. Install Ubuntu 24.04 (`wsl --install -d Ubuntu`). Verify: `wsl -d Ubuntu -- lsb_release -d` prints "Ubuntu 24.04 LTS".
2. Confirm systemd is enabled (`/etc/wsl.conf` contains `[boot]\nsystemd=true`). Verify: `wsl -d Ubuntu -- systemctl is-system-running` returns `running` (or `degraded`, acceptable for WSL).
3. Set `vmIdleTimeout=-1` in `%USERPROFILE%\.wslconfig` so the distro stays alive between systemd-timer ticks:
   ```ini
   [wsl2]
   vmIdleTimeout=-1
   ```
4. Inside WSL as root: set timezone UTC, install base packages, configure ufw, configure unattended-upgrades, install `gh` from official repo:
   ```bash
   timedatectl set-timezone UTC
   apt-get update
   apt-get install -y curl gpg ca-certificates git unzip python3.12 python3.12-venv pipx ufw unattended-upgrades sqlite3 build-essential
   ufw default deny incoming; ufw default allow outgoing; ufw --force enable
   cat > /etc/apt/apt.conf.d/20auto-upgrades <<EOF
   APT::Periodic::Update-Package-Lists "1";
   APT::Periodic::Unattended-Upgrade "1";
   EOF
   systemctl enable unattended-upgrades
   # gh from official repo
   mkdir -p -m 755 /etc/apt/keyrings
   curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg > /etc/apt/keyrings/githubcli-archive-keyring.gpg
   chmod go+r /etc/apt/keyrings/githubcli-archive-keyring.gpg
   echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" > /etc/apt/sources.list.d/github-cli.list
   apt-get update && apt-get install -y gh
   ```
5. Create the `factory` user (locked password) and the `/var/lib/void_furnace/` tree:
   ```bash
   useradd -m -s /bin/bash factory
   passwd -l factory
   install -d -m 0700 -o factory -g factory /home/factory/.ssh
   touch /home/factory/.ssh/authorized_keys
   chown factory:factory /home/factory/.ssh/authorized_keys
   chmod 0600 /home/factory/.ssh/authorized_keys
   mkdir -p /etc/void_furnace
   mkdir -p /var/lib/void_furnace/{state,telemetry,telemetry/_archive,runs,runs/_archive,lock}
   chown -R factory:factory /var/lib/void_furnace
   ```
6. Add a sudoers entry permitting `factory` to restart its own service without a password (for `deploy.sh`):
   ```bash
   cat > /etc/sudoers.d/factory-systemctl <<EOF
   factory ALL=(root) NOPASSWD: /bin/systemctl restart void_furnace.service, /bin/systemctl status void_furnace.service, /bin/systemctl status void_furnace.timer, /bin/systemctl is-active void_furnace.timer
   EOF
   chmod 0440 /etc/sudoers.d/factory-systemctl
   ```
7. Install `claude` CLI and `uv` for `factory`:
   ```bash
   sudo -u factory bash -lc "curl -fsSL https://claude.ai/install.sh | bash"
   sudo -u factory bash -lc "pipx install uv && pipx ensurepath"
   ```

**Verification:**
```powershell
wsl -d Ubuntu -u factory -- bash -lc "which claude uv git gh; claude --version; uv --version; gh --version"
```
Expected: claude in `/home/factory/.local/bin`, uv in `/home/factory/.local/bin`, git/gh in `/usr/bin`, all version strings present.

## VPS bootstrap

[`scripts/bootstrap-vps.sh`](../scripts/bootstrap-vps.sh) provisions a fresh Ubuntu 24.04 host into a factory-ready state. **Idempotent — safe to re-run.** Every state-changing step is guarded; re-running on an already-bootstrapped host is a no-op.

**Run as root:**

For WSL2 (the production substrate, already pre-provisioned 2026-05-09; re-run is a no-op):
```powershell
wsl -d Ubuntu -u root -- bash /mnt/c/Users/abero/dev/void_furnace/scripts/bootstrap-vps.sh
```

For a remote Ubuntu 24.04 host (the script is host-agnostic):
```bash
ssh root@<host-ip>
cd /tmp && curl -fsSL https://raw.githubusercontent.com/aberson/void_furnace/master/scripts/bootstrap-vps.sh > bootstrap-vps.sh
bash bootstrap-vps.sh
```

**What it does** (in order):
1. Sets timezone to UTC.
2. Installs base apt packages: `curl gpg ca-certificates git unzip python3.12 python3.12-venv pipx ufw unattended-upgrades sqlite3 build-essential`.
3. Configures `ufw` (`deny incoming` / `allow outgoing` / `--force enable`).
4. Enables `unattended-upgrades` (writes `/etc/apt/apt.conf.d/20auto-upgrades`).
5. Installs `gh` from GitHub's official apt repo (best-effort pin to `2.92.0-1`; falls back to latest stable if the apt cache no longer carries that version).
6. Creates the `factory` user (locked password), populates `/home/factory/.ssh/` (mode 0700), touches `authorized_keys` (mode 0600), writes `/etc/sudoers.d/factory-systemctl` (mode 0440) granting `factory` passwordless `systemctl restart/status` for `void_furnace.service` + `void_furnace.timer`.
7. Creates `/etc/void_furnace/` (root-owned, mode 0755) and `/var/lib/void_furnace/{state,telemetry,telemetry/_archive,runs,runs/_archive,lock}` (factory-owned).
8. Installs `claude` CLI 2.1.138 to `/home/factory/.local/bin/` via the official installer (best-effort `--version` pin; falls back to latest with a warning if the installer ever drops that flag).
9. Installs `uv` 0.11.12 for `factory` via `pipx install --force 'uv==0.11.12'`.
10. Prints actually-installed `claude` / `uv` / `gh` versions for operator verification.

**Does NOT** clone the `void_furnace` or `void_furnace_calc` repos — repos are private and the GitHub PAT is not on the host until [Step 0.5](#secrets) lands secrets. Cloning is owned by [`scripts/clone-repos.sh`](../scripts/clone-repos.sh).

**Does NOT** read or transform `/etc/void_furnace/secrets.env` — bootstrap runs before secrets exist on the host.

**Verification:** see [Versions in use](#versions-in-use) for the expected output of post-bootstrap version probes.

## Versions in use

Pinned at provisioning by [`scripts/bootstrap-vps.sh`](../scripts/bootstrap-vps.sh). The script's `CLAUDE_VERSION` / `UV_VERSION` / `GH_VERSION` constants are the canonical source of truth; factory authors update both the script's constants and this section in lockstep when bumping a pin.

Step 1.1 will additionally pin the Sonnet model name (`claude-sonnet-X-Y-YYYYMMDD`) once the orchestrator's subprocess runner lands.

Initial substrate values (recorded 2026-05-09 during Step 0.3 prep on WSL2):
- Ubuntu: 24.04.4 LTS (`Distributor ID: Ubuntu, Codename: noble`)
- Kernel: `6.6.87.2-microsoft-standard-WSL2`
- Python: 3.12.3
- git: 2.43.0
- gh: 2.92.0 (2026-04-28)
- pipx: 1.4.3
- sqlite3: 3.45.1
- uv: 0.11.12
- claude (Claude Code CLI): 2.1.138
- Sonnet model: *(pinned at provisioning per [master_plan.md § Stack](master_plan.md#stack); record exact `claude-sonnet-X-Y-YYYYMMDD` here when factory secrets are first wired up)*

### Token-usage extraction (Step 1.1 verification)

Verified 2026-05-09 against the pinned `claude` CLI 2.1.138. The CLI emits a single-line JSON envelope when invoked with `--output-format json`, including a `usage` block with the exact field names:

```json
{
  "type": "result",
  "result": "...",
  "usage": {
    "input_tokens": <int>,
    "output_tokens": <int>,
    "cache_read_input_tokens": <int>,
    "cache_creation_input_tokens": <int>,
    ...
  },
  ...
}
```

**Decision:** `subprocess_runner.run_role` parses this envelope on success and populates `RoleResult.token_usage` with `source="claude_json"`. On any parse failure (truncated output, kill-chain interruption, or future CLI format drift) it falls back to a word-count × 1.3 estimator and tags `source="estimated"` so the daily `usd_signal` budget gate has a non-null signal from day one. No `tiktoken` dependency was added — the CLI's own JSON output is the primary path and a 1-line estimator suffices for fallback.

**Verification command** (does not echo any secrets; the prompt is a non-secret literal):

```bash
wsl -d Ubuntu -u factory -- bash -lc 'echo "say hello briefly" | /home/factory/.local/bin/claude -p --output-format json' | jq .usage
```

## Secrets

The factory reads two long-lived credentials from `/etc/void_furnace/secrets.env` (mode 0600, root:root):

| Key | Source | Used by | Rotation |
|---|---|---|---|
| `CLAUDE_CODE_OAUTH_TOKEN` | `claude setup-token` on local Windows | `claude` subprocess invocations | 180 days proactive; immediately if revoked or 401 from CLI |
| `GH_TOKEN` | github.com/settings/personal-access-tokens (fine-grained) | `gh` CLI calls + `git` operations on private repos | 90 days (PAT expiry); rotation reminder set for day 75 |

Plus one tunable:
- `VF_DAILY_BUDGET_USD` (V1 default `10`) — runaway-loop guard against pathological tick counts. **Not** a billing constraint: void_furnace runs on subscription OAuth (KDD-11), so there is no marginal USD cost per Claude Code invocation. The orchestrator computes a synthetic `usd_signal` per role from token counts × current Anthropic rate-card values, and pauses the factory if today's UTC sum would exceed the cap. Naming retains "USD" purely for parsing convenience; the *value* is dollars-of-signal, not dollars-of-bill. See [master_plan.md § Data store](master_plan.md#data-store).

**File format** (LF line endings only — strip CR with `sed -i 's/\r$//' /etc/void_furnace/secrets.env` if a Windows editor saved CRLF):

```
CLAUDE_CODE_OAUTH_TOKEN=sk-ant-oat01-...
GH_TOKEN=github_pat_...
VF_DAILY_BUDGET_USD=10
```

**Placement:**
1. Create the file on local Windows at `C:\Users\abero\secrets.env`.
2. Install into WSL atomically with correct mode/owner:
   ```powershell
   wsl -d Ubuntu -u root -- install -m 0600 -o root -g root /mnt/c/Users/abero/secrets.env /etc/void_furnace/secrets.env
   wsl -d Ubuntu -u root -- sed -i 's/\r$//' /etc/void_furnace/secrets.env
   Remove-Item "$env:USERPROFILE\secrets.env" -Force
   ```
3. Verify shape (effect-based — never `cat` or `od` a secrets file):
   ```powershell
   wsl -d Ubuntu -u root -- stat -c "mode=%a owner=%U:%G size=%s" /etc/void_furnace/secrets.env
   wsl -d Ubuntu -u root -- file /etc/void_furnace/secrets.env
   ```
   Expected: `mode=600 owner=root:root size=~250` and `ASCII text` (without CRLF).
4. Verify functionality with `scripts/smoke-auth.sh` (claude) and `scripts/clone-repos.sh` (gh).

**`scripts/smoke-auth.sh`** uses `systemd-run -p EnvironmentFile=...` to inject the OAuth token into the `claude` subprocess without ever putting it on argv or in the wrapper's own env. This is the pattern the factory's `void_furnace.service` will also use (Step 0.6).

**`scripts/clone-repos.sh`** is the only script that sources secrets.env directly via `set -a; . file; set +a`. It must be invoked as root because the file is mode 0600. The script clones via embedded-token URLs, then immediately rewrites the saved remote URLs to remove the token.

## OAuth token bootstrap

> **Auth posture (Phase OSS).** Subscription OAuth is the **dev/test bridge**, not the autonomous/production target. The open-sourcing roadmap moves the autonomous loop to open-source/local models (no paid Anthropic API key); see the provisional open-model config at `harness/v2/models.toml`. OAuth via `CLAUDE_CODE_OAUTH_TOKEN` remains the **operative** path today (`harness/CURRENT` = `v1`, which runs on OAuth) and stays so until the open-model loop is proven end-to-end on the substrate (Phase OSS Steps 8–13). The procedure below is still required for the live factory.

`CLAUDE_CODE_OAUTH_TOKEN` is a long-lived subscription token. Generation:

1. On local Windows machine where the operator's Claude subscription is logged in:
   ```powershell
   claude setup-token
   ```
   Follow the browser flow. The CLI returns a `sk-ant-oat01-…` value.
2. **Verify** the documented command before each rotation — Anthropic may rename `setup-token` in a future CLI release. If the subcommand has moved, consult the [Claude Code CLI documentation](https://docs.claude.com/en/docs/claude-code) and update this runbook section before proceeding.
3. Place the token in `secrets.env` per the [Secrets](#secrets) procedure. Restart the service after rotation:
   ```powershell
   wsl -d Ubuntu -u root -- systemctl restart void_furnace.service
   ```
4. Validate by running `scripts/smoke-auth.sh`; a successful claude response means the token is live.

**Revocation** (after a leak or proactive 180-day rotation):
- Visit https://claude.com/oauth/authorizations and revoke the token in question.
- Generate a new one (step 1 above).
- Place + restart (steps 3-4).

**OAuth wins over API key.** If both `CLAUDE_CODE_OAUTH_TOKEN` and `ANTHROPIC_API_KEY` are set in the environment, the CLI uses OAuth. The factory does not set `ANTHROPIC_API_KEY` — leave it unset.

## Multi-model setup

Phase M adds per-provider auth surfaces alongside `CLAUDE_CODE_OAUTH_TOKEN`. Each provider routes through the existing `/etc/void_furnace/secrets.env` mechanism (mode 0600, root:root, loaded by systemd's `EnvironmentFile=`); no provider's key ever lands on argv or in a shell variable that gets logged.

The model adapters honor a strict per-provider env-var allowlist (KDD-11 OAuth-wins, generalized): each adapter reads ONLY its provider's env var. The DeepSeek adapter does not fall back to `CLAUDE_CODE_OAUTH_TOKEN` even if `DEEPSEEK_API_KEY` is unset — it raises `DeepSeekAuthError` with a clear message naming the missing var. The OpenRouter adapter behaves symmetrically with `OPENROUTER_API_KEY` and `OpenRouterAuthError`.

### DeepSeek

`DeepSeekAdapter` (Phase M Step M1) routes any role assigned to `provider="deepseek"` in `harness/<v>/models.toml` through DeepSeek's OpenAI-compatible chat-completions API. The default v1 harness uses `deepseek/deepseek-chat` as the adversarial critic alongside Claude's primary critic (per D10).

**Initial setup.** Generate a `DEEPSEEK_API_KEY` at https://platform.deepseek.com/api_keys, then merge it into `/etc/void_furnace/secrets.env`. Per [`.claude/rules/secrets-handling.md`](../.claude/rules/secrets-handling.md), never round-trip the secret through `cat`/`echo`/stdout:

```bash
# As root inside WSL (or via `wsl -d Ubuntu -u root -- bash -c '...'` from PowerShell):
sudo install -m 0600 /dev/stdin /etc/void_furnace/secrets.env <<'EOF'
CLAUDE_CODE_OAUTH_TOKEN=sk-ant-oat01-...
GH_TOKEN=github_pat_...
VF_DAILY_BUDGET_USD=10
DEEPSEEK_API_KEY=sk-...
EOF
```

The heredoc body MUST include every existing key — `install` overwrites the whole file. After install, restart the factory so the timer picks up the new env:

```powershell
wsl -d Ubuntu -u root -- systemctl restart void_furnace.timer
```

**Rotation.** Generate a new key in the DeepSeek console, revoke the old one, drop the new value into `secrets.env` the same way, restart the timer. The next tick reads the new key from the systemd `EnvironmentFile=`.

**Effect-verify.** Once M9 lands, run the cross-adapter smoke:

```bash
bash /home/factory/void_furnace/scripts/m9-adapter-smoke.sh
```

Exits 0 when DeepSeek (and every other configured adapter) returns a non-empty response and writes a fresh cost-ledger row tagged with its provider. A non-zero exit names the broken adapter; check `journalctl -u void_furnace.service` for the per-call `models.deepseek.http_error` or `models.deepseek.network_error` event.

### OpenRouter

`OpenRouterAdapter` (Phase M Step M2) routes any role assigned to `provider="openrouter"` in `harness/<v>/models.toml` through OpenRouter's OpenAI-compatible chat-completions API. OpenRouter is the catch-all aggregator for the non-Anthropic/non-DeepSeek cloud models Phase M evaluates: a single API key + adapter covers many upstream providers.

**Supported models routed through OpenRouter** (valid `model_id` strings for `models.toml`):

- `meta-llama/llama-4-maverick`
- `meta-llama/llama-4-scout`
- `moonshotai/kimi-k2`
- `zhipu-ai/glm-4.6`

Adding a new model only requires adding its provider-prefixed slug to `[models.toml]` plus an entry in `src/void_furnace/models/pricing.py`; no new adapter code.

**Initial setup.** Generate an `OPENROUTER_API_KEY` at https://openrouter.ai/keys, then merge it into `/etc/void_furnace/secrets.env`. Per [`.claude/rules/secrets-handling.md`](../.claude/rules/secrets-handling.md), never round-trip the secret through `cat`/`echo`/stdout:

```bash
# As root inside WSL (or via `wsl -d Ubuntu -u root -- bash -c '...'` from PowerShell):
sudo install -m 0600 /dev/stdin /etc/void_furnace/secrets.env <<'EOF'
CLAUDE_CODE_OAUTH_TOKEN=sk-ant-oat01-...
GH_TOKEN=github_pat_...
VF_DAILY_BUDGET_USD=10
DEEPSEEK_API_KEY=sk-...
OPENROUTER_API_KEY=sk-or-...
EOF
```

The heredoc body MUST include every existing key — `install` overwrites the whole file. After install, restart the factory so the timer picks up the new env:

```powershell
wsl -d Ubuntu -u root -- systemctl restart void_furnace.timer
```

**Rotation.** Generate a new key in the OpenRouter console, revoke the old one, drop the new value into `secrets.env` the same way, restart the timer. The next tick reads the new key from the systemd `EnvironmentFile=`.

**Effect-verify.** Once M9 lands, run the cross-adapter smoke:

```bash
bash /home/factory/void_furnace/scripts/m9-adapter-smoke.sh
```

Exits 0 when OpenRouter (and every other configured adapter) returns a non-empty response and writes a fresh cost-ledger row tagged with its provider. A non-zero exit names the broken adapter; check `journalctl -u void_furnace.service` for the per-call `models.openrouter.http_error` or `models.openrouter.invoke_failed` event.

**OpenRouter TOS note.** The adapter hardcodes `HTTP-Referer: https://github.com/aberson` and `X-Title: void_furnace` on every request — required by OpenRouter's TOS (the Referer) and recommended for usage-dashboard attribution (the title). Operators do not need to configure these; they are baked into `OpenRouterAdapter` and asserted by `tests/test_models/test_openrouter.py::test_invoke_sends_http_referer_header`.

### Adapter smoke gate (M9)

`scripts/m9-adapter-smoke.sh` (Phase M Step M9-prep) is the live-substrate smoke that every adapter must pass before Phase M is declared shippable. It invokes each of the 4 adapters (`anthropic_cli`, `deepseek`, `openrouter`, `ollama`) once with a trivial "Say hello in one word." prompt, asserts a non-empty response, and confirms a fresh `cost_ledger.jsonl` row was written tagged with the right `provider`. Per-adapter budget is 60s.

This is the gate V1's unit tests could not replace: 4 of 4 V1 substrate-only bugs survived 176 unit tests + a 4-pass code review and were caught only by hitting the live binaries (see `.claude/rules/substrate-testing.md`). The smoke runs the real claude CLI, the real DeepSeek/OpenRouter HTTPS endpoints, and the real local ollama daemon.

**Run it (PowerShell, per [`.claude/rules/substrate-invocation.md`](../.claude/rules/substrate-invocation.md)):**

```powershell
wsl -d Ubuntu -u root -- bash /home/factory/void_furnace/scripts/m9-adapter-smoke.sh
```

The script self-elevates to the `factory` user via `systemd-run --uid=factory --gid=factory -p EnvironmentFile=/etc/void_furnace/secrets.env`, mirroring `reset-target.sh`. Provider keys never traverse argv or the calling shell.

**Expected output shape** (one line per adapter + a final summary):

```
[m9-smoke] repo root: /home/factory/void_furnace
[m9-smoke] mode: LIVE
[OK] anthropic_cli (1.20s 14/3 $0.0001)
[OK] deepseek (0.85s 12/4 $0.0000)
[OK] openrouter (1.05s 11/5 $0.0001)
[OK] ollama (0.92s 8/2 $0.0000)

[m9-smoke] 4/4 adapters passed
```

**Pass criteria for Phase M sign-off:** `4/4 adapters passed` (no failures). `3/4 passed, 1 skipped` is acceptable ONLY when the operator has not yet configured the skipped provider's API key — the skipped adapter must pass before Phase M is declared shippable. Any `[FAIL]` line blocks sign-off: the summary names the failing provider; check `journalctl -u void_furnace.service` for matching `models.<provider>.http_error` / `models.<provider>.invoke_failed` / `models.<provider>.network_error` events.

**Dry-run preview** (no provider calls, no secrets needed — useful for confirming the script's invocation plan in CI or before substrate deploy):

```bash
bash scripts/m9-adapter-smoke.sh --dry-run
```

Exits 0 after printing the planned per-adapter invocations.

## Harness versioning

Phase M Step M5 introduces a filesystem-snapshotted harness layout under `harness/<version>/`. Each snapshot bundles the four role prompts (`prompts/{triage,coder,critic,retro}.md`), a per-role model assignment (`models.toml`), and a `manifest.json` carrying the version, parent, git SHA at write-time, an ISO 8601 UTC timestamp, and a `fingerprint` block (role-set hash, prompts hash, models.toml hash). A small text file `harness/CURRENT` points at the active version; iterations stamp `iteration.harness_version_id` with whatever CURRENT named at `iteration start` time.

Per-tick prompt loading (`triage.py`, `coder.py`, `retro.py`, `holdout.py` for the critic) now reads from `harness.current().prompt(role)` — the bundled `src/void_furnace/prompts/` copies remain on disk as a catastrophe safety net (loaded automatically when CURRENT is missing or names a non-existent directory). Drift between the two copies fails CI via `tests/test_harness/test_loader.py::test_v1_prompts_byte_identical_to_src_bundled_copy`.

**Inspect what's available.**

```powershell
wsl -d Ubuntu -u factory -- bash -lc 'cd /home/factory/void_furnace && uv run void_furnace harness list'
```

Output annotates each version with `(current)` if CURRENT points at it and `(pending)` if it's referenced in `lineage.json` but has no directory yet. Post-M6 the substrate ships both `v0` and `v1` directories on disk, so neither should appear as `(pending)` after a clean deploy.

**Inspect a single version.**

```powershell
wsl -d Ubuntu -u factory -- bash -lc 'cd /home/factory/void_furnace && uv run void_furnace harness show v1'
```

Prints the manifest JSON, every `[roles.<role>]` assignment with its provider + `model_id` + optional `params`, and per-prompt sha256 hashes. Use this to confirm a freshly checked-out harness is exactly what was expected (e.g., right `validator_adversarial` slot, right `coder.params.max_tokens`).

**Where things live.**

- `harness/CURRENT` — single-line pointer (`v1\n`); operator-editable via `harness checkout`.
- `harness/<version>/prompts/<role>.md` — the four role prompts.
- `harness/<version>/models.toml` — per-role provider + model_id + optional params.
- `harness/<version>/manifest.json` — version, parent, git_sha, timestamp, fingerprint, harness_origin.
- `harness/lineage.json` — DAG nodes + edges (`harness_origin` ∈ {`manual`, `backfill`, `autoresearch`}; M5/M6 ships `manual` + `backfill`).

**Fork a new harness.** When you want to try a tweaked prompt or a different model assignment without losing the active version, fork the current harness into a new directory:

```powershell
wsl -d Ubuntu -u factory -- bash -lc 'cd /home/factory/void_furnace && uv run void_furnace harness create --from v1 --improvement-title "tighter-coder-temp"'
```

`harness create` clones `harness/v1/` into the next free integer slot (`v2`, `v3`, ...), updates the new directory's `manifest.json` with `parent="v1"`, `harness_origin="manual"`, a fresh `git_sha`/`timestamp`, and a recomputed `fingerprint` block, then appends a lineage edge with `outcome="created"`. It does **not** flip `CURRENT` — that's a separate `harness checkout` once you've edited the new directory and are ready to activate it. After running `create`, edit `harness/v2/prompts/*.md` or `harness/v2/models.toml` in-place, then re-run `harness show v2` to see the updated fingerprint. The `--improvement-title` flag (default `harness-create`) records a human-readable summary on the lineage edge for future retrieval.

**Lineage outcomes: `created` vs `promoted`.** Edges in `lineage.json` carry an `outcome` field that distinguishes versions which were merely forked from versions which actually ran the factory:

- `created` — `harness create` recorded the fork; no iteration has stamped its `harness_version_id` with this version yet. Phase N's autoresearch loop ignores these when computing "what's the best harness we've actually run?" because they have no empirical track record.
- `promoted` — A `harness checkout` activated the version AND at least one iteration completed against it. The M5-shipped v0→v1 edge is `promoted` because v1 was activated as the initial CURRENT.

The `outcome` field is the authoritative read for "is this version load-bearing?" — `created` rows are candidates; `promoted` rows are graduated. M6 ships `harness create` as the way new `created` edges land; `promoted` flips are intentionally not automated (the operator owns the decision to declare a checkpoint via a manual edit or a future Phase N tool).

**Backfill pre-M6 iteration rows.** The M5 migration added the `harness_version_id` column to the `iteration` table; rows inserted before M5 read NULL there until a one-shot operator command stamps them with `"v0"` (the single-critic snapshot v0 matches what the factory was running pre-Phase-M). Run this once per substrate after M6 deploys:

```powershell
wsl -d Ubuntu -u factory -- bash -lc 'cd /home/factory/void_furnace && uv run python scripts/m6-backfill-iterations.py --dry-run'
```

Confirm the dry-run reports the expected row count (typically 2 — Gen-0 + Gen-1 iterations on the production substrate). Then run for real:

```powershell
wsl -d Ubuntu -u factory -- bash -lc 'cd /home/factory/void_furnace && uv run python scripts/m6-backfill-iterations.py'
```

Idempotent: a re-run after success matches 0 rows and exits 0 with a "no rows to update" message. Safe to run twice if you're unsure whether it's already been done. New iterations created by `void_furnace iteration start` post-M5 already populate the column at insert time, so the script never touches them.

## Harness rollback

The default `harness/v1/` uses `validator_adversarial: deepseek`, which requires `DEEPSEEK_API_KEY` in `/etc/void_furnace/secrets.env` (the env-var startup invariant fires at tick time, not at `harness list/show`). When DeepSeek is unavailable (key revoked mid-tick, upstream outage, rate-limit clamp) or any other harness version is producing bad output, roll back to a known-good version with `harness checkout`:

```powershell
wsl -d Ubuntu -u factory -- bash -lc 'cd /home/factory/void_furnace && uv run void_furnace harness checkout v0'
```

Refuses the rollback when the target version has no on-disk directory (e.g., before M6 backfills `harness/v0/`). The change takes effect on the **next tick** — per design, the loader re-reads `CURRENT` on every `harness.current()` call rather than caching across the process lifetime, so a `checkout` between ticks is enough. No `systemctl restart void_furnace.timer` required.

**Emergency fallback.** If `harness/CURRENT` is deleted or names a missing directory, the loader emits a `WARNING` to journalctl (`harness.current.fallback`) and synthesizes an in-memory single-critic all-Claude snapshot from the bundled `src/void_furnace/prompts/` copies. The factory still ticks (degraded) but `iteration.harness_version_id` is recorded as the string `fallback` — a signal in iteration history that the substrate was misconfigured.

## Harness A/B comparison

`void_furnace harness compare <vA> <vB> --seeds <list> --target-repo <repo>` runs the same seeds under two harness versions back-to-back, captures per-seed (PR merged?, cost, duration), and emits a side-by-side report at `harness/_tmp/compare-<timestamp>/report.md` plus a machine-readable `scores.jsonl`. Use it after a prompt edit or a `harness create` mint to answer "did this change actually help?" head-to-head, instead of running the factory under v1 for a week and then under v2 for a week and comparing telemetry by hand.

**Safety gate — production target is refused.** The comparison mutates factory state (it opens PRs, advances labels, writes cost rows). If `--target-repo` were aimed at the live `aberson/void_furnace_calc`, the compare loop would race the production factory's ongoing PR loop and could corrupt iteration ledger correlation. The CLI refuses to start when `--target-repo` is missing OR equals `aberson/void_furnace_calc`. Always run against a dedicated test target — typically `aberson/void_furnace_calc_test`.

**Dry-run first.** Always print the plan before spending the cost:

```powershell
wsl -d Ubuntu -u factory -- bash -lc 'cd /home/factory/void_furnace && uv run void_furnace harness compare v1 v2 --seeds 49,50 --target-repo aberson/void_furnace_calc_test --dry-run'
```

The plan lists seeds + version order + target repo. `--dry-run` does NOT spawn ticks and does NOT touch `harness/CURRENT`.

**Real run.** Once the plan looks right:

```powershell
wsl -d Ubuntu -u factory -- bash -lc 'cd /home/factory/void_furnace && uv run void_furnace harness compare v1 v2 --seeds 49,50 --target-repo aberson/void_furnace_calc_test'
```

The comparison saves the current pointer first, then for each seed: `checkout vA` → tick → `checkout vB` → tick. The saved pointer is restored from a `finally` arm so a mid-loop crash still lands you back on whichever version was active going in (no `harness checkout v1` cleanup required after a failed run).

**With judge scoring (`--benchmark`).** Add `--benchmark --judges <provider/model>` to also LLM-as-judge each tick's outcome text against a fixed rubric (see M7 for the judge module). Reuses the same `provider/model_id` spec shape as `void_furnace benchmark`. Example:

```powershell
wsl -d Ubuntu -u factory -- bash -lc 'cd /home/factory/void_furnace && uv run void_furnace harness compare v1 v2 --seeds 49 --target-repo aberson/void_furnace_calc_test --benchmark --judges anthropic_cli/claude-sonnet-4-6'
```

**Reading the report.** `report.md` has three sections:

1. **Header** — the versions, target, judges (if any), timestamp.
2. **Per-seed comparison** — one row per seed, columns for each version's `pr_merged` / `cost_usd` / `duration_s` (and `judge_mean` if `--benchmark`). A `notes` column carries any per-cell error string.
3. **Per-version aggregate** — totals across seeds (merged count, total cost, mean duration, error count).

The companion `scores.jsonl` has a `{"kind":"header",...}` line followed by one `{"kind":"row",...}` per (seed, version) pair. Phase N's autoresearch consumes this format.

**More flags.** `uv run void_furnace harness compare --help` lists all options including `--output-dir` (override the default `harness/_tmp/compare-<timestamp>/` path).

## Autoresearch operator workflow

Phase N (Step N10) automates the manual `harness create + benchmark + compare + checkout` dance from Phase M into an operator-triggered **propose → promotion-gate → DEFER queue → approve/reject** loop. The proposer (Claude Sonnet 4.6 via subscription OAuth) reads recent retros + lineage outcomes + cost ledger + the last 10 rejected proposals, drafts a candidate `harness/vM/` mutation + an `Improvement` audit record, then hands it to the promotion gate (validation → benchmark → compare → budget check) which decides PROMOTE / DEFER / REJECT. Operator-triggered only at v1; no autonomous timer fires the loop.

For the long-form architecture see [`wiki/operator-autoresearch.md`](wiki/operator-autoresearch.md). This section covers the substrate operator workflow.

### Happy path (one glance)

1. Click **Run autoresearch propose** in the operator-launcher (`:8503`).
2. Wait for the spawned PowerShell window to finish (typically 5-15 min — proposer + benchmark + compare in series).
3. Click **Autoresearch status** to see the verdict count (PROMOTE landed already, DEFER waiting, REJECT recorded).
4. If `deferred > 0`, open the operator UI Autoresearch page at `http://localhost:8502/Autoresearch`, click a row to inspect the Improvement record + benchmark deltas + compare summary + harness diff.
5. Click **Approve autoresearch proposal** (paste the ULID) OR **Reject autoresearch proposal** (paste the ULID + a short reason).

That's the whole loop. The launcher catalog "Autoresearch" category holds all six buttons.

### Decision tree

```
Run autoresearch propose
        │
        ▼
   Promotion gate
   ┌────┴────┐
   ▼         ▼         ▼
PROMOTE   DEFER     REJECT
   │         │         │
   │         │         ├── outcome=rejected lineage edge written
   │         │         └── rationale appended to harness/improvements/<id>.md
   │         │             (proposer reads this on the NEXT cycle and avoids re-proposing)
   │         │
   │         └── proposal shows in operator-ui /Autoresearch page
   │             ├── operator clicks Approve autoresearch proposal → harness/CURRENT advances
   │             └── operator clicks Reject autoresearch proposal → outcome=rejected
   │
   └── harness/CURRENT advanced to vM atomically + lineage edge written (outcome=promoted)
       Next factory tick uses the new harness (loader re-reads CURRENT every call per D12)
```

### Six launcher buttons (catalog "Autoresearch" category)

| Button title | What it does | Surfaces output to |
|---|---|---|
| **Run autoresearch propose** | One full propose → gate cycle | `harness/improvements/<id>.md` + lineage edge + Autoresearch UI page |
| **Approve autoresearch proposal** | Force-PROMOTE a DEFERRED proposal by ULID | `harness/CURRENT` + outcome=promoted lineage edge |
| **Reject autoresearch proposal** | Mark a DEFERRED proposal as rejected (operator-supplied reason) | outcome=rejected lineage edge + record Outcome appended |
| **Pause autoresearch** | Sets `autoresearch_lock` row holder=operator-paused | Subsequent propose cycles return REJECT(operator-paused) |
| **Resume autoresearch** | Clears the `autoresearch_lock` row | Cycles resume normally |
| **Autoresearch status** | Prints active/paused state + today's $ spent vs $5/day cap + deferred queue count + recent ULIDs | stdout in the spawned PowerShell window |

Reference these by the **title** column, not the catalog id slug — operators see the title in the launcher.

### Budget-pause recovery

The promotion gate enforces a $5/day hard ceiling on autoresearch spend (`daily_spent()` sums `cost_ledger.jsonl` rows where `autoresearch_iteration_id IS NOT NULL` from the last 24h, UTC). On `daily_spent + estimated_cycle_cost > 5.00`, the gate writes `autoresearch_lock(holder="operator-paused", ...)` and returns REJECT(budget-exceeded). Subsequent propose cycles see the paused holder and return REJECT(operator-paused) immediately — they do not spend.

**To recover:**

- **Wait for UTC midnight rollover** — once `daily_spent()` falls below the cap, the operator clicks **Resume autoresearch** and the next propose cycle runs.
- **Manual override** — click **Resume autoresearch** any time. This clears the lock row regardless of the daily-spend reading. Use this when you want to override the auto-pause (e.g. you know the today number is inflated by a stuck cycle), at your own budget risk.

The pause-flag and cycle-time lock share the same `autoresearch_lock` SQLite row — the `holder` column distinguishes (`"operator-paused"` vs `"autoresearch"`). Resume always clears, regardless of who set it. Factory ticks are NOT paused by the operator-paused holder — only by the cycle-time `holder="autoresearch"` lock (see [Schema § autoresearch_lock](#schema) and §6.2 of the Phase N plan).

### Rollback after a bad PROMOTE

PROMOTE atomically advances `harness/CURRENT` to the new vM. If the next factory tick produces noticeably-worse output and the operator wants to undo the promotion, use the existing harness rollback path:

```powershell
wsl -d Ubuntu -u factory -- bash -lc 'cd /home/factory/void_furnace && uv run void_furnace harness checkout <prev-version>'
```

(See [Harness rollback](#harness-rollback) for the full procedure.) The bad vM directory + the autoresearch lineage edge are preserved on disk — the rollback only updates the CURRENT pointer. The proposer reads lineage on the next cycle and treats the rolled-back edge as a signal not to re-propose the same mutation. If the rolled-back mutation is genuinely problematic, file an issue with rationale so the rejection record is durable beyond the lineage hint.

### Audit trail

- **Improvement records** — `harness/improvements/<ULID>.md`. One file per proposal regardless of verdict; the Outcome section is appended by the promotion gate after gate-check completes.
- **Lineage edges** — `harness/lineage.json`. Every PROMOTE / REJECT / DEFER appends an edge with `harness_origin="autoresearch"`, `outcome ∈ {promoted, rejected, deferred}`, and `improvement_record_path` pointing to the markdown above.
- **Cost rows** — `/var/lib/void_furnace/telemetry/cost_ledger.jsonl`. Rows from autoresearch cycles carry `autoresearch_iteration_id` (parallel to factory `iteration_id` — never both populated in the same row).
- **Autoresearch iteration ledger** — `state.db:autoresearch_iteration` table; one row per cycle with `started_at`, `ended_at`, `status`, `total_usd`.

### See also

- [Harness versioning](#harness-versioning), [Harness rollback](#harness-rollback), [Harness A/B comparison](#harness-ab-comparison) — Phase M substrate that Phase N consumes.
- [`wiki/operator-autoresearch.md`](wiki/operator-autoresearch.md) — long-form proposer cadence, judge config, holdout invariant boundaries.
- [`plans/v2-phase-n-autoresearch.md`](archive/plans/v2-phase-n-autoresearch.md) — Phase N plan + design decisions.

## Acceptable use

The factory operates Claude Code subprocesses on the operator's personal Claude subscription. To stay compliant with the [Anthropic Acceptable Use Policy](https://www.anthropic.com/legal/aup):

- **Operator account only.** The OAuth token belongs to a single operator (`aberobison@gmail.com`) and is used exclusively for that operator's own work. The factory is not a multi-tenant service.
- **Private repos only.** Both `void_furnace` (the factory) and `void_furnace_calc` (the target) are private. The factory does not process third-party code or third-party-authored issues.
- **No third-party code.** Phase 2's calculator product is operator-authored from a clean spec; no external code, libraries beyond the public ecosystem (Streamlit, pytest, etc.), or imported repositories are consumed by the factory's coder subprocess.
- **No public issue intake.** V1 issues are filed by the operator only. Public intake is deferred to V2 with abuse-mitigation infrastructure (rate-limiting, allowlist authors, etc.).
- **Quarterly review.** Reviewed alongside PAT rotation (every 90 days). If the policy changes or the factory's surface expands (e.g., V2 adds parallel workers or self-improvement), this section is re-validated before the change merges.

## Upgrade

[`scripts/deploy.sh`](../scripts/deploy.sh) is the canonical upgrade path. It runs as `factory` and: `git pull --ff-only` → `uv sync` → `sudo /bin/systemctl restart void_furnace.service` (permitted by the sudoers entry from [WSL2 setup](#wsl2-setup-v1-substrate) step 6) → `exec uv run void_furnace doctor`. The script's exit code IS doctor's exit code, so a failed deploy is visible to the operator and to cron.

**Auth model.** `git pull --ff-only` against the private repo needs `GH_TOKEN` in env (the factory's clone uses plain HTTPS URLs; `GH_TOKEN` is read by the credential helper at `/usr/local/bin/vf-git-credential-helper` installed by `bootstrap-vps.sh` step 9). When invoked as root, `deploy.sh` self-elevates via `systemd-run --uid=factory --gid=factory -p EnvironmentFile=/etc/void_furnace/secrets.env --pty --wait -- bash -l "$0"` and re-runs as factory with the token in env. When invoked as factory directly (e.g. by an external systemd-run wrapper), it requires `GH_TOKEN` already in env and exits with a clear error otherwise.

**Pre-deploy** — review the diff before pulling:
```bash
gh pr view <pr-number>          # for a merged PR
git -C ~/void_furnace log master..HEAD  # if upgrading from a feature branch
```

**Run** (from Windows; root self-elevates to factory):
```powershell
wsl -d Ubuntu -u root -- bash /home/factory/void_furnace/scripts/deploy.sh
```

Or from inside WSL as root:
```bash
bash /home/factory/void_furnace/scripts/deploy.sh
```

**Verify post-deploy:** the script's last line is `uv run void_furnace doctor` — non-zero exit signals a failure and is visible in the wsl invocation's exit code. To watch ongoing ticks:
```bash
journalctl -u void_furnace.service -f   # next tick (within 10 min) should exit 0
```

**Rollback** (if a deploy regresses behavior):
```powershell
wsl -d Ubuntu -u root -- bash -c "cd /home/factory/void_furnace && git reset --hard <previous-sha>"
wsl -d Ubuntu -u root -- bash /home/factory/void_furnace/scripts/deploy.sh
```

## Log rotation

[`scripts/rotate-logs.sh`](../scripts/rotate-logs.sh) runs as `factory` and performs three actions, all idempotent:
1. **Archive runs** — gzip-tars `/var/lib/void_furnace/runs/<id>/` directories older than 30 days into `/var/lib/void_furnace/runs/_archive/<YYYY-MM>/<id>.tar.gz`, then deletes the source.
2. **Prune old archives** — deletes any `runs/_archive/**/*.tar.gz` older than 180 days.
3. **Truncate JSONLs** — if `cost_ledger.jsonl` or `ticks.jsonl` exceeds 10 MB, gzips the full file into `telemetry/_archive/<base>-<YYYY-MM-DD>.jsonl.gz` and truncates the live file in place (`: > file` preserves the inode so an open writer fd is unaffected).

**Cron** — installed once by root; runs daily at 02:00 UTC:
```bash
sudo tee /etc/cron.d/void_furnace > /dev/null <<'EOF'
# void_furnace daily rotation + backup, runs at 02:00 UTC.
# Restart cron after editing: sudo systemctl restart cron.
0 2 * * * factory /home/factory/void_furnace/scripts/rotate-logs.sh >> /var/lib/void_furnace/telemetry/cron.log 2>&1
5 2 * * * factory /home/factory/void_furnace/scripts/backup-state.sh >> /var/lib/void_furnace/telemetry/cron.log 2>&1
EOF
sudo systemctl restart cron
```

The 5th cron field (`factory`) runs each script as the factory user — both scripts are designed to operate without sudo.

**Manual invocation** (e.g., to force rotation before debugging a large JSONL):
```bash
bash ~/void_furnace/scripts/rotate-logs.sh
```

**Output** is appended to `/var/lib/void_furnace/telemetry/cron.log`.

## State backup

[`scripts/backup-state.sh`](../scripts/backup-state.sh) snapshots `/var/lib/void_furnace/state/state.db` via the canonical online-backup idiom:
```bash
sqlite3 state.db ".backup state.db.bak.<YYYYMMDD>"
```
This is safe while the orchestrator holds WAL connections — SQLite's `.backup` API takes a consistent snapshot without blocking writers.

The script keeps the **last 7** snapshots (sorted by date-stamped name; older ones pruned). It is cron-driven at 02:05 UTC — five minutes after `rotate-logs.sh` so they don't contend on disk I/O. See the cron snippet under [Log rotation](#log-rotation).

If `state.db` does not yet exist (factory not initialized), the script logs a skip message and exits 0.

**Restoration** — always stop the service + timer first to prevent concurrent writes:
```bash
sudo systemctl stop void_furnace.timer
sudo systemctl stop void_furnace.service
cd /var/lib/void_furnace/state
# Option A (preferred — uses sqlite3's .restore API which validates the source):
sqlite3 state.db ".restore 'state.db.bak.<YYYYMMDD>'"
# Option B (simpler — file copy; service must be stopped):
cp state.db.bak.<YYYYMMDD> state.db
# Re-enable:
sudo systemctl start void_furnace.timer
```

Verify the restored DB before re-enabling:
```bash
sqlite3 /var/lib/void_furnace/state/state.db "PRAGMA integrity_check;"
# Expected: "ok"
```

## Schema

The factory's mutable state lives in `/var/lib/void_furnace/state/state.db`. The current tables (after Phase 1.5 H2) are:

| Table | Owner | Purpose |
|---|---|---|
| `per_target_lock` | `state.acquire_target_lock` / `release_target_lock` | Per-issue exclusion across overlapping ticks. Self-cleaning on `acquire` (expired rows DELETEd inside the same IMMEDIATE transaction). |
| `fix_attempts` | `state.increment_fix_attempts` | Coder retry counter; recovery sweep case 3 escalates to `factory:needs-human` once `count >= 2`. |
| `role_attempts` | `state.increment_role_attempts` | **New in Phase 1.5 H2.** Per-role attempt counter for triage / validator (and coder fallback for case-6 staleness check). Composite PK `(issue_number, role)`; recovery sweep case 5 escalates to `factory:needs-human` once a triage / validator row hits `count >= 2`. |
| `iteration` | `state.iteration_start` / `iteration_end` | Iteration ledger; one row per Phase 2.1 / 3.2a / 3.3 reset. V2 Phase A Step 2 added four nullable columns: `factory_version`, `target_version`, `governance_sha`, `parent_iteration_id`. |
| `iteration_aggregates` | `IterationsLedger.record_start` / `record_end` | V2 Phase A Step 2. Per-iteration metrics materialized view (16 cols); canonical source is `iterations.jsonl`. Rebuild via `IterationsLedger.rebuild_sqlite_from_jsonl()`. |
| `iteration_score` | (schema only; populated by Step 5 analyzer) | V2 Phase A Step 2 (schema); HI-compliance breakdown + gate-pass record. Empty until Step 5 ships. |

**V2 Phase A Step 2 migration note.** `state.__init__` runs an additive `ALTER TABLE iteration ADD COLUMN ...` per missing column on the four new columns (PRAGMA `table_info` driven). The two new tables (`iteration_aggregates`, `iteration_score`) and the `idx_iteration_aggregates_computed_at` index are `CREATE ... IF NOT EXISTS` in `_SCHEMA`. Pre-existing iteration rows materialize the new columns as NULL on read. The migration is idempotent.

**Phase 1.5 H2 migration note (operator-facing).** Step H2 actively drops the legacy `tick_singleton` table on next factory start — `state._init_schema()` runs `DROP TABLE IF EXISTS tick_singleton` unconditionally at every connection open, so an operator with a long-lived `state.db` does not need to take any manual action. The lockfile at `/var/lib/void_furnace/lock/tick.lock` remains the sole tick-overlap guard; the `tick_singleton` row was never written by any code path and the table's presence in earlier schema docs was an anachronism.

After V2 Phase A Step 2 deploys, verify the schema once with:

```bash
sqlite3 /var/lib/void_furnace/state/state.db ".tables"
# Expected: fix_attempts  iteration  iteration_aggregates  iteration_score
#           per_target_lock  role_attempts
# (tick_singleton absent)

# Confirm the four new iteration columns are present:
sqlite3 /var/lib/void_furnace/state/state.db "PRAGMA table_info(iteration);"
# Expected to include: factory_version, target_version, governance_sha,
# parent_iteration_id (all nullable).
```

**Iteration start: implicit governance capture (V2 Phase A Step 2).** `void_furnace iteration start <issue_nums...>` now reads three values automatically — there are no new CLI flags. `factory_version` is `git -C <repo_root> rev-parse HEAD` against the factory clone; `target_version` is `gh api repos/<target_repo>/commits/HEAD --jq .sha`; `governance_sha` is the first 12 hex chars of `sha256(MISSION.md || FACTORY_RULES.md || CLAUDE.md)`, each fetched as base64 via `gh api repos/<target_repo>/contents/<path> --jq .content` and decoded before concatenation in fixed order. Any of the three may fail (no network, gh auth missing, repo offline); the failed field is persisted as NULL with a WARNING in the journal, and iteration creation proceeds. There is no operator-facing flag to bypass this — if you need an offline iteration, just expect NULL values in the new columns.

The `role_attempts` table is populated lazily — it stays empty until the first triage or validator subprocess fails or returns garbled output for an issue. A healthy steady state may show zero rows; that is not a problem.

## Operator UI (Streamlit, Phase 1.7)

The operator UI is a Streamlit app deployed as `void_furnace_ui.service` on the WSL2 substrate. It binds to `127.0.0.1:8502`; Windows reaches it via WSL2's automatic port-forwarding (open `http://localhost:8502` in any browser on the host).

Four pages: **Submit** (file a new issue against `void_furnace_calc`), **Flow** (live stage-view + transcript tail for in-flight runs), **Retro** (launch a retrospective on a finished run), **Health** (timer state, heartbeat age, red flags). `scripts/install-systemd.sh` installs the unit but does NOT auto-enable it — the operator decides when to start it.

- **First-time start:**
  ```powershell
  wsl -d Ubuntu -u root -- systemctl enable --now void_furnace_ui.service
  ```

- **Restart after code change** (the unit's `--server.fileWatcherType none` flag disables Streamlit's dev auto-reload):
  ```powershell
  wsl -d Ubuntu -u root -- systemctl restart void_furnace_ui.service
  ```

- **Reach from Windows host:** open `http://localhost:8502` in any browser.

- **Logs:**
  ```powershell
  wsl -d Ubuntu -u root -- journalctl -fu void_furnace_ui.service
  ```

- **Stop:**
  ```powershell
  wsl -d Ubuntu -u root -- systemctl disable --now void_furnace_ui.service
  ```

- **What works when the factory is paused:** all four pages remain functional when `void_furnace.timer` is disabled or `factory:paused` is set on the target repo. The Health page surfaces "factory timer: INACTIVE" prominently when the timer is off. **Submit still files issues** against `void_furnace_calc` even when the factory is paused — they sit in `factory:triaging` until the timer re-enables. This is the explicit design intent (issue #32: WSL idle-shutdown keeps the timer off most of the time on V1).

- **Falling back to the bash dashboard:** [`scripts/_dashboard.sh`](../scripts/_dashboard.sh) is unaffected by the UI and remains the headless / SSH inspection path. When the UI service is active, the dashboard emits a one-line "Streamlit UI: http://localhost:8502" footer for discoverability.

## WSL keep-alive (issue #32 mitigation)

What this enables: the WSL distro stays up 24/7 so `void_furnace.timer` fires unattended (issue #32 mitigation). WSL 2.6.3 + Win11 26200 ignores `.wslconfig vmIdleTimeout=-1`; without this keep-alive the host's WSL service powers off the distro 30-60s after the last foreground `wsl.exe` session, taking any mid-tick `void_furnace.service` down with it.

The mitigation is **Windows-side only** — the substrate (WSL2) does not change. [`scripts/wsl-keepalive.ps1`](../scripts/wsl-keepalive.ps1) holds the distro open by spawning a `wsl.exe -d Ubuntu -- sleep infinity` child process and blocking on it. [`scripts/wsl-keepalive-task.xml`](../scripts/wsl-keepalive-task.xml) is the Task Scheduler import that runs the script at boot as SYSTEM with restart-on-failure.

- **Install:**
  ```powershell
  # From the repo root. Replaces __SCRIPT_PATH__ in the XML with the
  # absolute path to scripts/wsl-keepalive.ps1 on this host, then
  # imports the task as VoidFurnaceKeepAlive.
  (Get-Content scripts/wsl-keepalive-task.xml) -replace '__SCRIPT_PATH__', "$PWD\scripts\wsl-keepalive.ps1" | Set-Content $env:TEMP\wsl-keepalive-task.xml
  schtasks /create /xml $env:TEMP\wsl-keepalive-task.xml /tn VoidFurnaceKeepAlive
  ```

- **Start immediately** (the task is registered for boot; start once now so you don't have to reboot):
  ```powershell
  schtasks /run /tn VoidFurnaceKeepAlive
  ```

- **Verify:**
  ```powershell
  schtasks /query /tn VoidFurnaceKeepAlive
  # Then close all wsl.exe windows and wait 5 minutes. The distro must
  # still respond immediately on the next invocation:
  wsl -d Ubuntu -- echo alive
  # Logs:
  Get-Content $env:LOCALAPPDATA\void_furnace\wsl-keepalive.log -Tail 20
  ```

- **Uninstall:**
  ```powershell
  schtasks /delete /tn VoidFurnaceKeepAlive /f
  ```

- **Note on battery:** the XML sets `DisallowStartIfOnBatteries=false` + `StopIfGoingOnBatteries=false` so the keep-alive runs on a dev workstation regardless of power state. Laptops on battery will see slightly higher idle drain (WSL stays warm). If that matters, flip both back to `true` in the XML before import.

- **Note on the R8b operator install step:** R8a (this section) ships the scripts; R8b is the one-time operator install (`schtasks /create ...` above) on each Windows host that runs the factory unattended. Once R8a is in master and the operator has run R8b, issue #32 is mitigated for that workstation.

## A1: native-Windows inference (Phase CV Step 12)

What this enables: inference moves **off WSL2 onto native Windows** for reliability — no VM-recycle model reload, no from-source CUDA build, no 12 GB-vmmem contention. The factory itself stays in WSL2 (keep the R8a keep-alive installed); only inference moves. This is **Windows-side only** — the substrate (WSL2) does not change, and the WSL `llama-swap` keeps serving until the endpoint flip below.

The kit lives at [`scripts/llama_server/windows/`](../scripts/llama_server/windows/) — `install-verify.ps1` + the `llama-swap-windows.yaml` config template + the `llama-swap-task.xml` boot task. See its [`README.md`](../scripts/llama_server/windows/README.md) for the Config B param table and the WSL2→Windows networking details.

- **Preview the plan first** (dry-run — no side effects, no GPU/network, prints every action + download URLs + the tool_calls probe body):
  ```powershell
  scripts\llama_server\windows\install-verify.ps1
  ```

- **Install + register + verify** (elevated PowerShell on the Windows host; downloads the PINNED llama.cpp Windows CUDA release, installs `llama-swap`, renders the config, registers the boot task, starts it, and runs the `/props` + `--jinja` tool_calls gate). Copy the GGUF to a **local NTFS** drive first — never serve it from `\\wsl$`:
  ```powershell
  scripts\llama_server\windows\install-verify.ps1 -Execute -GgufPath 'C:\void_furnace\models\Qwen3-Coder-30B-A3B-Instruct-UD-Q3_K_XL.gguf'
  ```

- **Flip the factory endpoint** (only after the verify gate is GREEN): in the DEPLOYED `harness/v5/models.toml`, uncomment + set the `endpoint =` param on each role (the A1 block in that file) to the Windows host IP as seen from WSL. Under default WSL2 NAT that IP is the WSL default gateway:
  ```powershell
  wsl -d Ubuntu -- bash -lc "ip route show default | awk '{print \$3}'"
  ```
  Under WSL2 mirrored networking use `127.0.0.1`. The adapter's `_resolve_endpoint` reads `endpoint` first, so the next tick routes to the Windows server.

- **Firewall prerequisite (WSL2 NAT):** under default NAT, reaching the Windows-native server from the WSL guest commonly ALSO needs an inbound Windows Defender Firewall allow rule for TCP 8080 on the vEthernet (WSL) interface — even with `--listen 0.0.0.0:8080` — and it is the most common connection-refused/timeout cause for the crossing. Add it once (elevated PowerShell) before flipping:
  ```powershell
  New-NetFirewallRule -DisplayName 'void_furnace llama-swap' -Direction Inbound -Action Allow -Protocol TCP -LocalPort 8080
  ```

- **Stop the WSL llama-swap** (inference now served on Windows):
  ```powershell
  wsl -d Ubuntu -u root -- bash -lc "systemctl disable --now llama-swap.service"
  ```

- **Verify one tick** resolves `provider=llamacpp` against the Windows endpoint with structured `tool_calls` (journal shows the role→provider line + the tool-call round-trip). Re-run just the gate any time with:
  ```powershell
  scripts\llama_server\windows\install-verify.ps1 -Execute -VerifyOnly
  ```

- **Rollback:** re-comment the `endpoint =` lines in `harness/v5/models.toml` (back to the `127.0.0.1:8080` WSL default) and `systemctl enable --now llama-swap.service` in WSL.

- **Step 12 done-when:** verify script green; one tick's journal shows the Windows endpoint + `tool_calls` structured (not text-leaked); WSL `llama-swap` disabled. Do not run this migration while a soak is active.

## Ollama setup (R5 / R6 retro role)

What this enables: the R6 retro role uses a local Ollama-hosted model so post-iteration retrospectives run at zero marginal cost (no Claude subscription credit burn). The R5 invocation pattern (`subprocess_runner.run_role_local`) mirrors the existing `run_role` Claude variant; R6 plugs the retro workflow into it.

Ollama is an **external binary** (like `gh` and `claude`); we do NOT add it as a Python dependency.

- **Install on the WSL2 substrate** (the path the factory takes in production):
  ```powershell
  wsl -d Ubuntu -u root -- bash -c "curl -fsSL https://ollama.com/install.sh | sh"
  ```

- **Install on the Windows host** (only needed if you run the retro role outside the substrate):
  ```powershell
  winget install Ollama.Ollama
  ```

- **Pull the default model** (llama3.1:8b — small enough to run on most laptops, capable enough for retro summaries):
  ```powershell
  wsl -d Ubuntu -u factory -- ollama pull llama3.1:8b
  ```

- **Verify:** `ollama list` should show `llama3.1:8b` in the output:
  ```powershell
  wsl -d Ubuntu -u factory -- ollama list
  ```

- **Tolerance for missing install:** R6 (retro role) tolerates a missing Ollama binary or a missing model — `subprocess_runner.run_role_local` raises `LocalModelUnavailable`, and the retro workflow catches it and writes `retro_skipped.md` to the iteration's artifacts instead of crashing iteration teardown. If you want full retro coverage, install Ollama. If not, the rest of the factory works without it; you just lose the post-iteration retro artifact.

- **Override the default model (D7 emergency override):** the operator can set `VF_OVERRIDE_RETRO_MODEL=<provider>:<model_id>` (e.g. `anthropic_cli:claude-sonnet-4-6`) to swap the retro role's provider+model for the duration of the env var. A bare `VF_OVERRIDE_RETRO_MODEL=<model_id>` (no colon) is interpreted as an alternate Ollama model on the same `ollama` provider. The override is logged loudly per `journalctl` so the swap is visible. Phase M Step M3 (2026-05-27) renamed this from the legacy `VOID_FURNACE_RETRO_MODEL` env var to fit the `VF_OVERRIDE_<ROLE>_MODEL` convention across all roles; the old name is no longer read.

## Troubleshooting

The eight failure modes V1 may exhibit, with diagnostic and recovery steps for each. All commands assume `wsl -d Ubuntu -u <user> --` prefix from Windows; omit it when already inside WSL.

### 1. Tick fires but noops

- **Symptom:** `journalctl -u void_furnace.service` shows the service exiting 0 but `ticks.jsonl` rows record `decision=noop` for every recent tick.
- **Cause:** no `factory:triaging` issues queued, `factory:paused` repo label set, daily budget exceeded, or per-target lock contention.
- **Diagnostic:**
  ```bash
  uv run void_furnace status
  journalctl -u void_furnace.service -e
  gh issue list --repo aberson/void_furnace_calc --label factory:triaging
  gh repo view aberson/void_furnace_calc --json labels
  ```
- **Recovery:** if `factory:paused` is set, investigate why (likely budget cap), clear the label after fixing root cause. If the queue is genuinely empty, this is normal — file new operator issues.

### 2. Validator hangs

- **Symptom:** PR labeled `factory:needs-review` for 30+ min with no validator comment posted.
- **Cause:** `claude` subprocess hung in the validator role, or CI checks are still pending and the validator is waiting.
- **Diagnostic:**
  ```bash
  journalctl -u void_furnace.service | grep -i validator | tail -50
  gh pr checks <pr-number>
  ps -ef | grep claude
  ```
- **Recovery:** if a `claude` process is wedged, `kill -9 <pid>` it; the next tick's recovery sweep will release the per-target lock and the validator will re-run on the same PR head SHA (verdict comment is idempotent on SHA).

### 3. PR opened with no validator comment after 30 min

- **Symptom:** `factory:needs-review` PR present, no `factory:approved` or `factory:needs-fix` comment, no validator log lines for that PR.
- **Cause:** validator role was skipped (lock contention, budget pause, or label race).
- **Recovery:** trigger a re-validation by removing and re-adding the label, or wait for the next tick (validator de-duplicates on PR head SHA, so a second run is safe):
  ```bash
  gh pr edit <pr-number> --remove-label factory:needs-review
  gh pr edit <pr-number> --add-label factory:needs-review
  ```

### 4. `CLAUDE_CODE_OAUTH_TOKEN` rejected (401 from `claude` subprocess)

- **Symptom:** `journalctl -u void_furnace.service` shows `claude` exiting non-zero with a 401 / "Invalid OAuth token" message.
- **Diagnostic:**
  ```bash
  uv run void_furnace doctor   # surfaces auth status without leaking the token
  ```
- **Recovery:** rotate per the [OAuth token bootstrap](#oauth-token-bootstrap) procedure — generate a new token via `claude setup-token` on local Windows, install via the [Secrets](#secrets) procedure, then:
  ```powershell
  wsl -d Ubuntu -u root -- systemctl restart void_furnace.service
  ```

### 5. PAT permissions error (403 / 422 from `gh`)

- **Symptom:** orchestrator log shows `gh` calls failing with 403 / 422 against `aberson/void_furnace` or `aberson/void_furnace_calc`.
- **Diagnostic** — verify token scope without exposing it to argv or shell history (mirrors `smoke-auth.sh`'s pattern):
  ```bash
  wsl -d Ubuntu -u root -- systemd-run --quiet --wait --pipe \
    --uid=factory --gid=factory \
    -p EnvironmentFile=/etc/void_furnace/secrets.env \
    -- gh auth status
  wsl -d Ubuntu -u root -- systemd-run --quiet --wait --pipe \
    --uid=factory --gid=factory \
    -p EnvironmentFile=/etc/void_furnace/secrets.env \
    -- gh repo view aberson/void_furnace_calc --json viewerPermission
  ```
  The token never appears on argv, in this script's env, or in the test process's parent env — `systemd-run` reads it from the EnvironmentFile as root and drops it into the child's env only.
- **Recovery:** regenerate a fine-grained PAT covering BOTH `void_furnace` (factory self-pull) and `void_furnace_calc` (target writes) with the four required permissions (Contents RW, Pull requests RW, Issues RW, Metadata R); replace via the [Secrets](#secrets) install procedure; restart the service.

### 6. Subprocess SIGKILL escalation (`SubprocessUnkillable`)

- **Symptom:** `journalctl` shows `SubprocessUnkillable` raised; the offending issue is labeled `factory:needs-human`; orchestrator exited 0.
- **Cause:** a `claude` subprocess survived SIGTERM + SIGKILL (rare; usually a kernel-level wedge).
- **Diagnostic:**
  ```bash
  ps -ef | grep claude
  ```
- **Recovery:**
  ```bash
  # If an orphan claude process exists, force-kill it:
  sudo kill -9 <pid>
  # Clean up the failed run's working directory:
  sudo rm -rf /var/lib/void_furnace/runs/<run_id>
  # Reset the issue's labels to retry:
  gh issue edit <num> --remove-label factory:needs-human --add-label factory:accepted
  ```

### 7. Stale lock recovery

- **Symptom:** `per_target_lock` row for an issue persists past its `expires_at`, blocking new role acquisitions on that issue.
- **Cause:** a tick crashed before releasing the lock; normally cleaned up by the recovery sweep at the start of every tick (`acquire_target_lock` deletes any expired row for the same `issue_number`).
- **Diagnostic:**
  ```bash
  sqlite3 /var/lib/void_furnace/state/state.db \
    "SELECT issue_number, role, acquired_at, expires_at FROM per_target_lock;"
  ```
- **Manual override** (only if the recovery sweep is somehow not firing):
  ```bash
  sqlite3 /var/lib/void_furnace/state/state.db "DELETE FROM per_target_lock;"
  sudo systemctl restart void_furnace.service
  ```

### 8. SQLite corruption recovery

- **Symptom:** orchestrator crashes inside the SQLite layer (e.g., `database disk image is malformed`).
- **Diagnostic:**
  ```bash
  sqlite3 /var/lib/void_furnace/state/state.db "PRAGMA integrity_check;"
  ```
- **Recovery:** stop the timer + service, restore from the latest snapshot under `/var/lib/void_furnace/state/state.db.bak.YYYYMMDD`, verify integrity, restart:
  ```bash
  sudo systemctl stop void_furnace.timer
  sudo systemctl stop void_furnace.service
  cd /var/lib/void_furnace/state
  ls -1 state.db.bak.* | sort | tail -1   # latest snapshot
  cp state.db.bak.<YYYYMMDD> state.db
  sqlite3 state.db "PRAGMA integrity_check;"   # expect "ok"
  sudo systemctl start void_furnace.timer
  ```

## Target reset

`scripts/reset-target.sh` brings `void_furnace_calc` back to its seed state for
a clean iteration-2 run. Idempotent.

**Run from the factory repo as factory user:**

For V1 (WSL2):

```powershell
wsl -d Ubuntu -u factory -- bash -c "cd ~/void_furnace && bash scripts/reset-target.sh --dry-run"
# Review the planned actions, then run for real:
wsl -d Ubuntu -u factory -- bash -c "cd ~/void_furnace && bash scripts/reset-target.sh"
```

**What it does:**

1. Closes ALL open PRs and issues on the target repo (best-effort; failures on individual items are logged and skipped, not fatal).
2. Force-pushes `master` to the seed commit (`1d12f47`, recorded in script header — preserved on remote branch `iter-2-seed`). The script aborts before the force-push if the seed commit is not present in the target repo. (Initial Step 0.2 value `7291d61` was updated to `1d12f47` on 2026-05-15 to include retro target edits 1+2 + pre-build sharpenings; the new seed is "scaffold + governance, no factory-built code".)
3. Re-runs `scripts/seed-labels.sh` from the seed-state target clone (9 labels, idempotent via `gh label create -f`). Skipped with a warning if the script is not present at the seed commit.
4. Re-files the 4 seed issues from `seed-issues/<NN>-<name>.md` in the factory repo. Skipped with a log line if `seed-issues/` doesn't yet exist.

**Idempotency:**

- Closing already-closed PRs/issues is a no-op.
- Force-push to the seed commit twice yields the same final state.
- `gh label create -f` is idempotent.
- Issue creation is title-deduplicated via `gh issue list --search "in:title ..."` against `--state all`, so re-runs do not produce duplicates.

**`--dry-run` mode:** prints every planned mutation without executing it (no PR/issue close, no force-push, no label create, no issue create). The clone of the target repo and reads of `seed-issues/*.md` still happen so the planned actions can be enumerated. Use this BEFORE the real run.

**Optional target override:**

```bash
bash scripts/reset-target.sh aberson/some-other-fork
# or
VF_TARGET_REPO=aberson/some-other-fork bash scripts/reset-target.sh
```

**Auth:** the script requires `gh` authenticated as factory. Under systemd this comes from `GH_TOKEN` in `/etc/void_furnace/secrets.env` via `EnvironmentFile=`; for interactive use, `gh auth login` once as factory. The PAT scope must include both `void_furnace` and `void_furnace_calc` (see [§ Secrets](#secrets)).

**When to run:** before iteration 2 (Step 3.2a in the master plan). After running, the operator opens iteration 2 via `void_furnace iteration start ...`.

## Benchmarking

The `void_furnace benchmark` CLI (Phase M Step M7) runs a frozen-suite comparison across N models on a single role, scores each response via M-judge averaging, and writes both a human-readable markdown report and a machine-readable JSONL stream for downstream consumption.

### Usage

```bash
uv run void_furnace benchmark \
  --role triage \
  --models anthropic_cli/claude-sonnet-4-6,deepseek/deepseek-chat \
  --judges anthropic_cli/claude-sonnet-4-6 \
  --suite harness/benchmarks/triage.yaml
```

Required flags:

- `--role`: one of `triage`, `coder`, `validator`, `validator_primary`, `validator_adversarial`, `retro`, `replay`. Picks which harness prompt template to use as the framing for every benchmark entry.
- `--models`: comma-separated list of `provider/model_id` pairs to compare. Each is invoked once per suite entry. Example: `anthropic_cli/claude-sonnet-4-6,deepseek/deepseek-chat,openrouter/meta-llama/llama-4-scout`.
- `--judges`: comma-separated list of `provider/model_id` pairs to use as LLM-as-judge graders. Per [D8](archive/plans/v2-phase-m-multi-model.md#7-design-decisions) the same prompt template goes to every judge; per-judge bias is mitigated by N-judge averaging.
- `--suite`: path to a YAML file (one of the `harness/benchmarks/<role>.yaml` files, or a custom path) describing the entries to run.

Optional flag:

- `--output-dir`: where to write `report.md` + `scores.jsonl`. Default is `harness/_tmp/benchmark-<timestamp>/`, which is gitignored.

### Suite format

Each suite file is a YAML list of entries (or a mapping with an `entries` list). Each entry has:

```yaml
- id: triage-real-001
  source: void_furnace_calc#20             # optional provenance pointer
  prompt_substitutions:                    # passed into the role prompt
    issue_body: |
      <full real issue body>
    mission_md: <abbreviated MISSION.md fixture>
  expected_outcome: ACCEPT                  # optional human reference
  judge_rubric: |
    Score 10 if the triage verdict matches expected_outcome AND the
    rationale references the specific MISSION clause that justifies
    the decision. Score 5 if verdict matches but rationale is generic.
    Score 0 if verdict mismatches.
```

`id` and `judge_rubric` are required; the runner refuses to start if either is missing on any entry. Other fields are passed through to the runner unmodified.

Substitution syntax is `{{key}}` — keys in `prompt_substitutions` are interpolated into the harness prompt template before the model sees it.

### Output

The output directory (default `harness/_tmp/benchmark-<timestamp>/`) contains:

- `report.md`: human markdown with three sections — header table (role, suite, timestamp, models, judges), per-prompt rows (prompt_id × model × per-judge scores × mean × cost × latency × error), and per-model aggregate (mean score, total cost, mean latency, error count).
- `scores.jsonl`: newline-delimited JSON consumed by Phase N's autoresearch. First line is a `{"kind": "header", ...}` envelope; subsequent lines are `{"kind": "row", ...}` records carrying the full per-cell data including the model's response. Each line is self-describing — readers can stream the file without holding a parent record in memory.

The CLI also prints a one-line summary on stdout:

```
benchmark complete: <n> prompts x <m> models = <k> calls, mean score <X.XX>, total cost $<Y.YYYY>, output at <path>
```

### Cost

5 roles × 10 entries × 4 candidate models × 3 judges = 600 LLM calls per full sweep — roughly $5-$15 depending on which models are included (Llama 4 Scout is cheapest; Opus + Kimi K2 are dearest). Single-role single-judge sweeps for iteration work cost cents.

### Secrets

The CLI hits real provider APIs in production; each provider's env var must be set in `/etc/void_furnace/secrets.env`:

- `anthropic_cli` — `CLAUDE_CODE_OAUTH_TOKEN`
- `deepseek` — `DEEPSEEK_API_KEY`
- `openrouter` — `OPENROUTER_API_KEY`
- `ollama` — none (local runtime)

If a provider's secret is missing, the corresponding rows surface as `error` rows in the report; the sweep continues so partial results are still actionable.

### Tests

No real LLM call ever happens in CI — tests inject stub `ModelClient` instances via `model_client_factory` / `judge_client_factory` kwargs on `benchmark.run()` and `benchmark.cli.run_from_args()`. See `tests/test_benchmark/` for the stub pattern.

### Frozen seed-issue suites

M8 ships frozen seed-issue suites under `harness/benchmarks/<role>.yaml` (one each for `triage`, `coder`, `validator`, `retro`, `replay`). Each holds 10 entries (8 real-history-derived + 2 synthetic edge cases including prompt-injection and MISSION-contradicting requests). Use these as the default `--suite` for cross-version benchmarks unless an experiment needs a narrower suite. Refresh cadence is operator-driven (quarterly is the loose target) — ad-hoc edits invalidate cross-version comparability.

