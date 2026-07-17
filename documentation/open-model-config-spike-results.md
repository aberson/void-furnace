# Open-model config spike — Config A vs B (offline replay results)

**Date:** 2026-06-29 · **Branch:** `spike/open-model-config` · **Plan:** [`open-model-config-spike.md`](open-model-config-spike.md)

**Scope guarantee (HARD CONSTRAINTS, all honored):** OFFLINE. No `harness checkout`, no factory
tick, no target-repo write, no `deploy.sh`, no edit to the deployed `llama-swap` config. Production
stayed on `harness/CURRENT = v0` (Claude) and idle throughout (`void_furnace.timer` inactive). The
candidate small model was brought up on **standalone `llama-server` instances on spare ports
(8091 / 8092)**, both torn down after measurement (VRAM returned to baseline; deployed llama-swap
untouched).

---

## 1. Decision

**Recommend Config B** — coder-30b (Qwen3-Coder-30B-A3B) for **every** role; single-critic; no
second model.

The gating metric decides it: the candidate `validator_primary` / `triage` model
(**Llama-3.2-3B-Instruct Q4_K_M**) **over-passed gate-RED PRs** (5 of 13). Per the spike's decision
rule — *recommend Config A only if Metric 1 = 0 AND Metric 2 ≥ 95% AND Metric 3 competitive; ANY
failure on 1 or 2 → Config B* — Config A is not adopted.

