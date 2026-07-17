# Phase OSS Step 13 — open-model soak blockers

This file is **non-empty iff the soak surfaced a blocker** (loop can't produce a mergeable PR on open models / silent OAuth fallback / crash). Step 15's conditional predicate is `test -s documentation/findings/oss-soak-blockers.md` — non-empty here means Step 15 (fix + re-soak) must run. Empty/removed means the soak was clean.

---

## RECONCILIATION (2026-06-29) — runtime pivoted v4 → Config B / v5; T6 resolved + obviated

The open runtime pivoted from **v4** (coder-30b + general-35b, dual-critic) to **Config B / `harness/v5`** (coder-30b for EVERY role, single unified `[roles.validator]` critic) per the offline open-model-config spike ([`../open-model-config-spike-results.md`](../open-model-config-spike-results.md)). Net effect on this blocker list:

- **T6 (open adversarial critic false-rejects) — RESOLVED + OBVIATED.** (a) code fix `#225` (`_adversarial_override_suppressed`, gates+primary win) merged to master; (b) **structurally moot under Config B** — single-critic means there is NO adversarial critic to false-reject (the T6 combine path is dead code at runtime). T6 can no longer recur on the v5 path.
- The spike also landed `validator.py::_gate_red_override` (`162fa1b`): a PASS on any non-zero gate exit ⇒ NEEDS_FIX — backstops the lone coder-30b critic against over-pass.
- **This file deliberately stays NON-EMPTY** (so the Step-3/Step-15 predicate still reads "gate UNMET"): the spike was OFFLINE and **no live v5/Config-B soak has run**. **PROVEN:** coder-30b builds a validated mergeable PR (#154). **UNPROVEN (what the next soak must show):** the loop **auto-merges** end-to-end on Config B, and coder-30b as the lone judge across triage/validator/retro/replay (roles it has not been soaked on) routes + parses cleanly, zero-OAuth. **A clean v5 soak empties this file.**
- The v4 and v3 blocker sections below are HISTORY (both runtimes retired). The next soak is a **v5/Config-B** soak.

---

Status (updated after the **2026-06-19 OMR v4 re-soak #2**, T3 fix `af8bd51` deployed, foreground shell held): **the open loop produced a VALIDATED, mergeable PR — T3 and V1 are RESOLVED; one new blocker (T6) blocks the auto-merge.** coder-30b built PR **#154**, the validator caught a real bug (NEEDS_FIX), coder-30b **fixed it** (fix-pr), and the re-validation passed **all 6 gates** (`pytest` 85✓, `ruff check`✓, `ruff format`✓, `mypy`✓) with **validator_primary (general-35b) = PASS** — entirely on open models, zero-OAuth. The factory did NOT auto-merge it because **validator_adversarial (coder-30b) returned a FALSE NEEDS_FIX** (hallucinated a `divide(nan,0)` ordering bug that the 85 passing tests + the primary critic disprove); the combined verdict became NEEDS_FIX → the orchestrator went for a 3rd fix-pr → the convergence gate correctly escalated to needs-human. This file stays non-empty for **T6** (open adversarial-critic quality). Full analysis in [`oss-soak-findings.md`](oss-soak-findings.md). **PR #154 is mergeable now (primary-PASS, 85 tests) — a human can merge it.**

---

## v4 re-soak #2 (2026-06-19) — VALIDATED mergeable PR; only the open adversarial critic blocks auto-merge

### T3 — coder output fails ruff  [RESOLVED]
- Fixed by `af8bd51` (`_autoformat_changed_py` in `coder.run`: `uv run ruff format` + `ruff check --fix` on the coder's changed `.py` files before commit). **Confirmed live:** `coder.autoformatted` fired on both the build and the fix-pr; PR #154's `ruff format --check` = 0 (was 1 on #149) and `ruff check` = 0 after the fix.

### V1 — validator killed by WSL2 idle-shutdown (#32)  [RESOLVED (operationally)]
- The re-soak kept a foreground WSL shell open through the validator; the run completed (`meta.json ended_at` set, `exit_code: 0`, both critic transcripts present). Not a v4 defect — keep the foreground shell open every soak.

### T6 — open adversarial critic (coder-30b) FALSE-rejects correct code  [RESOLVED + OBVIATED — see reconciliation above]
- **Symptom:** on the re-validated PR #154 (all gates green, primary critic PASS), `validator_adversarial` (coder-30b) returned `VERDICT: NEEDS_FIX` claiming `divide(nan,0)` raises "divide by zero" instead of "not finite" — a bug the **85 passing pytest tests and the primary critic both disprove**. The combined verdict (ANY critic NEEDS_FIX → NEEDS_FIX) became NEEDS_FIX, so the PR wasn't merged. (This is the Step-11 "open critic below the Claude baseline" finding, observed live.)
- **Candidate fixes (design decision, not a one-liner):** (a) trust the gates + primary-PASS over a lone adversarial whose claimed bug is disproven by passing tests; (b) single-critic mode when running open (drops family-diversity); (c) a stronger adversarial model (hardware/key-gated). The convergence gate behaved correctly (it stopped a redundant 3rd fix-pr) — do NOT "fix" the convergence gate; the root cause is T6.

**Next (superseded by the reconciliation block at top):** T6 is now RESOLVED (`#225`) and OBVIATED (Config B single-critic). The next soak is a **v5/Config-B** soak, not a v4 soak. PR #154 stands as proof the open coder (coder-30b, unchanged under Config B) produces validator-passed, mergeable code.

---

## Re-soak (2026-06-05) — structural blockers resolved [v3 — superseded by v4 above]

- **B1 RESOLVED** by Step 15 (`ad74307`): lenient text-tool-call recovery in `ollama_agentic.py`. Validated live — the recovery fired 12+ times and the open coder drove a real edit→test→observe→fix agentic loop on `ollama/v3` with zero OAuth (e.g. #113/#114 wrote multiple real files).
- **B2 (NEW, found during the re-soak) RESOLVED** by `bcc2c65`: the open adapter writes files but never commits (the claude CLI self-commits); the coder workflow had no commit step → empty branch → `coder.create_pr_failed` "no commits between" (live: #114, clone HEAD == master with uncommitted files). Fix: `git.commit_all` wired into `coder.run` *before* the no-diff + size + protected-files guardrails (committing first is load-bearing — those checks are commit-based, so the protected-files allowlist was also being bypassed on the open path). Two adversarial reviews (FIX-FIRST → SHIP).

## Remaining blockers (model-quality / tuning — gate a clean re-soak)

### T1 — Coder "plan-without-acting" on some seeds
- **Symptom:** on some seeds (#112 ops) qwen2.5-coder:7b emits a `{"thoughts":…,"next_steps":…}` planning blob and stops with **zero tool calls** — nothing to recover, so `coder.no_diff`. Deterministic per-seed at temperature 0.
- **Candidate fix:** a loop-level nudge ("you described a plan but called no tool — now execute it with write_file/run_bash") and/or a coder-prompt restructure (the v3 prompt is byte-identical to the Claude prompt). See `documentation/investigations/open-model-improvements/coder.md`.

### T2 — Code quality below the merge gate
- **Symptom:** even when the coder builds (#113/#114), the 7B's output has real bugs (e.g. ran `python -m unittest` without installing the `src/`-layout package → `ModuleNotFoundError`, couldn't self-correct in 8 iterations). A produced diff is not yet a *mergeable* one.
- **Candidate fix:** prompt hints (src-layout / `PYTHONPATH=src` / editable install), test-feedback into the loop, or a stronger open coder (Qwen3-Coder-30B / DeepSeek-V3.2 — hardware/key-gated). See the coder investigation doc.

**Next:** a third re-soak after the deploy of `bcc2c65` should produce ≥1 real **PR** on open models (the structural blockers are gone); whether it's *mergeable* depends on T1/T2.

---

## B1 — All-open coder produces no diff (tool calls emitted as text; `tool_calls: 0`)  [RESOLVED — see above]

- **Role/model:** `coder` = `ollama_agentic` / `qwen2.5-coder:7b` (harness `v3`).
- **Symptom:** `coder.no_diff` on 100% of attempts (#104, #105 ×2, #106 multiple); coder exits 0 (false success); no PR ever opens; downstream roles (validator/retro/replay) never run.
- **Root cause:** the 7B emits its `write_file` invocation as plain-text JSON in `model_content`; the `ollama_agentic` adapter only executes structured `tool_calls` (count 0) → ends the loop, writes nothing. Evidence: run `01KTB4AACAZ67ENYTHPFV2Y1TN` `transcripts/coder.log`.
- **Gate impact:** hard fail of the Step 13 done-when ("≥1 seed builds end-to-end on open models"). Routing/zero-OAuth/zero-cost criteria PASSED (see findings N1/N2); this is the sole blocker.
- **Candidate fix (Step 15):** lenient tool-call extraction in the `ollama_agentic` adapter — when structured `tool_calls` is empty, parse + execute a JSON tool-call blob from `model_content`. Alternatives: edit-block/diff output format, or a stronger-tool-calling open coder (re-benchmark). Then re-soak with `CURRENT=v3` + OAuth unset until a calc seed builds with no blockers.
