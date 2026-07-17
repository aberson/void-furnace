# llama.cpp runtime — launch config + lifecycle manager (Phase OMR Step 1)

Authors the `llama-server` launch configuration and the model lifecycle
manager for void_furnace's open / zero-OAuth loop. **No binaries or models
are downloaded here** — this step only RESOLVES commands and GENERATES
config. Step 2 (operator) installs the mainline ggml-org llama.cpp CUDA
binaries + the GGUFs on the substrate and starts the service.

## Decision: llama-swap, NOT a hand-rolled manager

**We adopted [`llama-swap`](https://github.com/mostlygeek/llama-swap)** — a
purpose-built proxy that fronts `llama-server` behind one
OpenAI-compatible endpoint, with per-model launch commands and TTL-based
idle unload.

**Why llama-swap over a hand-rolled start/stop manager:**

1. **Both lifecycle modes come for free.** The plan requires BOTH
   `keep-resident` (default) and `on-demand` spawn/swap, config-selected.
   llama-swap gives both from one knob: `ttl: 0` = never unload
   (keep-resident); `ttl: <seconds>` = idle-unload (on-demand). A
   hand-rolled manager would have to re-implement process supervision,
   readiness probing, request queuing during a swap, and graceful unload —
   all of which llama-swap already does and we'd be on the hook to test.
2. **One OpenAI endpoint, transparent to the adapters.** The Step 3/4
   `llamacpp` adapters talk to a single `/v1/chat/completions` URL and name
   the model in the request body; llama-swap routes to (and loads) the
   right `llama-server` behind the scenes. No per-role port juggling in the
   factory code.
3. **Per-model launch commands are exactly our deliverable.** llama-swap's
   config is a map of `model_id -> cmd`. Our `resolve_command(model_id)` is
   the single source of truth for that `cmd` (with `--jinja` + q8_0 KV +
   `--n-cpu-moe` baked in), so the generator just stitches our resolved
   commands into llama-swap's schema — minimal new surface.
4. **Mainline, not a fork.** llama-swap wraps the upstream `llama-server`
   binary; it does not pin us to the TurboQuant / `turbo3` fork the plan
   explicitly rules out.

**Cost of the choice:** llama-swap is one more binary the substrate must
install (Step 2). That is a small, contained dependency vs. owning a
correct process-lifecycle manager ourselves. The risk table item
("adopting an external tool vs maintaining our own") resolves in
llama-swap's favor: the external tool is narrowly scoped, actively
maintained, and saves us the part that is genuinely hard to get right
(swap-under-load + idle unload).

The lifecycle mode is still expressed in OUR config (`topology.toml`'s
`[runtime].lifecycle_mode`) and the generator translates it into the
appropriate llama-swap keys — `ttl` (`0` = never unload for keep-resident;
`<seconds>` idle-unload for on-demand) plus, for keep-resident,
`hooks.on_startup.preload` to load the resident model on boot — so the
operator picks the mode in one place and the manager honors it.

Each per-model `cmd` binds llama-swap's `${PORT}` macro (`--port ${PORT}`)
rather than a static port, so llama-swap assigns a free, distinct backend
port per model — a backend never collides with llama-swap's own
`--listen 127.0.0.1:8080` listen port. The matching `proxy` is
`http://localhost:${PORT}` (llama-swap's documented default form).
(Step 2 confirms the `${PORT}` + `hooks.on_startup.preload` schema against
the installed llama-swap version.)

## Files

| File | Role |
|---|---|
| `config.py` | Topology dataclasses + TOML loader + `resolve_command(model_id)` — the launch wrapper / config generator. Bakes in `--jinja` (mandatory), `--flash-attn`, q8_0 KV, `--n-cpu-moe`, ctx/batch/ubatch, n-gpu-layers, parallel, optional `--reasoning-format deepseek`. |
| `llama_swap_config.py` | Lifecycle manager: generates the llama-swap `config.yaml` mapping each `model_id` to its resolved command, in either lifecycle mode. |
| `status.py` | UI-callable status reader. Hits `/props` (NOT `/metrics` — that resets the idle-unload timer); degrades gracefully when the server is down. Step 14 imports `read_status` from the Streamlit UI. |
| `cli.py` | `resolve` (dry-run a command), `gen-swap-config`, `status`. |
| `topology.toml` | Sample topology (mirrors `harness/vN/models.toml` shape). |
| `llama-swap.service` | systemd unit template for the runtime. |
| `install-llama-runtime.sh` | Installer (mirrors `scripts/install-systemd.sh`): generates the config + installs the unit. |

## Mandatory / load-bearing flags

Every resolved command ALWAYS includes:

- **`--jinja`** — without it llama-server returns ZERO structured
  `tool_calls`. There is no config switch to disable it.
- **`--cache-type-k q8_0` / `--cache-type-v q8_0`** — the KV-cache quant.
  `q8_0`, never `q4_0`: aggressive KV quant degrades tool-calling. The
  loader REJECTS a `q4_*` `kv_cache_type` at parse time.
- **`--n-cpu-moe N`** — MoE expert-offload to system RAM. The key win over
  ollama on the 8 GB-VRAM box. `N` is tuned at substrate-install time
  (Step 2); the default in `topology.toml` is a starting point.

## Usage (from the repo root)

Print the fully-resolved `llama-server` command for a model (dry-run):

```bash
uv run python -m scripts.llama_server.cli resolve coder-30b
```

Generate the llama-swap config (the lifecycle manager config):

```bash
uv run python -m scripts.llama_server.cli gen-swap-config --out runtime/llama-swap.yaml
```

Read the live runtime status (resident model + params):

```bash
uv run python -m scripts.llama_server.cli status
```

## Installing the systemd unit (substrate)

Per [`.claude/rules/substrate-invocation.md`](../../.claude/rules/substrate-invocation.md),
run from a **Windows PowerShell** window (not from inside a WSL shell):

```powershell
wsl -d Ubuntu -u root -- bash /home/factory/void_furnace/scripts/llama_server/install-llama-runtime.sh
```

The installer generates `runtime/llama-swap.yaml` from `topology.toml`,
installs `llama-swap.service`, and `enable`s it WITHOUT starting (the
binaries + GGUFs land in Step 2; starting before they exist would
crash-loop). Once Step 2 is done, start it:

```powershell
wsl -d Ubuntu -u root -- bash -lc "systemctl start llama-swap.service && curl -s http://127.0.0.1:8080/health"
```

## Switching lifecycle mode

Edit `[runtime].lifecycle_mode` in `topology.toml`
(`keep-resident` ↔ `on-demand`), regenerate the config, and restart:

```powershell
wsl -d Ubuntu -u root -- bash /home/factory/void_furnace/scripts/llama_server/install-llama-runtime.sh
wsl -d Ubuntu -u root -- bash -lc "systemctl restart llama-swap.service"
```