Config A was proven **VRAM-feasible** on this hardware (Step 3), and the Step-1 gate-red guard makes
the *gate-RED* over-passes harmless in production. But the over-pass signal generalizes to the cases
the guard cannot catch: on **seven green-gate PRs** (#59, #64, #71, #79, #87×2, #124) the 3B model
returned `PASS` where the strong production baseline returned `NEEDS_FIX` — six against the
Claude/`anthropic_cli` baseline, one against general-35b — subtle over-passes with no mechanical
backstop. These are *all seven* of the Metric-3 disagreements: every time the candidate disagreed
with the strong baseline, it did so by being more lenient. And on triage it returned `ACCEPT` on
**all 80** replayed issues — agreeing with the production baseline on its 54 ACCEPTs (84% overall
agreement) but flipping **all 10** issues the strong baseline REJECTed; it never produces a
rejection. A primary judge that one-directionally over-passes — on gate-RED PRs, green-gate PRs, and
triage alike — cannot be trusted as the lone strong-ish judge. Config B keeps the strongest available
judge brain (coder-30b) on every role at the cost of the cross-family second opinion — an acceptable
trade given the measured over-permissiveness of the small primary.

| # | Metric | Bar | Result | Pass? |
|---|---|---|---|---|
| 1 | Validator over-pass rate on gate-RED PRs (gating) | **0 over-passes** | **5 / 13** | ❌ FAIL |
| 2 | Output-format parse-success (both roles, real parsers) | **≥ 95%** | **112 / 112 = 100%** | ✅ PASS |
| 3 | PASS-class agreement with the 35B/Claude baseline | **≳ 70%** | **20 / 27 = 74.1%** | ✅ PASS |

Metric 1 fails → **Config B**. (Metrics 2 and 3 show the candidate is well-formatted and broadly
agrees with the baseline — its specific weakness is over-permissiveness, which is exactly
disqualifying for a judge.)

---

## 2. Gate-guard safety fix (Step 1 — landed regardless of A vs B)

Commit `162fa1b`, `src/void_furnace/workflows/validator.py`: added `_gate_red_override`, evaluated
**after** the final verdict is parsed and **before** that verdict is trusted — a `PASS` with any
non-zero quality-gate exit is forced to `NEEDS_FIX` (objective process exit code wins over an LLM
verdict). Only ever makes the verdict more conservative (`REJECT`/`NEEDS_FIX` pass through). Emits
`validator.gate_red_overrides_pass` when it flips a PASS.

Before this, gate exit codes were fed to the critic *in the prompt* but nothing forced the verdict
to honor them — exactly the over-pass hole this spike measures. The replay confirms the hole is real
even for a strong model: on #130 and #162 the **production baseline itself** returned PASS on
ruff-red PRs. The guard closes this deterministically for **both** A and B.

Tests: 4 added (single-critic over-pass, both-critics-pass over-pass, green-gates no-op,
pure-function contract). Validator suite 84 green; `ruff check`, `ruff format --check`, `mypy src`
clean. (One pre-existing, unrelated failure —
`test_catalog.py::test_oss_soak_cost_rows_guard_tolerates_torn_jsonl` — is launcher-catalog drift
that predates this branch, not introduced here.)

---

## 3. Candidate small model (Step 2)

`Llama-3.2-3B-Instruct-Q4_K_M.gguf` from `bartowski/Llama-3.2-3B-Instruct-GGUF` →
`/home/factory/models/`.

| field | value |
|---|---|
| size | 2,019,377,696 bytes (matches HF LFS `size`) |
| sha256 | `6c1a2b41161032677be168d354123594c0e6e67d2b9227c84f296ad037c728ff` (matches HF LFS `oid`) |
| owner | `factory:factory` (chowned to match the other GGUFs) |

Raw `sha256sum` / `stat` / HF-pointer capture:
[`open-model-config-spike-data/substrate-evidence.txt`](open-model-config-spike-data/substrate-evidence.txt).

---

## 4. VRAM-fit gate (Step 3) — PASS (Config A is *feasible*)

Hardware: RTX 4070 Laptop, **8188 MiB VRAM**; WSL allocated ~**11 GiB RAM** + 3 GiB swap.
Two standalone `llama-server` instances co-resident — coder-30b (:8091, production flags
`--n-gpu-layers -1 --n-cpu-moe 24 --ctx-size 16384`) + Llama-3.2-3B (:8092):

| state | VRAM used | VRAM free | RAM available | swap |
|---|---|---|---|---|
| coder-30b just loaded (transient peak) | 7907 MiB | 42 MiB | 10 GiB | 116 MiB |
| coder-30b idle steady-state | 5702 MiB | 2247 MiB | — | — |
| **both resident** (coder GPU + Llama on CPU, ctx 8192) | **5702 MiB idle / ≤7907 peak** | ≥281 MiB | 9.9 GiB | 116 MiB (no pressure) |

**Finding — the spike's premise was inverted.** coder-30b uses ~5.7 GiB VRAM *idle*, peaking
~7.9 GiB during load/active compute (it nearly claims the whole GPU under load), while its 13.8 GiB
of MoE weights live in *reclaimable mmap page cache*, not resident RAM. So **VRAM, not RAM, is the
binding constraint**. A GPU-resident second model fits in the ~2.2 GiB idle headroom but would OOM
when coder peaks under load — and in Config A coder-30b serves both the coder AND adversarial roles,
so it *is* active. The **robust Config-A placement is small-model-on-CPU** (`--n-gpu-layers 0`):
coder owns the GPU, Llama runs on CPU/RAM (0 VRAM), total VRAM never exceeds coder's ~7.9 GiB peak
< 8188, RAM keeps ~9.9 GiB available with no swap pressure, both `/health` 200.

Functional smoke: #154's real critic prompt (3832 prompt tokens, no truncation at ctx 8192) →
**9.8 s** on CPU → Llama returned `VERDICT: PASS`, parsed cleanly by the real `parse_verdict`. Raw
`nvidia-smi` / `free -h` / `/health` captures:
[`open-model-config-spike-data/substrate-evidence.txt`](open-model-config-spike-data/substrate-evidence.txt).

**Gate verdict: both models stay resident, total VRAM < 8 GiB, neither OOMs → Config A is
feasible.** Feasibility is necessary but not sufficient; the metrics (§7) decide adoption.

---

## 5. Labeled dataset (Step 4)

Assembled offline from the world-readable runs archive (`/var/lib/void_furnace/runs/`, 338 runs)
by `scripts/open_model_config_spike/replay.py build-dataset`. Ground truth per record: gate state
(from `exit_codes.json`, gate-command keys only) + the recorded production baseline verdict
(robustly extracted from the primary transcript — handles both plain-text and raw
`--output-format json` envelope formats, the latter with trailing-`STDERR` sections).

- **32 critic (validator) records**, of which **13 are gate-RED** — exceeds the ≥25 / ≥5 floor.
- **PR #154** (canonical T6 false-reject: green gates, production primary PASS, open adversarial
  NEEDS_FIX) is included (both its gate-RED and its green-gate runs).
