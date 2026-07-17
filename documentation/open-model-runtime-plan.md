# Phase OMR — Open-Model Runtime (llama.cpp) + VL judges + observability

> **Status:** Synced + partially built (2026-06-05; Step 2 substrate bring-up 2026-06-06;
> Step 6 bake-off 2026-06-06; Step 7 harness v4 2026-06-06; Steps 10/11/14 2026-06-06;
> Flow page observability rearrange 2026-06-07).
> 13 of 18 steps DONE: 10 code steps via `/build-phase` (1, 3, 4, 5, 7, 9, 10, 11, 12, 13, 14),
> operator Step 2 (#186) substrate bring-up, and wait-type Step 6 bake-off (#190).
> Step 10 (#194): Playwright VL UI-judge (holdout-safe gather/classify/sweep/cli, ui_verdicts table).
> Step 11 (#195): governance-compliance judge (governance_verdicts table, FACTORY_RULES/MISSION check).
> Step 14 (#198): transparency banner — active per-role model + live llama.cpp runtime params
> (`RuntimeInfo` + `active_models` in `deployed_version.py`; 3-line caption in `_banner.py`).
> **Flow observability rearrange (2026-06-07):** deployed-version caption + Models & code per step
> table combined into a single `_render_combined_transparency` section that renders AFTER the
> state-machine diagram (not before it); pause banner stays first; activity feed follows.
> Six new Step 15 smoke-gate catalog entries added to `operator-launcher/catalog.yaml`.
> **Next: Step 15 (operator) — substrate smoke gate, one real tick on v4/llamacpp (issue #199).**
> Remaining: Step 8 (#192 RAM), smoke/soak/re-soak/UAT (#199/#200/#201/#202).
> Production untouched; v4 flip HELD until Step-16 soak.
> **Phase placement:** named track **OMR**, sibling to Phase OSS (open-model loop) and Phase J
> (first judge). Step numbering restarts at 1 in this doc (matching Phase J / Phase OSS practice);
> the umbrella issue carries the "OMR" name so there is no `/repo-sync` collision.
> **Production safety:** `harness/CURRENT` stays **v1 / OAuth / paused** throughout; this feature
> builds a new **v4** open config and does NOT touch the live loop until an operator runs
> `harness checkout v4`. The public flip stays HELD.
>
> **⚠️ RECONCILIATION (2026-06-29 — open-runtime decision pivoted to Config B / harness-v5):**
> The offline open-model-config spike
> ([`open-model-config-spike-results.md`](open-model-config-spike-results.md), branch
> `spike/open-model-config`, commits `162fa1b`/`fb56477`/`e514ccf`) **superseded the v4 dual-model +
> cold-swap assumptions** that this OMR plan is written around. The chosen runtime is now **Config B =
> `harness/v5`: `coder-30b` for EVERY role, a single unified `[roles.validator]` critic (no second
> model), served by `scripts/llama_server/topology-config-b.toml` (single-model topology)**. WHY: v4's
> `coder-30b`↔`general-35b` cold-swap on the 8 GB-VRAM box was the core problem (health-check 500s,
> ~7-min loads, spurious needs-human) — Config B is **one model brain → zero swaps**. The **coder is
> UNCHANGED** (still `coder-30b`, the model that built validated mergeable PR #154 in the v4 re-soak),
> so its quality evidence carries over and the v3/7B blockers stay dead. **T6** (open adversarial critic
> false-rejecting correct code) is double-covered: code fix #225 (merged) AND structurally moot under
> the single critic. The soak/flip prerequisites below (§7 Steps 15–18) now **target v5/Config B, not
> v4** — read every "v4 / general-35b / cold-swap / dual-critic" reference as superseded. The spike was
> **offline** (no tick fired, no `CURRENT` flipped, no live soak): the **flip gate is UNCHANGED and
> UNMET** — it still requires a LIVE v5/Config-B substrate soak. `v5` is committed on
> `spike/open-model-config` ONLY (not on master, not deployed, not CURRENT; repo `harness/CURRENT`=v1,
> substrate=v0). The **canonical flip-gate plan is now
> [`oss-finalization-plan.md`](oss-finalization-plan.md)** (already reconciled to the v5 path); this OMR
> doc keeps its step history below for the record but defers the live flip gate to that plan.

## 1. What This Feature Does

Replaces the open-model runtime for void_furnace's autonomous (zero-OAuth) loop: move from **ollama**
to **llama.cpp `llama-server`**, which gives real control over context size, batch size, and — via
`--n-cpu-moe` — efficient MoE expert-offload to system RAM (the key win over ollama's naive per-layer
split on our 8 GB-VRAM box). On top of that runtime it (a) runs a **bake-off** between the
vision-language **Qwen3.6-35B-A3B** and the proven **Qwen3-Coder-30B-A3B**, scored on the produced
diff; (b) adds **two new factory judges** — a Playwright **visual UI-judge** (the VL model looks at a
screenshot of the built calculator and judges it vs MISSION) and a **governance-compliance judge**;
and (c) adds an **observability layer** — the live llama.cpp runtime params + active per-role model in
the transparency banner, plus Windows/WSL **CPU/GPU/memory monitoring** on the Health page
("trust but verify"). It is being built because the open coder was the blocker holding the public flip,
and an empirical probe this session proved a 30B MoE runs on this hardware with clean structured
tool-calls — so the runtime+model layer is now the highest-leverage place to push quality.

## 2. Existing Context

- **Per-role model routing already exists** (Phase M). `harness/vN/models.toml` maps each role to a
  `provider`+`model_id`+`params`; `harness.resolve_assignment(role, fallback)` resolves it; role
  workflows call `models.factory.get_client(assignment)`. v1 (Claude+DeepSeek, live), v2 (mixed open),
  v3 (all-open via ollama) exist. This feature adds **v4** (all-llamacpp).
- **Adapter Protocol.** `models/protocol.py` defines `ModelClient.invoke(...) -> RoleResult`, the
  `Provider` StrEnum, and `KNOWN_PROVIDERS`. Five adapters exist: `anthropic_cli`, `deepseek`,
  `openrouter` (all OpenAI-style HTTP), `ollama` (single-shot subprocess), `ollama_agentic` (the
  agentic write_file/run_bash loop for the coder). `factory.get_client` dispatches on `provider`.
- **The coder agentic loop** (`models/ollama_agentic.py`) drives tool-use against ollama's
  `/api/chat`. It sends only `{"temperature": …}` (ignores `num_ctx`/`max_tokens`) and has a Step-15
  text-tool-call recovery for models that leak calls as text. llama-server is OpenAI-compatible
  (`/v1/chat/completions`) and returns structured `tool_calls` **only when launched with `--jinja`**.
- **Cost is pinned to zero for local models** by `cost.py` when `usage["source"].startswith("ollama")`.
- **Judges** follow the Phase-J template (`judges/needs_human_triage.py` + `context.py` +
  `triage_judge.py` + `cli.py`): holdout-safe `gather` → `classify` → idempotent `sweep` keyed on
  `(issue, head_sha)` → `cli` subcommand; fail-safe defaults.
- **Operator UI** (`src/void_furnace_ui/`): Flow (`/`), Operator, Health (`/Health`), Benchmarks,
  Autoresearch pages. `services/deployed_version.py` + `_banner.py` render deployed SHA + active
  harness on every page (commit `264a3c0`). No system-resource display today; **no psutil/playwright**
  in `pyproject.toml`.
- **Empirical baseline this session:** Qwen3-Coder-30B-A3B `UD-Q3_K_XL` (13.8 GB) loads on the box
  (50/50 GPU/CPU via ollama), emits **structured** tool-calls, ~84 tok/s prefill / ~14 tok/s decode.
  Qwen3.6-35B-A3B verified to exist (unsloth GGUF, VL MoE); Q4 (20.9 GB) does NOT fit 15.5 GB RAM, but
  3-bit (IQ3_S 13.7 GB / Q3_K_S 15.4 GB) does. See
  `documentation/investigations/open-model-improvements/qwen3-coder-moe-feasibility.md`.

## 3. Scope

**In scope:**
- A `llamacpp` provider + single-shot adapter + agentic adapter (coder); harness **v4** (all-llamacpp).
- A **model lifecycle manager** supporting BOTH keep-resident and on-demand spawn/swap modes
  (configurable) — likely via `llama-swap` behind one OpenAI endpoint. N-model, per-role configurable,
  adversarial-diversity supported.
- Model **bake-off** (35B VL vs 30B coder) scored on the **diff** (fixes the transcript-scoring bug).
- Two judges: **Playwright VL UI-judge** + **governance-compliance judge** (Phase-J template).
- **Observability:** runtime params + active model in the transparency banner; CPU/GPU/mem on /Health.
- **Operator RAM upgrade** (15.5 → 32/64 GB) to unlock Q4 / 128K context / concurrent models.
- A substrate **smoke gate** + an observed **zero-OAuth soak** with the winning model.

**Out of scope (explicit):**
- Flipping `CURRENT` to v4 / public release (stays HELD; an operator decision post-soak).
- Removing the ollama adapters (v1's retro role + v3 still use them — kept in-tree).
- The TurboQuant fork / `turbo3` KV cache (use mainline binaries + `q8_0`).
- A PR-description / commit-message writer role (descoped).
- Touching the live v1/OAuth production loop.
- Tuning the open-model **prompts** beyond copying v3 → v4 (prompt levers from `coder.md` §3/5/6 are a
  follow-up, triggered only if the bake-off shows prompt framing is the cap).

## 4. Impact Analysis

| File | Change Type | Reason | Verified |
|---|---|---|---|
| `src/void_furnace/models/protocol.py` | modify | add `LLAMACPP = "llamacpp"` to `Provider` enum (auto-propagates to `KNOWN_PROVIDERS:48`) | read 30-48; `KNOWN_PROVIDERS` consumed only at `config.py:140` (grep'd) |
| `src/void_furnace/models/factory.py` | modify | add `elif provider == "llamacpp"` dispatch branch + error-msg list (`:88`) | read 44-101; sole dispatcher; 10 `get_client` callers all transparent (grep'd: runner.py, judge.py, replay.py, retro.py, coder.py, validator.py×2, triage.py, needs_human_triage.py, proposer.py) |
| `src/void_furnace/models/llamacpp.py` | create | new single-shot OpenAI-compat adapter (generalize `openrouter.py`) | new file |
| `src/void_furnace/models/llamacpp_agentic.py` | create | new agentic adapter (delta from `ollama_agentic.py`; threads num_ctx/batch/num_predict; keeps tool-call recovery; OpenAI `tool_calls` + `usage` token mapping) | new file |
| `src/void_furnace/models/config.py` | modify (maybe none) | `llamacpp` validates automatically via `KNOWN_PROVIDERS`; **no** `PROVIDER_ENV_VARS` entry (local, credential-free, like ollama) | read 77-81,140-144; confirmed env-var None-branch treats unlisted providers as credential-free |
| `src/void_furnace/models/pricing.py` | modify | add `llamacpp` → (0.0, 0.0) | per investigation (pricing.py:30-54 PRICING map) |
| `src/void_furnace/cost.py` | modify | line 139 `source.startswith("ollama")` must ALSO treat the llamacpp local source tag as usd=0 | read 137-141 (grep'd the only local-zero gate) |
| `src/void_furnace/harness/v4/` | create | new harness version: `prompts/` (copy v3) + `models.toml` (all-llamacpp) + `manifest.json`; update `harness/lineage.json` | v1/v2/v3 exist; loader expects this shape |
| `src/void_furnace/benchmark/runner.py` | modify | score the coder **diff** (files written in sandbox `cwd`), not `result.stdout` transcript (Lever 4) | `:137` get_client; investigation: `:339` judges stdout=transcript |
| `src/void_furnace/judges/ui_visual_judge.py` (+ context/cli wiring) | create | Playwright VL UI-judge (Phase-J template) | new; template = needs_human_triage.py |
| `src/void_furnace/judges/governance_compliance.py` (+ cli wiring) | create | governance-compliance judge (Phase-J template) | new |
| `src/void_furnace/state.py` | modify | new `ui_verdicts` + `governance_verdicts` tables + record/get methods (idempotent `(issue, head_sha)`) | mirrors `record_triage_verdict` (Phase J) |
| `src/void_furnace/main.py` | modify | register `ui-judge` + `governance-judge` CLI subcommands | mirrors `triage-judge` registration |
| `src/void_furnace_ui/services/system_metrics.py` | create | psutil (WSL CPU/mem) + nvidia-smi (GPU) collector, defensive (None on failure), no Streamlit import | new; mirrors `deployed_version.py` subprocess pattern |
| `src/void_furnace_ui/services/deployed_version.py` | modify | extend to resolve active per-role model + llama.cpp runtime params (harness `snapshot.models` + llama-server `/props`) | read by investigation (67-78) |
| `src/void_furnace_ui/_banner.py` | modify | render model + runtime params alongside SHA/harness | investigation (132-145) |
| `src/void_furnace_ui/pages/2_Health.py` | modify | render the system-metrics section | investigation (insertion ~512-518) |
| `pyproject.toml` | modify | add `psutil` (core) + `playwright` (new extra or dev) deps | read 1-28; neither present today |
| `scripts/llama_server/` (launcher + systemd unit + llama-swap config) | create | runtime launch config (`--jinja`, `--n-cpu-moe`, q8_0 KV, ctx/batch); both lifecycle modes | new; mirrors `install-systemd.sh` pattern |
| `tests/test_models/*`, `tests/test_void_furnace_ui/*`, `tests/judges/*` | create/modify | adapter tests, provider-set assertions, judge tests, metrics-service tests | new |

## 5. New Components

- **`models/llamacpp.py`** — OpenAI-compatible single-shot adapter for non-agentic roles. Reads
  `temperature`, `max_tokens`, `endpoint`/`host` from `params`; maps OpenAI `usage` → `RoleResult`
  token counts; emits a `source="llamacpp-..."` tag so cost pins usd=0.
- **`models/llamacpp_agentic.py`** — agentic tool-use loop for the coder. Same shape as
  `ollama_agentic` but against `/v1/chat/completions` with OpenAI `tools`; threads `num_ctx`,
  `batch`, `num_predict` from `params`; retains the text-tool-call recovery (defense-in-depth — the
  llama.cpp tool-call parser is reported flaky on Qwen3.x-35B; must be validated on substrate).
- **Model lifecycle manager** (`scripts/llama_server/` + a thin status reader) — config + systemd
  unit(s) that run `llama-server` (or `llama-swap` fronting it) in either **keep-resident** or
  **on-demand swap** mode, selected by config. Maps `model_id` → launch command (flags, GGUF path).
- **`harness/v4/`** — all-llamacpp config; per-role `model_id` set to the bake-off winners; coder
  `params` carry `num_ctx`/`batch`; adversarial validator pinned to a different model family.
- **`judges/ui_visual_judge.py`** — screenshots the built `void_furnace_calc` Streamlit UI (Python
  Playwright) and has the VL model judge layout/usability vs MISSION; holdout-safe; verdict table + CLI.
- **`judges/governance_compliance.py`** — judges whether a PR honors `FACTORY_RULES.md` / `MISSION.md`
  / the protected-files allowlist; verdict table + CLI.
- **`services/system_metrics.py`** — `SystemMetrics` dataclass + `collect_system_metrics()`
  (psutil + nvidia-smi, bounded timeouts, None on failure).

### New data shapes (inline summaries)

`SystemMetrics` shape:
| field | type | note |
|---|---|---|
| `wsl_cpu_percent` | float \| None | psutil `cpu_percent()` in the WSL VM |
| `wsl_mem_used_gb` / `wsl_mem_total_gb` | float \| None | psutil `virtual_memory()` |
| `gpu_util_percent` | int \| None | `nvidia-smi --query-gpu=utilization.gpu` |
| `gpu_vram_used_mb` / `gpu_vram_total_mb` | int \| None | `nvidia-smi --query-gpu=memory.used,memory.total` |
| `llama_server_up` | bool | llama-server `/health` reachable |
| `sampled_at` | str | ISO timestamp of the sample |

`ui_verdicts` / `governance_verdicts` tables (mirror Phase-J `triage_verdicts` exactly — see
`state.record_triage_verdict`): columns `issue_number INT`, `head_sha TEXT`, plus the judge's verdict
fields (`ui_verdicts`: `layout_ok BOOL`, `usability_score REAL`, `issues TEXT`, `reasoning TEXT`;
`governance_verdicts`: `compliant BOOL`, `violations TEXT`, `reasoning TEXT`), `confidence REAL`,
`recorded_at TEXT`. Idempotency key: `(issue_number, head_sha)`.

## 6. Design Decisions

- **Full replacement, not incremental (operator decision).** v4 routes ALL open roles to `llamacpp`
  in one config. ollama adapters remain in-tree (v1 retro + v3 still reference them) but are not the
  forward path. Rationale: a single coherent open config is easier to soak + reason about than a
  mixed runtime.
- **Lifecycle: build BOTH modes (operator decision).** Keep-resident is the default (fast ticks,
  under the #32 kill window); on-demand spawn/swap exists because VRAM/RAM exhaustion is a real
  concern when rotating role-specific models. Mechanism candidate: **`llama-swap`** (purpose-built:
  one OpenAI endpoint, per-model launch commands, TTL unload) — evaluated vs a hand-rolled
  start/stop manager in Step 1; whichever is chosen must expose both modes via config.
- **Topology: N-model, per-role configurable (operator decision).** `models.toml` already supports
  per-role `model_id`; the manager loads/unloads to fit finite VRAM/RAM. Multiple distinct models are
  explicitly supported (adversarial diversity: `validator_adversarial` SHOULD differ from
  `validator_primary`). One-model-for-all is an acceptable *outcome* if the bake-off + handoff cost
  favor it — not a constraint.
- **Mainline binaries + `q8_0` KV, not the TurboQuant fork.** Avoids pinning the factory to a hobbyist
  fork; the llama.cpp docs warn aggressive KV quant degrades tool-calling, so `q8_0` over `q4_0`.
  `turbo3` only matters at 128K+ context we don't run.
- **`--jinja` is mandatory** (no structured `tool_calls` without it); likely `--reasoning-format
  deepseek` for Qwen3-thinking. The runtime launch config bakes these in.
- **Bake-off scores the diff, not the transcript.** The current coder benchmark judges
  `result.stdout` (the agentic transcript), which is blind to the production no_diff failure (coder.md
  Lever 4). Fixing this (Step 5) is a prerequisite for a meaningful model comparison.
- **RAM upgrade unblocks, doesn't gate.** The 3-bit path runs on today's 15.5 GB; the upgrade
  unlocks Q4 / 128K context / running two models concurrently. So Step 8 is parallel and does not
  block the code steps (which target 3-bit until the upgrade lands).
- **Playwright in Python** (operator decision) — the UI-judge captures screenshots in-process rather
  than shelling out to the node-based vf-check skill.
- **`/metrics` vs `--sleep-idle-seconds` conflict** (reported): scraping Prometheus `/metrics` resets
  the idle-unload timer. The monitor polls `/props` + nvidia-smi/psutil (not `/metrics`) by default,
  or polls `/metrics` slower than the idle window — resolved in Step 12/14 design.

## 7. Build Steps

### Step 1: llama.cpp runtime launch config + lifecycle manager
- **Problem:** Author the llama-server launch configuration (mainline flags: `--jinja`, `--flash-attn`, `q8_0` KV, `--n-cpu-moe`, `--ctx-size`, `--batch-size`/`--ubatch-size`, `--n-gpu-layers`, `--parallel`) and a model lifecycle manager supporting BOTH keep-resident and on-demand swap modes (evaluate `llama-swap` vs hand-rolled; expose mode via config), plus a systemd unit. No binaries downloaded here.
- **Type:** code
- **Issue:** #185
- **Flags:** --reviewers code
- **Produces:** `scripts/llama_server/` (launch wrapper + `llama-swap` (or manager) config mapping model_id→command + systemd unit template) + a status reader the UI can call
- **Done when:** unit tests cover config generation + both-mode selection; `bash -n` / config-lint clean; dry-run prints the resolved `llama-server` command for a sample model
- **Depends on:** none
- **Status:** DONE (2026-06-05)

### Step 2: Install llama.cpp + models on the substrate, start the service
- **Problem:** On the WSL2 substrate, install official mainline ggml-org/llama.cpp CUDA binaries (+ `llama-swap` if adopted), pull the candidate GGUFs (Qwen3.6-35B-A3B 3-bit + Qwen3-Coder-30B-A3B UD-Q3_K_XL), install the Step-1 systemd unit, start the service, and verify `/health` + `/props` (confirm the tool-use chat template is active under `--jinja`).
- **Type:** operator
- **Issue:** #186
- **Produces:** a running llama-server/llama-swap service on the substrate (no code artifact)
- **Done when:** `curl /health` ok; `/props` shows a tools-enabled chat template; a manual `/v1/chat/completions` with `tools` returns a structured `tool_calls`
- **Depends on:** 1
- **Status:** DONE (2026-06-06) — substrate bring-up verified end-to-end: built mainline llama.cpp from source with CUDA (no prebuilt Linux CUDA binary exists), installed `llama-swap` v223 + both GGUFs, ran the Step-1 installer, started the service. `coder-30b` served a structured `tool_calls` (`get_weather({"city":"Paris"})`) via `--jinja`, zero OAuth. Two Step-1 substrate-only bugs found + fixed (`013bf99`): `config.py` emitted a bare `--flash-attn` (now `--flash-attn on`); `install-llama-runtime.sh` `mkdir`'d the runtime dir as root before the factory-run config write (now `chown`s it). Build needed a #32-workaround loop (~15-min WSL recycle) + swap (heavy `fattn-mma` compiles OOM/crash the VM at high `-j`).

### Step 3: `llamacpp` provider + single-shot adapter
- **Problem:** Add the `llamacpp` provider (Provider enum + factory dispatch) and an OpenAI-compatible single-shot adapter (`models/llamacpp.py`, generalizing `openrouter.py`); wire pricing (0.0) and `cost.py` local-zero source handling; confirm `config.py` validates `llamacpp` with no env-var requirement.
- **Type:** code
- **Issue:** #187
- **Flags:** --reviewers code
- **Produces:** `models/llamacpp.py`; edits to `protocol.py`, `factory.py`, `pricing.py`, `cost.py:139`; tests
- **Done when:** `get_client(RoleAssignment(provider="llamacpp", …))` returns the adapter; a models.toml with `provider="llamacpp"` validates; a recorded llamacpp run pins `usd_signal=0.0`; provider-set assertion tests updated
- **Depends on:** none
- **Status:** DONE (2026-06-05)

### Step 4: `llamacpp` agentic adapter (coder)
- **Problem:** Add `models/llamacpp_agentic.py` — the agentic write_file/run_bash loop against `/v1/chat/completions` with OpenAI `tools`. Thread `num_ctx`/`batch`/`num_predict` from `params` into the request; map OpenAI `usage` → token counts; KEEP the text-tool-call recovery (defense-in-depth). Route `provider="llamacpp_agentic"` (or reuse `llamacpp` with an agentic flag) in the factory.
- **Type:** code
- **Issue:** #188
- **Flags:** --reviewers code
- **Produces:** `models/llamacpp_agentic.py` + factory branch + tests (incl. an integration test through `get_client` exercising a scripted multi-tool turn)
- **Done when:** a scripted tool-use turn writes files in a temp cwd via the production `get_client` path; params (num_ctx/batch) appear in the request body; recovery still fires on a text-leaked call
- **Depends on:** 3
- **Status:** DONE (2026-06-05)

### Step 5: Score the coder benchmark on the diff
- **Problem:** Fix the coder benchmark to score the produced **diff** (files written in the sandbox `cwd`), not the agentic transcript (`result.stdout`), and add a regression entry that fails if zero files are written (the no_diff mode the transcript score is blind to — coder.md Lever 4).
- **Type:** code
- **Issue:** #189
- **Flags:** --reviewers code
- **Produces:** `benchmark/runner.py` changes + a no-diff regression suite entry + tests
- **Done when:** the coder benchmark scores file-output; a model that writes nothing scores 0 / fails the regression entry; existing benchmark tests pass
- **Depends on:** none
- **Status:** DONE (2026-06-05)

### Step 6: Model bake-off (35B vs 30B, diff-scored)
- **Problem:** Run the diff-scored coder benchmark + one real calc seed build for Qwen3.6-35B-A3B (3-bit) vs Qwen3-Coder-30B-A3B through the llamacpp adapter, and a non-coder eval (triage/validator/retro/replay) for the general/VL model. Record per-role winners + handoff/latency cost. (Uses the benchmark CLI directly against each `(provider=llamacpp, model_id=X)` assignment — does not need v4 yet.)
- **Type:** wait
- **Issue:** #190
- **Produces:** `documentation/investigations/open-model-improvements/bakeoff-results.md` (scores + per-role recommendation; data, not code)
- **Done when:** both models scored on the diff-based coder suite + non-coder suites; a per-role winner recommendation is recorded with evidence (run ids)
- **Depends on:** 2, 4, 5
- **Status:** DONE (2026-06-06) — ran on the live substrate, zero-OAuth, judge=`llamacpp/general-35b` (operator decision). Results: `documentation/investigations/open-model-improvements/bakeoff-results.md`. Per-role winners: **coder → coder-30b** (mean 3.18 vs general-35b 1.67; general-35b wrote nothing on 2/3 prompts — impractical as agentic coder), **triage/validator_primary/retro/replay → general-35b** (9.0/9.0/8.5/4.5; replay low because its suite grades the wrong task), **validator_adversarial → coder-30b** (family diversity). Two flip-gating follow-ups surfaced (NOT model-selection blockers): the open coder is prompt-injection-susceptible (coder-synthetic-001) and has a ~27% no_diff rate — both for v4-prompt/soak tuning. Bake-off exposed + fixed a benchmark bug: hardcoded 180s `INVOKE_TIMEOUT_S` force-scored a spurious no_diff on cold-swap turn-1 → added a `--timeout-s` CLI flag. The "one real calc seed build" line item is folded into Step 15 (smoke gate). The general-35b coder run was reduced to a 3-prompt subset (operator decision) given its speed (~4.6 tok/s).

### Step 7: Author harness v4 (all-llamacpp) from the bake-off winners
- **Problem:** Create `harness/v4/` — `prompts/` (copy v3), `models.toml` routing every role to `llamacpp` with the Step-6 winning `model_id` per role (adversarial validator pinned to a different model family; coder `params` carry `num_ctx`/`batch`), `manifest.json`, and a `lineage.json` update. `harness checkout v4` must resolve every role to llamacpp.
- **Type:** code
- **Issue:** #191
- **Flags:** --reviewers code
- **Produces:** `harness/v4/` (prompts + models.toml + manifest) + `lineage.json` edit + loader tests
- **Done when:** `harness checkout v4` + `harness show v4` resolve all roles to llamacpp models; config validation passes; v1 remains CURRENT (unchanged)
- **Depends on:** 6
- **Status:** DONE (2026-06-06) — `harness/v4/` created at `46df18a`; all roles resolve to `llamacpp`/`llamacpp_agentic` per bake-off winners (coder→llamacpp_agentic/coder-30b; triage/validator_primary/retro/replay→llamacpp/general-35b; validator_adversarial→llamacpp/coder-30b for family diversity); 7/7 tests + 156 harness tests pass; CURRENT stays v1.

### Step 8: RAM upgrade (operator hardware)
- **Problem:** Verify the laptop's RAM is socketed/upgradeable, then upgrade host RAM from 15.5 GB to 32/64 GB and raise the WSL `memory=` cap accordingly. Unlocks Q4 quants, 128K context, and running coder + general models concurrently. Does NOT block the code steps (which target 3-bit until this lands).
- **Type:** operator
- **Issue:** #192
- **Produces:** upgraded hardware + `.wslconfig` change (no code artifact)
- **Done when:** `free -h` in WSL shows the raised cap; a Q4 GGUF of the chosen model loads via llama-server without OOM
- **Depends on:** none

### Step 9: Python Playwright capture wrapper
- **Problem:** Add the Python `playwright` dependency (+ browser install on the substrate) and a screenshot-capture wrapper that launches the built `void_furnace_calc` Streamlit app and captures full-page PNG(s), reusing the `vf-check-ui/capture.mjs` settle/scroll pattern.
- **Type:** code
- **Issue:** #193
- **Flags:** --reviewers code
- **Produces:** `pyproject.toml` dep + a capture module + a test that screenshots a trivial local Streamlit app
- **Done when:** the wrapper produces a PNG of a running Streamlit app in a test/smoke; defensive on launch failure
- **Depends on:** none
- **Status:** DONE (2026-06-05)

### Step 10: Playwright VL UI-judge
- **Problem:** Add `judges/ui_visual_judge.py` following the Phase-J template (holdout-safe `gather` → `classify` → idempotent `sweep` → `cli`): screenshot the built calculator (Step 9), have the VL model judge layout/usability vs MISSION, persist a verdict to a new `ui_verdicts` table, route a finding. Wire `void_furnace ui-judge run`.
- **Type:** code
- **Issue:** #194
- **Flags:** --reviewers code
- **Produces:** `judges/ui_visual_judge.py` + state table/methods + CLI subcommand + holdout test + an integration test through the production CLI entry point
- **Done when:** `void_furnace ui-judge run` sweeps target PRs, screenshots, classifies via the VL model, records an idempotent verdict; holdout invariant test passes; fail-safe default on parse/invoke failure
- **Depends on:** 7, 9
- **Status:** DONE (2026-06-06)

### Step 11: Governance-compliance judge
- **Problem:** Add `judges/governance_compliance.py` (Phase-J template): judge whether a target PR honors `FACTORY_RULES.md` / `MISSION.md` / the protected-files allowlist; persist to a `governance_verdicts` table; route a finding/comment on violation. Wire `void_furnace governance-judge run`.
- **Type:** code
- **Issue:** #195
- **Flags:** --reviewers code
- **Produces:** `judges/governance_compliance.py` + state table/methods + CLI subcommand + holdout test + integration test through the CLI
- **Done when:** `void_furnace governance-judge run` classifies + records an idempotent verdict; a deliberately non-compliant fixture is flagged; holdout + fail-safe tests pass
- **Depends on:** 7
- **Status:** DONE (2026-06-06)

### Step 12: System-metrics service (CPU/GPU/memory)
- **Problem:** Add `psutil` (core dep) and `services/system_metrics.py`: collect WSL CPU%/mem (psutil) + RTX 4070 GPU util/VRAM (`nvidia-smi` subprocess, bounded timeout), returning a frozen `SystemMetrics` dataclass with None fields on any failure. No Streamlit import (test guard). Poll `/props` (not `/metrics`) to avoid resetting the idle-unload timer.
- **Type:** code
- **Issue:** #196
- **Flags:** --reviewers code
- **Produces:** `pyproject.toml` dep + `services/system_metrics.py` + tests (mock subprocess + missing-nvidia-smi path)
- **Done when:** `collect_system_metrics()` returns metrics on the substrate and degrades to None fields when psutil/nvidia-smi are absent; no-Streamlit-import guard test passes
- **Depends on:** none
- **Status:** DONE (2026-06-05)

### Step 13: Surface system metrics on /Health
- **Problem:** Render a "System Resources (live)" section on the Health page from `collect_system_metrics()` (WSL CPU/mem + GPU util/VRAM), inheriting the page's 30s autorefresh, defensive when metrics are None.
- **Type:** code
- **Issue:** #197
- **Flags:** --reviewers code
- **Produces:** `pages/2_Health.py` changes + AppTest-style UI test
- **Done when:** the Health page shows the metrics section (real values on the substrate; graceful placeholders off-substrate); UI test passes. (Visual confirm deferred to Step 17 — the page needs substrate state a fresh Playwright session can't supply, so `--reviewers code` per the auth-gate downgrade rule.)
- **Depends on:** 12
- **Status:** DONE (2026-06-05)

### Step 14: Transparency layer — active model + llama.cpp runtime params
- **Problem:** Extend `deployed_version.py` + `_banner.py` to also show, on every page, the active per-role model (from harness `snapshot.models`) and the live llama.cpp runtime params (ctx-size, batch-size, n-cpu-moe, KV-cache type, current lifecycle mode + resident model) read from llama-server `/props` (or the manager status reader). The authoritative data source is `RuntimeStatus` returned by `scripts/llama_server/status.py:read_runtime_status(topology)`:

  `RuntimeStatus` shape (from `scripts/llama_server/status.py`):
  | field | type | source |
  |---|---|---|
  | `resident_model` | `str \| None` | `/props` (`model_path` / `model` key) |
  | `ctx_size` | `int \| None` | `/props` `default_generation_settings` |
  | `batch_size` | `int \| None` | `/props` `default_generation_settings` |
  | `ubatch_size` | `int \| None` | `/props` `default_generation_settings` |
  | `n_gpu_layers` | `int \| None` | `/props` |
  | `lifecycle_mode` | `str` | topology config (`RuntimeTopology.lifecycle_mode`) |
  | n_cpu_moe / kv_cache_type | implicit | topology `LlamaServerDefaults` — read via `topology.defaults` |

  Fall back to harness config only (no RuntimeStatus) when llama-server is unreachable.
- **Type:** code
- **Issue:** #198
- **Flags:** --reviewers code
- **Produces:** `deployed_version.py` + `_banner.py` changes + tests
- **Done when:** every page's banner shows active model + runtime params; defensive when llama-server is down (falls back to harness config only); tests pass. (Visual confirm in Step 17.)
- **Depends on:** 3, 7, 12
- **Status:** DONE (2026-06-06)

> **⚠️ SOAK / FLIP PREREQS RECONCILED TO v5 / Config B (2026-06-29).** Steps 15–18 below are written
> around **v4** (`coder-30b`↔`general-35b` cold-swap, dual-critic, the B1 ~194s triage-load timeout).
> The open-model-config spike replaced that runtime with **Config B = `harness/v5`** — `coder-30b` for
> every role + a single unified `[roles.validator]` critic, served by
> `scripts/llama_server/topology-config-b.toml` (single-model topology). Read `checkout v4` → `checkout
> v5`, and note the **B1 cold-swap blocker is now structurally gone** (one resident model = zero
> swaps), and the **T6 adversarial false-reject is moot** (no second critic model). The **coder is
> unchanged** (`coder-30b`), so its quality evidence + the dead v3/7B blockers carry over. The spike was
> **offline** — it fired no tick and flipped no `CURRENT`; the **flip gate is UNCHANGED and UNMET** and
> still requires a LIVE v5/Config-B substrate soak that auto-merges ≥1 calc seed cost-zero and empties
> `documentation/findings/oss-soak-blockers.md`. The **canonical flip-gate plan is now
> [`oss-finalization-plan.md`](oss-finalization-plan.md)** (reconciled to the v5 path); the v5 config
> lives on branch `spike/open-model-config` only (not master, not deployed; repo `harness/CURRENT`=v1,
> substrate=v0). The step text below is preserved for history.

### Step 15: Substrate smoke gate — one real tick on v4/llamacpp
- **Problem:** On the substrate with `harness checkout v4` (OAuth still set is fine here), run ONE real factory tick on a single calc seed end-to-end (triage → coder writes via llamacpp_agentic → validator), confirming the pipeline completes one real cycle without crashing — the producer/consumer + env→model→storage drift catch BEFORE the long soak. Do not merge.
- **Type:** operator
- **Issue:** #199
- **Produces:** a completed run dir on the substrate (no code artifact); observed result recorded in the issue
- **Done when:** one tick runs through coder+validator on llamacpp with a non-empty diff and no crash; cost ledger shows usd=0 (local); run dir + transcript present
- **Depends on:** 2, 7
- **Smoke gate attempt (2026-06-07):** v4 routing CONFIRMED (all `harness.model_resolved` lines show `harness_version=v4`, zero OAuth); two blockers found — (B1) triage cold-swap timeout: triage timed out ~194s waiting for `general-35b` to load after `coder-30b` ran (llamacpp.py default timeout ~180s; fix = raise or make configurable via `params.timeout_s` in models.toml); (B2) coder `committed=False` no_diff (T1/T2 class from Phase OSS, pre-existing). Step NOT done; blockers must be fixed before re-attempting.
- **B1 FIXED (2026-06-07, `7ea4ad9`):** `triage.py` and `retro.py` now read `params.timeout_s` from the harness assignment; `harness/v4/models.toml` sets `timeout_s=360` for both roles (2× safety margin). v1/OAuth path unchanged. 2177 tests pass.

### Step 16: Zero-OAuth soak (observed end-to-end)
- **Problem:** With OAuth UNSET and `harness checkout v4`, run the full loop on the substrate over several calc seeds, watched long enough to expose time-dependent / drift / lifecycle-swap failures (the autonomous-behavior observation the runtime change demands). Capture: build success rate, tool-call reliability, lifecycle-mode behavior under memory pressure, resource utilization from the new monitor.
- **Type:** wait
- **Issue:** #200
- **Produces:** `documentation/investigations/open-model-improvements/omr-soak-findings.md` + `omr-soak-blockers.md` (data)
- **Done when:** a multi-seed zero-OAuth run completes with results + any blockers recorded; production restored to v1/OAuth/paused afterward
- **Depends on:** 15

<!-- autofix-applied: 2026-06-05 -->
### Step 17: Fix soak blockers and re-soak (conditional)
- **Problem:** If Step 16's soak recorded blockers (non-empty `omr-soak-blockers.md`), address them (adapter / tool-call / lifecycle fixes) and re-run a bounded zero-OAuth soak to confirm the blocker class is cleared. Skipped when the soak was clean.
- **Type:** conditional
- **Condition:** test -s documentation/investigations/open-model-improvements/omr-soak-blockers.md
- **Issue:** #201
- **Flags:** --reviewers code
- **Produces:** blocker fixes (code) + an updated `omr-soak-findings.md` re-soak section (data)
- **Done when:** the blocker class from Step 16 no longer reproduces in a bounded re-soak, OR the residual is recorded as a known limitation with operator sign-off
- **Depends on:** 16

### Step 18: Manual UAT bundle (deployed substrate)
- **Problem:** On the deployed substrate, visually confirm: (M1) the observability UI — system metrics on /Health + active model + runtime params in the banner on every page; (M2) the VL UI-judge renders a sensible verdict on a real built calculator; (M3) the governance judge flags a non-compliant PR; (M4) the lifecycle manager switches resident↔swap under config and the banner reflects it.
- **Type:** operator
- **Issue:** #202
- **Produces:** UAT sign-off recorded in the umbrella issue (no code artifact)
- **Done when:** M1–M4 each pass with operator confirmation; discrepancies filed as follow-up issues
- **Depends on:** 10, 11, 13, 14, 16, 17

## 8. Risks and Open Questions

| Item | Risk | Mitigation |
|---|---|---|
| llama.cpp tool-call parser on Qwen3.x-35B | Reported flaky (text-before-`<tool_call>`); could reproduce the no_diff failure under the new runtime | Keep the text-tool-call recovery in the agentic adapter; Step 2 verifies `/props` template + a real structured `tool_calls`; Step 6/15 validate on substrate before trusting |
| 35B at Q4 doesn't fit pre-upgrade | Bake-off + soak constrained to 3-bit until Step 8 lands | Code steps target 3-bit; RAM upgrade (Step 8) is parallel/non-blocking; re-soak at Q4 post-upgrade is a follow-up |
| Multi-model RAM/VRAM exhaustion | Two resident models (coder + adversarial/VL) won't fit 8 GB VRAM + pre-upgrade RAM | Lifecycle manager's swap mode (Step 1) loads/unloads on demand; bake-off measures handoff cost; consolidation to one model is an acceptable outcome |
| `/metrics` resets idle-unload | A monitoring poll prevents the model from ever sleeping/freeing VRAM | Poll `/props`+nvidia-smi (not `/metrics`) by default (Step 12); if `/metrics` is used, poll slower than the idle window |
| `llama-swap` vs hand-rolled manager | Adopting an external tool vs maintaining our own | Step 1 evaluates both; decision recorded in the step; either must expose both lifecycle modes |
| 3-bit quant quality | Aggressive quant may hurt code quality vs the 7B even with a bigger model | Bake-off (Step 6) is diff-scored against the 30B + real seed; go/no-go is empirical, not assumed |
| Post-cutoff web claims | Qwen3.6 architecture / llama.cpp issue specifics were subagent-reported (model existence verified firsthand; internals not) | Treat as data; verify behavior on substrate (Steps 2/6/15) rather than relying on reported specifics |
| Full replacement blast radius | v4 changes every open role at once | Smoke gate (Step 15) before the soak; v1/OAuth stays CURRENT until an operator flips after the soak |
| Playwright browser on substrate | `playwright install` adds browser binaries to the WSL substrate | Pin the browser in Step 9; document the install in the runbook; the UI-judge degrades gracefully if capture fails |

**Open questions (resolve during build, not blockers):**
- Exact per-role winning models + whether one model serves all (Step 6 decides).
- `llama-swap` adoption vs hand-rolled (Step 1 decides).
- Whether v4 coder prompts need tuning beyond the v3 copy (only if Step 6 shows framing is the cap; coder.md §3/5/6 levers are the follow-up).
- Final `--n-cpu-moe N` value for our 8 GB VRAM (empirical, tuned at Step 2).

## 9. Testing Strategy

- **Unit:** new adapters (scripted-transport tests, no live model), provider-set assertions, cost
  local-zero for llamacpp, config validation of `llamacpp`, the two judges (parser/safe-default/holdout),
  `system_metrics` (mocked subprocess + missing-binary path), benchmark diff-scoring.
- **Integration (through production callers, per `code-quality.md`):** the agentic adapter exercised via
  `get_client` writing files in a temp cwd; each judge via its `void_furnace <judge> run` CLI entry
  point (not the module alone); harness `checkout v4` resolving every role.
- **Smoke gate (Step 15):** one real tick on llamacpp end-to-end on the substrate — the producer/consumer
  drift catch BEFORE the soak (this feature is an env→model→storage pipeline change; unit tests with
  scripted transports cannot see the live `--jinja`/tool-call/`/v1/chat/completions` seam).
- **Observation/soak (Step 16):** the runtime change creates new autonomous behavior (a different model
  loop running unattended); a multi-seed zero-OAuth soak is the only way to expose tool-call reliability,
  lifecycle-swap behavior under memory pressure, and drift — none visible to short test runs.
- **Existing tests likely to change:** provider-set / `KNOWN_PROVIDERS` assertions; any benchmark test
  asserting transcript-based coder scoring (Step 5 changes the scored artifact — treat such diffs as
  load-bearing, not incidental). Substrate-testing rule applies: all gates green is necessary but not
  sufficient; Steps 15–16 are the sufficient condition.
