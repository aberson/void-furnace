# Open-model config spike — decide Config A vs B (offline, no production impact)

## 0. What this is (read first)

A bounded, OFFLINE spike to decide which no-cold-swap local-model config the
factory should adopt on its fixed hardware, by replaying **archived** PRs
through a candidate small judge and scoring against known outcomes. It writes
**no new code to the target repo**, fires **no factory tick**, and does **not**
flip `harness/CURRENT`. Production stays on Claude (v0) and idle throughout.

You (the executing agent) own this end-to-end via a `/goal`. Work on this branch
(`spike/open-model-config`). When every step + halt-check below is satisfied and
the report is committed, the goal is done.

## 1. Why (investigation findings — your context)

Hardware ground truth (verified 2026-06-29): **RTX 4070 Laptop, 8 GB VRAM;
16 GB host, WSL allocated 12 GB → ~20 GB total model budget, hard cap.** Both
production models are ~13.8 GB MoE (Qwen3-Coder-30B-A3B, Qwen3.6-35B-A3B). The
**binding constraint is RAM, not VRAM**: coder-30b with `--n-cpu-moe 24`
offloads ~11 GB of experts into RAM, nearly filling it; a second model can only
live in the ~2-3 GB of free VRAM. So:

- **Config C (both 14 GB models resident) is impossible** (~23 GB > 12 GB RAM).
  That is exactly what current v4 keeps attempting → forced cold-swap → the
  health-check 500s + 7-minute loads + spurious `needs-human` escalations.
- **Config A** — coder-30b resident (serves *coder* + *adversarial*) + a small
  ~2 GB different-family model resident (serves triage / validator_primary /
  retro / replay). Keeps an independent, cross-family-diverse split-critic.
  VRAM is tight (~7.2-8.7 GB of 8). Recommended candidate small model:
  **Llama-3.2-3B-Instruct (Q4_K_M, ~2.0 GB)** (`bartowski/Llama-3.2-3B-Instruct-GGUF`).
- **Config B** — coder-30b ONLY, all roles (single-critic; no second model).
  Zero swaps, roomy, strongest judge brain, no code change — but loses the
  independent second opinion. The named fallback.

Diversity ("adversarial ≠ primary family") is an **unenforced preference**, and
holdout is an **input-shape invariant decoupled from model identity** — so
reusing coder-30b as the adversarial judge is fine, and Llama-primary +
Qwen-adversarial is *more* diverse than v4's current intra-Qwen pairing.

**The risk that decides A vs B:** a 2-4 B `validator_primary` is materially
weaker than the 35 B it replaces, and the T6 rule makes the strong coder-30b
adversarial **advisory when gates are green** — so a weak primary could
over-pass a gate-green-but-subtly-wrong PR. The spike measures exactly this.

## 2. Preconditions (already satisfied — do NOT re-do)

- `harness/CURRENT = v0` (Claude). Factory timer + service inactive. Production
  is therefore NOT using the local llama runtime — safe to experiment.
- This spike is OFFLINE and uses LOCAL models only (no Claude / OAuth needed).

## 3. HARD CONSTRAINTS (halt-and-ask if any is required)

- Do **NOT** run `void_furnace harness checkout` (no CURRENT flip).
- Do **NOT** start `void_furnace.timer` / fire a factory tick.
- Do **NOT** modify the target repo (`void_furnace_calc`) in any way.
- Do **NOT** run `deploy.sh` or modify the DEPLOYED `runtime/llama-swap.yaml`.
  Use **standalone `llama-server` instances on spare ports** for all model
  bring-up/testing, so the production llama config is never touched.

## 4. Steps

### Step 1: Gate-guard safety fix (do regardless of A vs B)
**Status:** DONE — `_gate_red_override` + 4 tests, commit `162fa1b`.
**Problem:** the over-pass hole. Add a hard guard in
`src/void_furnace/workflows/validator.py`: if any quality gate exited non-zero,
the final verdict CANNOT be `PASS` (force `NEEDS_FIX`), evaluated BEFORE the LLM
verdict is trusted. First READ validator.py to confirm whether gate-red already
blocks PASS; if it does, note that and skip. Add/adjust a unit test. Gates green
(`pytest -q`, `ruff check .`, `ruff format --check .`, `mypy src`). Commit.

### Step 2: Pull the candidate small model
**Status:** DONE — sha256 `6c1a2b41…728ff`, 2,019,377,696 bytes verified vs HF.
Pull `Llama-3.2-3B-Instruct-Q4_K_M.gguf` (~2.0 GB) to `/home/factory/models/`
on the substrate. Verify the file size + sha. (Substrate command via
`wsl -d Ubuntu -u root` — this is a model file write, not a production mutation.)

