# Phase OSS Step 13 — open-model soak findings

> **UPDATE (2026-06-05 re-soak):** the "NO-GO" verdict below was the *first* soak (2026-06-04). The Step 15 parse fix was then validated live and a second structural blocker (the workflow never committed the open adapter's work) was found + fixed. Current status + remaining tuning blockers are in [`oss-soak-blockers.md`](oss-soak-blockers.md) § "Re-soak (2026-06-05)". The analysis below stands as the first-soak record.

> **UPDATE 2 (2026-06-18, OMR v4 re-soak):** pivoted the coder off v3's 7B (which kept failing on quality) to **`harness/v4`** (all-llamacpp: coder → `llamacpp_agentic`/coder-30b, non-coder → `llamacpp`/general-35b). **Result: the open coder NOW BUILDS** — coder-30b produced a real, functionally-correct, near-mergeable PR (#149). Flip still HELD, but on a *ruff-hygiene gap + a #32-killed validator*, not on coder capability. Full record in § "v4 re-soak (OMR)" immediately below.

> **UPDATE 3 (2026-06-29, open-model-config spike — OFFLINE):** the runtime decision pivoted **off v4** onto **Config B = `harness/v5`** (coder-30b for *every* role, a single unified `[roles.validator]` critic, single-model topology). v4's coder-30b↔general-35b cold-swap was the core problem. This was an **OFFLINE** spike — no tick, no live soak — so it **does NOT advance the flip gate**. Full record in § "Open-model-config spike (Config B / harness-v5)" immediately below.

## Open-model-config spike (Config B / harness-v5) — 2026-06-29

**Nature: OFFLINE spike — no tick fired, no `CURRENT` flipped, no live soak run.** This is a *runtime-architecture decision* record, not a soak record. It changes which config the *next* soak targets; it does **not** advance the flip gate, which remains UNCHANGED and UNMET.

**Decision artifact:** [`../open-model-config-spike-results.md`](../open-model-config-spike-results.md) (branch `spike/open-model-config`, commits `162fa1b` / `fb56477` / `e514ccf`).

### Verdict — runtime pivots v4 → Config B (`harness/v5`); flip still HELD

The OFFLINE A-vs-B spike **retires v4** in favor of **Config B = `harness/v5`**:

- **Config B = one model brain.** **coder-30b serves EVERY role**, with a **single unified `[roles.validator]` critic** (no second model), served by `scripts/llama_server/topology-config-b.toml` (single-model topology).
- **WHY (the core problem v4 could not solve):** v4's coder-30b↔general-35b **cold-swap** on the 8 GB-VRAM box caused health-check 500s, ~7-min model loads, and spurious `needs-human` escalations. Config B has **zero swaps** — one model stays resident.
- **T6 (open adversarial critic false-rejects correct code) is now DOUBLE-COVERED:** code fix **#225** (merged to master) **AND** structurally **moot under Config B** — with a single unified critic there is no separate adversarial critic to false-reject.
- **The coder is UNCHANGED:** still coder-30b — the exact model that produced the validated, near-mergeable PR **#154** in the v4 re-soak — so its build-quality evidence **carries over**, and the dead v3/7B blockers (T1/T2/`no_diff`) stay dead.

### Why this does NOT advance the flip gate

The spike fired **NO tick, flipped NO `CURRENT`, and ran NO live soak**. `harness/v5` is committed on branch `spike/open-model-config` **only** — it is **NOT on master, NOT deployed, NOT CURRENT** (repo `harness/CURRENT=v1`; substrate `=v0`). The **flip gate is UNCHANGED and UNMET**: it still requires a **LIVE v5/Config-B substrate soak** that auto-merges ≥1 calc seed cost-zero and empties [`oss-soak-blockers.md`](oss-soak-blockers.md).

### Next soak

A **v5 / Config-B substrate soak** (single-model topology via `scripts/llama_server/topology-config-b.toml`), replacing the previously-planned v4 re-soak as the flip-gate run. Canonical flip-gate plan: [`../oss-finalization-plan.md`](../oss-finalization-plan.md) (already reconciled to the v5 path).

---

## v4 re-soak (OMR) — 2026-06-18

**Config:** factory HEAD `efb1510`, `harness/CURRENT=v4` (all-llamacpp via llama-swap), `CLAUDE_CODE_OAUTH_TOKEN` **unset**. Substrate WSL2 Ubuntu, 8 GB VRAM / 11 GB RAM.
**Iteration:** `iteration_id=9`; target seed **#145** (ops).
**Operator-attended start; the session then idled ~6 h and WSL2 idle-shutdown (#32) SIGTERM'd the in-flight validator** — production was left on v4/OAuth-unset until a later manual restore.

### Verdict — coder PROVEN; flip still HELD (different, smaller blockers)

The all-llamacpp v4 loop **resolved the v3 B1 coder blocker decisively**: coder-30b emits **structured tool calls** (the text-recovery path never fired) and produced a complete, correct deliverable. PR **#149** opened on the target. The remaining gaps are **ruff hygiene** (auto-fixable) and a **#32-killed validator** (infrastructure) — *not* "the open model can't build."

### What worked (live evidence)

- **Routing:** every role resolved to llamacpp under v4, zero OAuth — `role=triage/coder/validator_primary provider=llamacpp[_agentic] harness_version=v4`. **`validator_adversarial → coder-30b`, NOT deepseek** (`default=deepseek/deepseek-chat` overridden) — the #220 unified-validator-slot + M5 routing fix confirmed live.
- **Coder (coder-30b, `llamacpp_agentic`):** wrote `src/void_furnace_calc/ops.py` (Decimal add/subtract/multiply/divide, bool-first `TypeError("numeric")`, divide-by-zero + non-finite `ValueError` — HI-1/HI-2 correct) **and** `tests/test_ops.py`, all via structured `write_file` calls; ran gates; committed (the B2 `commit_all` fix), pushed, opened PR #149.
- **Gates on PR #149** (validator `exit_codes.json`, run `01KVEAQCHRGRGWPG2532J8KTB4`): `pytest -q` **0 ✓**, `mypy src` **0 ✓**, `ui-smoke.sh` 0 ✓, `uv sync` 0 ✓.

### Remaining blockers (v4)

- **T3 — coder output fails ruff.** `ruff check .` **= 1** and `ruff format --check .` **= 1** on PR #149 (trailing whitespace + unformatted; one harmless dead-code branch in `_parse_numeric`). The implementation is correct; coder-30b just never runs ruff before finishing → the PR is not *clean*-mergeable. **Fix (cheap, deterministic):** run `ruff format` + `ruff check --fix` on the coder's changed files in `coder.run` before the gates/commit (a workflow auto-fix is more robust than a prompt instruction). This is the Step-6 escalation work to make the *next* re-soak produce a clean PR.
- **V1 — validator verdict lost to #32.** The validator ran the gates, then stalled mid–general-35b critic call: `meta.json ended_at:null`, empty `transcripts/`. Root cause: WSL2 idle-shutdown SIGTERM'd the long run (the foreground-shell requirement). No verdict → PR #149 was neither merged nor escalated. **Not a v4 defect.** The re-soak must keep a foreground WSL shell open; general-35b's ~11-min critic latency makes the validator the slowest, most #32-exposed role.

### Performance note

Brutally slow on this box (CPU-bound MoE, experts offloaded to CPU): triage ~11.6 min, the coder's first turn ~17 min (cold-swap + large-prompt prefill), warm turns ~1–9 min, full coder build ~46 min. A single seed (triage→coder→validator) is ~45–90 min — functional but marginal for throughput. The per-turn `timeout_s=1200` (OMR Step 7 + the `efb1510` triage/retro raise) is load-bearing: triage cleared at ~11.6 min where the prior 360s ceiling killed it.

### Evidence index (v4 soak)

- Coder run `01KVE82X4F751D6TFCT3FB7KSV` (#145 → PR #149): `clone/src/void_furnace_calc/ops.py` + `clone/tests/test_ops.py`; `coder.committed_worktree committed=True` (14:38:11 local).
- Validator run `01KVEAQCHRGRGWPG2532J8KTB4` (PR #149): `exit_codes.json` (gates above), `meta.json` (`ended_at:null` — #32 kill), empty `transcripts/`.
- Journal soak window `Jun 18 13:37–14:38` local.

---

## First soak record (v3, 2026-06-04/05) — below


**Soak run:** 2026-06-04 (evening, local `-0700`) / 2026-06-05 ~05:28–05:35 UTC
**Substrate:** WSL2 Ubuntu, factory HEAD `94b18b4`, `harness/CURRENT=v3` (all-open), `CLAUDE_CODE_OAUTH_TOKEN` **unset**
**Iteration:** `iteration_id=9`; target `aberson/void_furnace_calc` seeds #104 (ops), #105 (cli), #106 (ui), #107 (test/HI-5)
**Operator-attended.** Production restored to v1/OAuth/paused after the run (verified).

## Verdict (go/no-go)

**NO-GO** on the all-open `v3` config as an autonomous builder — the open coder cannot produce a diff (Blocker B1 below). **But the routing layer is fully de-risked:** every role that ran resolved to its open provider with zero OAuth, zero cost, and zero fallback — the Step 12.5 (M5) wiring is validated live, resolving the blocker that aborted the *first* soak attempt. The public flip stays **HELD**.

The strict done-when ("≥1 calc seed *builds* end-to-end on open models") was **not met** because no diff was ever produced, so no PR opened. The done-when's other half ("no role fell back to `anthropic_cli` or R8") **was met**.

---

## Blockers

### B1 — All-open coder produces no diff: emits tool calls as text, adapter sees `tool_calls: 0`

The `coder` role (`ollama_agentic` / `qwen2.5-coder:7b`) emitted `coder.no_diff` on **100% of attempts** across all seeds it reached (#104, #105 ×2 via `recovery.case1`, #106 multiple). Each run **exits 0** (false success) — it is not crashing or timing out, it is "succeeding" with no file written, so the loop never opens a PR.

**Root cause (run `01KTB4AACAZ67ENYTHPFV2Y1TN`, issue #106, `transcripts/coder.log`):**

```
===== ITERATION 1: model turn =====
model_content: {"name": "write_file", "arguments": {"path": "src/void_furnace_calc/ui.py", "content": "...streamlit code..."}}
tool_calls: 0
(no tool calls -> model considers task done)
```

The 7B model writes its `write_file` invocation as **plain-text JSON in the message body** rather than as a structured Ollama tool-call. The `ollama_agentic` adapter only acts on structured `tool_calls`; it sees zero, concludes the task is done, writes nothing, and returns a no-diff. The model *believes* it wrote the file; the adapter never executed the write. (The generated code is plausible-looking — the failure is purely the call format, not reasoning.) Cost-ledger `output_tokens` for coder runs ranged 100–1141, confirming the model *did* generate substantial content that was discarded.

**Impact:** Hard gate failure — the all-open loop cannot produce a mergeable PR, and because no PR opens, the downstream roles (validator_primary/adversarial, retro, replay) never run, so their open-model routing could not be exercised this soak.

**Fix hypotheses for Step 15 (in rough order of effort/leverage):**
1. **Lenient tool-call extraction in the `ollama_agentic` adapter** — when structured `tool_calls` is empty, parse a JSON tool-call blob out of `model_content` and execute it. Mirrors the defense-in-depth pattern in `feedback_llm_strict_output_format_recency` (pair strict instruction with a lenient parser). Lowest effort, most likely to unblock.
2. **Prompt/format change** — steer the coder toward an edit-block / unified-diff output format the adapter parses directly, rather than relying on the model's native tool-calling (7B tool-calling is unreliable).
3. **Different open coder** — a model with stronger native tool-calling. Higher cost; re-benchmark per Step 11 methodology.

This blocker is recorded machine-checkably in [`oss-soak-blockers.md`](oss-soak-blockers.md) so Step 15's conditional predicate fires.

---

## Tuning (quality below bar but workable — none observed end-to-end)

None reachable this soak. The coder blocker (B1) halts the pipeline before any validator/critic/retro quality signal is produced, so there is no end-to-end quality data to categorize as "below bar but workable." The Step 11 benchmark already records every open role except triage as below the Claude baseline (validator −3.3, retro −5.9, replay −5.3, coder −5.3); those remain *predicted* tuning concerns but were **not** independently observed in this soak because the loop never reached them.

---

## Notes (observed, not blocking)

- **N1 — Routing PROVEN for triage + coder.** Journal `harness.model_resolved` lines: `role=triage provider=ollama model_id=qwen2.5:7b-instruct-q4_K_M harness_version=v3` and `role=coder provider=ollama_agentic model_id=qwen2.5-coder:7b harness_version=v3`, across issues #104/#105/#106. No `Not logged in`, no `harness.current.fallback`. The M5 wiring (Step 12.5) does what it claimed on the live substrate.
- **N2 — Zero-cost confirmed in telemetry.** Every cost-ledger row in the soak window (`cost_ledger.jsonl`, ts `2026-06-05T05:29Z`+) is `usd_signal: 0.0` with `provider: ollama`/`ollama_agentic`. **Zero `anthropic_cli` rows** during the soak. The pre-soak rows (≤ `2026-06-04T22:43Z`, incl. the *first* failed soak's 9-token `anthropic_cli` triage stubs) are cleanly separated by the provider field.
- **N3 — Downstream roles unverified.** validator_primary, validator_adversarial, retro, replay never executed (no PR to validate, no iteration boundary reached). Their open-model routing is wired (per the v3 manifest + the M5 resolver unit tests) but **unproven on the substrate**. A re-soak after B1 is fixed should confirm them.
- **N4 — `recovery.case1.stranded_in_progress` fired** on #105 after `coder.no_diff`, re-dispatching the coder — the recovery loop behaves correctly; it just re-feeds the same broken coder. Expected, not a defect.
- **N5 — OAuth-unset precondition is real.** Doctor's `claude` check failed cleanly with OAuth unset and passed again after restore — confirming the zero-OAuth gate genuinely removes the Anthropic path (so any accidental `anthropic_cli` routing would fail loudly, not silently succeed).

---

## Evidence index (persisted on substrate)

- **Journal:** `journalctl -u void_furnace.service` (soak window `Jun 04 22:28–22:35` local) — dispatch + `harness.model_resolved` + `coder.no_diff` lines.
- **Cost ledger:** `/var/lib/void_furnace/telemetry/cost_ledger.jsonl` — soak rows from `2026-06-05T05:29:16Z`.
- **Coder transcript (root cause):** `/var/lib/void_furnace/runs/01KTB4AACAZ67ENYTHPFV2Y1TN/transcripts/coder.log` (+ `meta.json` exit 0, duration 38.5s; `coder_prompt.txt`).
- **Other coder runs (all no-diff):** `01KTB43RXEPVGW5K8PJNC3YCRE` (#104), `01KTB46XBS8BE2B463E2VSDBRZ` / `01KTB481P66B2EKWCK6P6MRZ6S` (#105), `01KTB4AACAZ67ENYTHPFV2Y1TN` / `01KTB4BY3G7FG7ECH209C2NBK0` / `01KTB4DC9FTDXN3FEEJEATZ104` (#106).
