# Native-Windows inference kit (Phase CV Step 12, A1 migration)

Moves void_furnace inference **off WSL2 onto native Windows**. The factory
itself stays in WSL2 — only inference moves. A1's value is **reliability**, not
RAM: no VM-recycle model reload, no from-source CUDA build (Windows now ships
PREBUILT CUDA binaries), and no 12 GB-vmmem contention.

This directory holds the artifacts the operator EXECUTES in Step 12. It does
**not** change the live WSL inference path — the WSL `llama-swap` keeps serving
`127.0.0.1:8080` until the operator flips the harness `endpoint=` params in
Step 12.

## Files

| File | Role |
|---|---|
| `install-verify.ps1` | Install + verify script. Downloads the pinned llama.cpp Windows CUDA release, installs `llama-swap`, renders the config, registers the boot task, and runs the `/props` + `--jinja` tool_calls verification gate. **Default-safe: dry-run unless `-Execute`.** |
| `llama-swap-windows.yaml` | llama-swap config **template** mirroring `topology-config-b.toml` (Config B) for the native `llama-server.exe`. Placeholders `__LLAMA_SERVER_EXE__` / `__GGUF_PATH__` are substituted by the script. |
| `llama-swap-task.xml` | Task Scheduler import: starts `llama-swap` at **boot, run-whether-logged-on** (SYSTEM), so inference is up before the WSL factory ticks. |

## Config B params (mirrored from `topology-config-b.toml`)

Single model `coder-30b` (`Qwen3-Coder-30B-A3B-Instruct-UD-Q3_K_XL.gguf`) serves
every role. Baked into the llama-server `cmd`:

| Flag | Value | Why |
|---|---|---|
| `--jinja` | (on) | **MANDATORY** — structured `tool_calls`. Without it the open-coder loop is dead. |
| `--cache-type-k/v` | `q8_0` | KV-cache quant. q4_* degrades tool-calling — never lower below q8_0. |
| `--ctx-size` | `16384` | context window |
| `--batch-size` | `2048` | |
| `--ubatch-size` | `512` | |
| `--n-gpu-layers` | `-1` | offload as many layers as fit |
| `--n-cpu-moe` | `24` | MoE expert-offload to RAM. **Re-tune on Windows** — native Windows exposes the full GPU VRAM (no vmmem split), so a LOWER value (more experts on GPU) is likely optimal. |
| `--parallel` | `1` | single deterministic slot per tick |
| `--flash-attn` | `on` | value is mandatory in current llama.cpp |
| lifecycle | keep-resident | `ttl: 0` + `hooks.on_startup.preload: [coder-30b]` |

## The GGUF must be on local NTFS

**NEVER** point at a `\\wsl$` / `\\wsl.localhost` path. Serving the 13.8 GiB GGUF
over the 9P bridge is catastrophically slow and re-introduces the cross-boundary
contention A1 exists to remove. Copy the GGUF to a local NTFS drive first;
`install-verify.ps1` rejects a `\\wsl$` path in a fast pre-flight (before any
download).

## WSL2 → Windows-host networking

The WSL factory reaches a Windows-native server via the **Windows host IP**, not
`127.0.0.1` (unless WSL2 mirrored networking is enabled):

- **WSL2 NAT (default):** endpoint is `http://<windows-host-ip>:8080`, where the
  host IP is the WSL default gateway — `ip route show default | awk '{print $3}'`
  (usually the nameserver in `/etc/resolv.conf`). The scheduled task binds
  `llama-swap --listen 0.0.0.0:8080` so that IP is reachable from the WSL guest.
  A `0.0.0.0` bind is LAN-visible — the Windows Firewall blocks inbound by
  default; if you loosen it, scope the allow rule to the WSL vEthernet subnet.
- **WSL2 mirrored networking:** loopback is shared, so `http://127.0.0.1:8080`
  works; set `-ListenAddr 127.0.0.1:8080`.

The verify probe in `install-verify.ps1` runs **on Windows** and always uses
`http://127.0.0.1:8080` (loopback is local regardless of the bind address).

## Usage

Dry-run (CI/review-safe — prints the full plan, download URLs, and probe body
with **no** side effects and no GPU/network):

```powershell
scripts\llama_server\windows\install-verify.ps1
```

Full install + register + verify (run from an elevated PowerShell on the
Windows host):

```powershell
scripts\llama_server\windows\install-verify.ps1 -Execute -GgufPath 'C:\void_furnace\models\Qwen3-Coder-30B-A3B-Instruct-UD-Q3_K_XL.gguf'
```

Re-run only the verification gate against an already-running server (the Step 12
done-when check):

```powershell
scripts\llama_server\windows\install-verify.ps1 -Execute -VerifyOnly
```

Key parameters: `-InstallRoot` (default `C:\void_furnace\llama`), `-Endpoint`
(probe target, default `http://127.0.0.1:8080`), `-ListenAddr` (task bind,
default `0.0.0.0:8080`), `-LlamaCppVersion` (PINNED `b9878`),
`-VerifyTimeoutSec`. See the script's comment-based help (`Get-Help`).

## The tool_calls verification gate (plan D5)

The verify step POSTs one chat-completions request carrying a `get_weather`
tool and asserts the response has a **structured `tool_calls` array** (not the
tool call leaked into text `content`). A Windows build that lost `--jinja` or
loaded the wrong chat template fails this gate — which is exactly what stops a
bad inference layer from masquerading as a convergence regression in the
Step 14 re-soak.

## Endpoint flip (Step 12)

After the verify gate passes, uncomment + set the `endpoint =` param on each
role in `harness/v5/models.toml` (see the A1 block there) to the Windows host IP
as seen from WSL, then stop the WSL `llama-swap` service. The factory's
`_resolve_endpoint` reads `endpoint` first, so the next tick routes to the
Windows server. Rollback = re-comment the `endpoint =` lines (back to the
`127.0.0.1:8080` WSL default). See `documentation/runbook.md` §
"A1: native-Windows inference".