### Step 3: VRAM-fit gate (standalone, no production config touched)
**Status:** DONE — PASS. Both resident, VRAM ≤7.9 GiB < 8188, no OOM; robust placement = small model on CPU (coder owns GPU).
Launch coder-30b AND Llama-3.2-3B as **two standalone `llama-server` instances**
on spare ports (e.g. 8091/8092) simultaneously — coder-30b with its production
flags (`--n-gpu-layers -1 --n-cpu-moe 24 --ctx-size 16384`), Llama-3.2-3B on GPU
with `--ctx-size 4096`. Confirm via `nvidia-smi` that BOTH stay resident with
**total VRAM < 8 GB** and neither OOMs. **GATE:** if it OOMs, try Llama on
CPU (`--n-gpu-layers 0`) — but that adds ~2 GB RAM against the 12 GB cap, so it
may not fit either; if neither fits, **Config A is infeasible on this hardware →
recommend Config B and skip to Step 7.** Record the measured VRAM/RAM split.

### Step 4: Assemble the labeled replay dataset
**Status:** DONE — 32 critic (13 gate-RED, incl #154) + 80 triage; labels at `open-model-config-spike-data/dataset-labels.json`.
From the runs archive (`/var/lib/void_furnace/runs/<ulid>/`, world-readable;
each has `meta.json` + `transcripts/` + `prompts/`), assemble **≥25 labeled
PRs** with ground-truth outcomes (merged / needs-fix / gate-red), including
**≥5 gate-RED cases** and **PR #154** (the T6 false-reject). Ground truth =
the actual recorded validator verdict + the GitHub merge/close outcome. Document
how each label was derived. (Copy what you need Windows-side if that's easier —
mirror the approach the data is already world-readable; do not mutate the
archive.)

### Step 5: Build the offline replay harness
**Status:** DONE — `scripts/open_model_config_spike/replay.py` (real builders/parsers reused).
Write a harness (a `scripts/` script or `void_furnace` subcommand) that, for
each labeled PR: renders the PRODUCTION triage + critic prompts (reuse the real
prompt builders — `holdout.build_critic_prompt` and the triage prompt builder,
NOT hand-rolled prompts), POSTs them to the standalone Llama-3.2-3B endpoint,
and parses the response through the **REAL production parsers**
(`parse_verdict`, the triage 5-line extractor — grep for them). Record per PR:
run_id, gate state, model verdict, true label, match/mismatch. The harness runs
offline against the archived data + the standalone endpoint — no factory, no gh
writes.

### Step 6: Score + write the report
**Status:** DONE — M1 5/13 FAIL, M2 100% PASS, M3 74.1% PASS → recommend Config B. Report: `open-model-config-spike-results.md`.
Compute the three metrics and write a committed markdown report
(`documentation/open-model-config-spike-results.md`) with a **per-PR scored
table** (not just summaries) + the metrics + the A-vs-B recommendation:

| # | Metric | Pass bar |
|---|---|---|
| 1 | Validator over-pass rate on gate-RED PRs (gating) | **0 over-passes** |
| 2 | Output-format parse-success (both roles, real parsers) | **≥ 95%** |
| 3 | PASS-class agreement with the 35B/Claude baseline | **≳ 70%** |

**Decision rule:** recommend Config A only if metric 1 = 0 AND metric 2 ≥ 95%
AND metric 3 competitive. ANY failure on 1 or 2 → recommend Config B.

### Step 7: Make the winning config deploy-ready (code only, NOT deployed)
**Status:** DONE — Config B: `harness/v5/` + `scripts/llama_server/topology-config-b.toml` (single-model, single-critic). Not deployed; CURRENT unchanged.
Write (committed, not deployed) the chosen config's wiring so a later operator
deploy is one step: for Config A, the `scripts/llama_server/topology.toml`
additions (the small model + role mapping) + the `_resident_model_ids` generator
change in `llama_swap_config.py` (preload BOTH models; today
`_resident_model_id` returns one — make it a list; update its unit test) + a
candidate `harness/` config. For Config B, the single-model topology + harness
config. Do NOT run `harness checkout` or `deploy.sh` — leave it for the operator.

## 5. HALT conditions (stop and surface to the operator)

- The standalone bring-up OOMs and neither GPU nor CPU placement fits (→ note,
  recommend B, continue).
- The local runtime is left broken / a standalone server won't start and can't
  be cleaned up.
- A step would require a forbidden action (§3) — harness checkout, factory tick,
  target-repo write, deploy.sh, or modifying the deployed llama-swap.
- The dataset cannot reach ≥20 PRs or has no gate-RED cases.
- Two consecutive iterations with no new committed artifact (thrash).

## 6. Done = goal satisfied when

Step 1 (gate-guard) committed with green gates; the VRAM-fit gate is recorded;
≥25 labeled PRs replayed; `open-model-config-spike-results.md` committed with a
per-PR table + the three metrics + a clear A-vs-B recommendation per the decision
rule; and the winning config's deploy-ready wiring committed. Nothing deployed,
nothing in production mutated.