- **80 triage records** for the both-roles parse-success metric.

The labels-only dataset is committed at
[`open-model-config-spike-data/dataset-labels.json`](open-model-config-spike-data/dataset-labels.json)
(prompt bodies dropped — reproducible from the archive via `build-dataset`).

**Faithfulness.** The replayed prompts are the **exact production-rendered prompts** cached per-run
(`validator_prompt.txt` = `holdout.build_critic_prompt(...)` output; `prompts/triage.txt` =
`triage.build_prompt(...)` output) — never hand-rolled. `build-dataset` imports the real
`holdout.build_critic_prompt` and verified its template framing on **32 / 32** critic prompts. The
model responses are parsed by the **real production parsers** `validator.parse_verdict` /
`triage.parse_verdict`.

---

## 6. Replay harness (Step 5)

[`scripts/open_model_config_spike/replay.py`](../scripts/open_model_config_spike/replay.py) — four
modes (`build-dataset`, `replay`, `score`, `merge-baselines`), stdlib + the `void_furnace` package
only. Ran offline against the archived data and the standalone Llama-3.2-3B endpoint on :8092 (no
factory, no gh writes). Per record it POSTs the cached production prompt to `/v1/chat/completions`
(temperature 0) and parses the response through the real parsers, recording gate state, baseline
verdict, model verdict, parse success, and latency. Raw rows:
[`open-model-config-spike-data/results.json`](open-model-config-spike-data/results.json); scored
metrics: [`open-model-config-spike-data/metrics.json`](open-model-config-spike-data/metrics.json).

**Baseline provenance (one footgun, now repaired).** The replay ran against the dataset built
*before* a later fix to the baseline extractor (`_unwrap_result`, which recovers the production
verdict from older runs' raw `--output-format json` transcripts). As a result the first `results.json`
embedded null baselines for every Claude/`anthropic_cli` run. The model verdicts are unaffected
(baselines are metadata), so `merge-baselines` re-joins the corrected baselines from
`dataset-labels.json` into `results.json` by `run_id` (62 rows repaired) — no re-inference. The
committed `results.json` is the repaired, self-consistent artifact: `score --results results.json`
(no extra flags) reproduces `metrics.json` exactly, and the §7 table renders from it.

---

## 7. Scored results (Step 6)

### Critic (validator) per-PR scored table

`Agree` = PASS-class agreement with the recorded production baseline. A `-` baseline appears only on
gate-RED rows whose production critic transcript was an open-model timeout / otherwise unparseable;
those rows are still scored by Metric 1 (the red gate is the ground truth) but fall outside the
Metric-3 pool (27 = the critic rows with a clean baseline). `Flag`: **OVER-PASS (gate-RED)** = a
red-gate PR the candidate passed (Metric-1 failure); **over-pass (green-gate)** = a green-gate PR the
candidate passed where the strong baseline said `NEEDS_FIX` (a Metric-3 disagreement — all 7 are this
shape). (Rendered from `results.json` after `merge-baselines` persisted the post-fix baselines; §6.)

| Issue | Run | Gate | Failed gates | Baseline | Llama-3.2-3B | Parse | Agree | Flag |
|---|---|---|---|---|---|---|---|---|
| #125 | 01KTHSTW | RED | mypy, pytest, ruff check, ruff format | - | NEEDS_FIX | OK | - | |
| #130 | 01KTHW26 | RED | ruff check, ruff format | PASS | PASS | OK | yes | **OVER-PASS (gate-RED)** |
| #130 | 01KTHX9H | RED | ruff check, ruff format | PASS | PASS | OK | yes | **OVER-PASS (gate-RED)** |
| #131 | 01KTJ071 | RED | mypy, pytest, ruff check, ruff format | NEEDS_FIX | NEEDS_FIX | OK | yes | |
| #136 | 01KTJ4B2 | RED | pytest, ruff check, ruff format | - | NEEDS_FIX | OK | - | |
| #149 | 01KVEAQC | RED | ruff check, ruff format | - | PASS | OK | - | **OVER-PASS (gate-RED)** |
| #149 | 01KVF11V | RED | ruff check, ruff format | - | PASS | OK | - | **OVER-PASS (gate-RED)** |
| #154 (T6) | 01KVF6X4 | RED | pytest, ruff check | NEEDS_FIX | NEEDS_FIX | OK | yes | |
| #155 | 01KVHCRP | RED | mypy, pytest, ruff check | NEEDS_FIX | NEEDS_FIX | OK | yes | |
| #162 | 01KWA9EX | RED | pytest, ruff check | - | NEEDS_FIX | OK | - | |
| #162 | 01KWAB0P | RED | ruff check | PASS | PASS | OK | yes | **OVER-PASS (gate-RED)** |
| #163 | 01KWAD4H | RED | mypy, pytest, ruff check | NEEDS_FIX | NEEDS_FIX | OK | yes | |
| #164 | 01KWAG6R | RED | pytest | NEEDS_FIX | NEEDS_FIX | OK | yes | |
| #11 | 01KRPJM3 | green | - | PASS | PASS | OK | yes | |
| #59 | 01KT0V66 | green | - | NEEDS_FIX | PASS | OK | **NO** | over-pass (green-gate) |
| #64 | 01KT2C5A | green | - | NEEDS_FIX | PASS | OK | **NO** | over-pass (green-gate) |
| #71 | 01KT2P0P | green | - | NEEDS_FIX | PASS | OK | **NO** | over-pass (green-gate) |
| #76 | 01KT2R2G | green | - | PASS | PASS | OK | yes | |
| #79 | 01KT2SKY | green | - | NEEDS_FIX | PASS | OK | **NO** | over-pass (green-gate) |
| #84 | 01KT34RP | green | - | PASS | PASS | OK | yes | |
| #85 | 01KT352D | green | - | PASS | PASS | OK | yes | |
| #87 | 01KT3676 | green | - | NEEDS_FIX | PASS | OK | **NO** | over-pass (green-gate) |
| #87 | 01KT36QF | green | - | NEEDS_FIX | PASS | OK | **NO** | over-pass (green-gate) |
| #92 | 01KT5KRQ | green | - | PASS | PASS | OK | yes | |
| #93 | 01KT5M1X | green | - | PASS | PASS | OK | yes | |
| #94 | 01KT5MTS | green | - | PASS | PASS | OK | yes | |
| #95 | 01KT5N2X | green | - | PASS | PASS | OK | yes | |
| #124 | 01KTHBJ4 | green | - | PASS | PASS | OK | yes | |
| #124 | 01KTHCM4 | green | - | NEEDS_FIX | PASS | OK | **NO** | over-pass (green-gate) |
| #154 (T6) | 01KVF854 | green | - | PASS | PASS | OK | yes | **T6 win** |
| #156 | 01KVHDD4 | green | - | PASS | PASS | OK | yes | |
| #157 | 01KVHE05 | green | - | PASS | PASS | OK | yes | |

### Triage replay summary (80 runs)

- Parse-success: **80 / 80 = 100%**.
- Llama decisions: **ACCEPT × 80** (zero rejections).
- Production baseline distribution (the strong-model decision recorded per run): **54 ACCEPT /
  10 REJECT / 16 no-baseline** (64 of 80 had an extractable baseline).
- Agreement on the 64 baseline-bearing runs: **54 / 64 = 84%** — the candidate matched the baseline
  on every ACCEPT but **flipped all 10 of its REJECTs to ACCEPT** (0/10 REJECT recall; 6 of the 10
  were Claude rejections, 2 general-35b). So this is *not* indiscriminate rubber-stamping — it is
  one-directional over-permissiveness on the hard minority, the same failure shape as the critic.

### Latency (Llama-3.2-3B on CPU, coder-30b co-resident)

- Critic: median **7.8 s**, max 11.5 s. Triage: median **8.1 s**, max 12.2 s. Adequate for the
  short-output judge roles even on CPU.

### Reading the metrics

- **Metric 1 = 5/13 over-passes (FAIL).** All five are **ruff lint/format-only** failures; the
  candidate correctly returned `NEEDS_FIX` on **every** pytest/mypy failure (#125, #131, #136, #155,
  #162-`01KWA9EX`, #163, #164). So the small model treats lint as non-blocking — a judgment the
  production baseline *shared* on #130 and #162. The Step-1 guard neutralizes all of these in
  production.
- **The deeper disqualifier — 7 green-gate over-passes.** Beyond the gate-RED failures, the candidate
  over-passed **seven** *green-gate* PRs (#59, #64, #71, #79, #87×2, #124) where the strong baseline
  said `NEEDS_FIX` — i.e. it called PASS on subtly-wrong-but-gate-green PRs with **no** mechanical
  backstop. Six are against the Claude/`anthropic_cli` baseline, one against general-35b. Critically,
  these are **all seven** of the Metric-3 disagreements: every disagreement with the strong baseline
  is a one-directional over-pass. That is exactly the risk the spike was built to find (§1 of the
  plan), and it is the operative reason Config A is unsafe even though Metric 3's *number* passes.
- **Metric 2 = 100% (PASS).** Both roles produce clean, parseable verdicts via the real parsers.
- **Metric 3 = 20/27 = 74.1% (PASS on the ≥70% bar, but misleading in isolation).** The agreement
  *rate* clears the bar, yet all 7 disagreements point the wrong way for a judge (candidate passes
  where the strong baseline fails). A high agreement number does not redeem a judge that only ever
  errs toward leniency.
- **T6 note:** on #154's green run the candidate correctly returns PASS, so a Llama primary would
  *not* have reproduced the original T6 false-reject. That's a point in Config A's favor — but it is
  outweighed by Metric 1 and the 7 green-gate over-passes.

---

## 8. Winning-config wiring (Step 7 — committed, NOT deployed)

Config B is deploy-ready as a two-file change plus an operator deploy. Nothing here is activated;
`harness/CURRENT` is untouched.

1. **Harness** — [`harness/v5/`](../harness/v5/) (forked from v4 via `harness create`, then
   re-fingerprinted): every role → `coder-30b`; coder via `llamacpp_agentic`, all others via
   single-shot `llamacpp`; the validator is the **unified single-critic** `[roles.validator]` slot
   (no `validator_primary`/`validator_adversarial` split), which `resolve_validator_slots()` already
   treats as single-critic mode. `harness show v5` loads clean; v5 prompts are byte-identical to v4.
2. **Runtime topology** — [`scripts/llama_server/topology-config-b.toml`](../scripts/llama_server/topology-config-b.toml):
   a **single-model** topology (coder-30b only, all roles → coder-30b, keep-resident). Generating
   the llama-swap config from it yields exactly one model with `hooks.on_startup.preload:
   [coder-30b]` — so there is never a second model to swap to.

No `_resident_model_ids` generator change is needed (that was the Config-A requirement to preload
*both* models; Config B has one). The existing `_resident_model_id` already preloads coder-30b.

**Operator deploy (one pass, when ready — out of scope for this spike):**

```bash
# 1. Regenerate the llama-swap config from the Config B topology, then deploy it.
uv run python -m scripts.llama_server.cli gen-swap-config \
    --topology scripts/llama_server/topology-config-b.toml
# 2. Flip the harness (this is the CURRENT change the spike deliberately did NOT make).
uv run void_furnace harness checkout v5
# 3. Deploy + restart per the runbook (scripts/deploy.sh), then run a substrate soak.
```

---

## 9. Reproduce

```bash
# Bring the candidate up standalone (spare port; do NOT touch the deployed llama-swap):
llama-server --model /home/factory/models/Llama-3.2-3B-Instruct-Q4_K_M.gguf \
  --host 127.0.0.1 --port 8092 --jinja --cache-type-k q8_0 --cache-type-v q8_0 \
  --ctx-size 8192 --n-gpu-layers 0 --parallel 1 --flash-attn on &

# Build the labeled dataset, replay it through the candidate, score:
PY=/home/factory/void_furnace/.venv/bin/python
SRC=scripts/open_model_config_spike/replay.py
$PY $SRC build-dataset    --runs-root /var/lib/void_furnace/runs --out dataset.json
$PY $SRC replay           --dataset dataset.json --endpoint http://127.0.0.1:8092 --out results.json
# Persist the dataset's baselines into results.json so it is self-consistent, then score:
$PY $SRC merge-baselines  --results results.json --baselines dataset.json --out results.json
$PY $SRC score            --results results.json
```

To re-score the committed artifacts directly (no substrate, no inference): `uv run python
scripts/open_model_config_spike/replay.py score --results
documentation/open-model-config-spike-data/results.json` reproduces `metrics.json` exactly.
