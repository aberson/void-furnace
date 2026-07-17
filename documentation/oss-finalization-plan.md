# Phase OSS — Finalization plan (public flip) — Config B / harness-v5 path

> **Status:** Revised 2026-06-29. **Pivoted to Config B / harness `v5`** — the no-cold-swap open
> runtime decided by the offline open-model-config spike
> ([`open-model-config-spike-results.md`](open-model-config-spike-results.md), commits
> `162fa1b`/`fb56477`/`e514ccf`). Config B = **coder-30b for EVERY role**, a single unified
> `[roles.validator]` critic (no second model), served by the single-model
> [`scripts/llama_server/topology-config-b.toml`](../scripts/llama_server/topology-config-b.toml).
> This **retires the v4 path** (coder-30b + general-35b, dual-critic): v4's coder-30b ↔ general-35b
> cold-swap on the 8 GB-VRAM box was the core problem (health-check 500s, ~7-min loads, spurious
> needs-human). One model brain = zero swaps.
>
> **T6 is now DOUBLE-COVERED and no longer the live blocker.** T6 was "the open adversarial critic
> false-rejects correct code" — the sole reason the v4 re-soak built but didn't auto-merge PR #154.
> (a) Code fix `#225` (`_adversarial_override_suppressed`, gates+primary win) is merged to master;
> (b) **structurally moot under Config B** — single-critic means there is NO adversarial critic to
> false-reject; the entire T6 combine path is dead code at runtime. The spike also landed a
> complementary deterministic gate-red guard (`validator.py::_gate_red_override`, `162fa1b`): a PASS
> on any non-zero quality-gate exit is forced to NEEDS_FIX, hardening the single critic against
> over-pass. **The coder is unchanged (coder-30b, the model that already built validated mergeable
> PR #154), so its quality evidence carries over and the v3/7B blockers (T1/T2/no_diff) stay dead.**
>
> **What still blocks public:** the spike was OFFLINE (replayed archived prompts; fired no tick,
> flipped no `CURRENT`). The flip gate is **unchanged and UNMET** — it still requires a **live
> v5/Config-B substrate soak** that auto-merges ≥1 calc seed cost-zero.
>
> **Substrate position (2026-06-29):** origin/master at `01d26d5`; the v5 deliverables
> (`harness/v5/` + `topology-config-b.toml` + the two validator guards) are on branch
> `spike/open-model-config` only (HEAD `e514ccf`, 3 commits ahead, **unmerged**). Substrate at
> `~94b18b4` (behind). v5 must land on master before Step 2 can deploy it.

---

## Where we are

| Item | State |
|---|---|
| Open **coder** on coder-30b | **PROVEN** — v4 re-soak #2 built + self-corrected PR #154, all 6 gates green + primary PASS, zero-OAuth. coder-30b is unchanged under Config B, so this carries over. |
| **Config B decision (open runtime = v5)** | **LOCKED** ([`open-model-config-spike-results.md`](open-model-config-spike-results.md)) — coder-30b every role, single-critic; `harness/v5/` + `topology-config-b.toml` committed (NOT deployed, NOT CURRENT). |
| T3 (coder output fails ruff) | RESOLVED (`af8bd51`) — confirmed live |
| V1 (validator killed by #32 idle-shutdown) | RESOLVED operationally (hold a foreground WSL shell every soak) |
| **T6 (open adversarial false-rejects)** | **RESOLVED + OBVIATED** — code fix `#225` merged AND structurally moot under Config B single-critic (no adversarial critic exists). |
| v3 / 7B path (T1 plan-blob, T2 code quality) | ABANDONED — superseded; kept in-tree as config only. |
| v4 path (coder-30b + general-35b, dual-critic) | RETIRED — superseded by Config B/v5 (its cold-swap was the core problem). Kept in-tree as config only. |
| Snapshot tooling (Steps 5–6 below) | READY + runtime-agnostic — `verify` exited 0 on the 2026-06-03 curation; needs a re-run at current HEAD. |

**The flip gate (unchanged criteria):** ≥1 calc seed produces a PR that **auto-merges** on open
models, `cost.json` shows `usd=0.0` / provider `llamacpp*`, and `oss-soak-blockers.md` is emptied.
T6 used to be the sole reason this stayed open; with T6 resolved+obviated under Config B, the only
thing left is to **actually run a live v5 soak and observe the auto-merge** — no live tick has ever
run on v5.

---

## The path to public (v5 / Config B)

### Step 0: Land the Config-B deliverables to master
- **Status:** TODO
- **Problem:** `harness/v5/`, `scripts/llama_server/topology-config-b.toml`, and the two validator
  guards (`162fa1b` gate-red guard + the spike report/data) live on branch
  `spike/open-model-config` only. The substrate deploy (Step 2) pulls from origin/master, so the v5
  payload must be on master first. The 3 spike commits apply cleanly atop `01d26d5` (branched from
  current master; no rebase needed).
- **Type:** code (PR) — agent opens, operator merges.
- **Done when:** `harness/v5/` + `topology-config-b.toml` + the validator guards are on origin/master.
- **Depends on:** none.

### Step 1: Fix T6 — gates+primary win on the open path
- **Status:** DONE (2026-06-29). **NOTE:** still correct + harmless, but under Config B's
  single-critic design the T6 combine path no longer executes at all — this fix is now
  belt-and-suspenders (it protects the v1/Claude dual-critic path and any future dual-critic config).
- **Problem:** `workflows/validator.py` combined the two critics with an unconditional "adversarial
  non-PASS overrides primary PASS" rule. On the v4 re-soak, `validator_adversarial` (coder-30b)
  returned NEEDS_FIX on PR #154 — a `divide(nan,0)` ordering claim disproven by the 85 passing tests
  AND `validator_primary` PASS — and that lone false verdict blocked the auto-merge.
- **Type:** code
- **Issue:** #225 (CLOSED)
- **Produces:** `_adversarial_override_suppressed(adversarial_assignment, gate_outputs)` (open
  provider + all-gates-green ⇒ a lone adversarial non-PASS is advisory, not an override; logged
  `validator.adversarial_advisory_open` + surfaced in the PR comment) + 3 regression tests. Plus the
  spike's complementary `_gate_red_override` (`162fa1b`): a PASS on any non-zero gate exit ⇒
  NEEDS_FIX (logged `validator.gate_red_overrides_pass`), + 4 tests.
- **Done when:** regression tests pass; full `pytest -q` green; `mypy src`/`ruff` clean; holdout test
  unchanged. (Met.)
- **Depends on:** none.

### Step 2: Deploy to substrate
- **Problem:** Substrate is at `~94b18b4`. origin/master (with Step 0's v5 payload + T6 fix + the
  already-landed T3 fix `af8bd51`, v4 timeout fix `efb1510`, OMR/Phase-J/iteration-report) must land
  before the re-soak. The harness deploy-conflict pattern may trigger (memory
  `project_harness_deploy_conflict`): if `git pull` aborts because autoresearch forked `harness/`,
  back up the colliding `harness/vN/`, `git checkout -- harness/lineage.json`, `rm` the colliding
  `vN/`, then re-deploy via the launcher Deploy button (NOT a manual pull — the private-repo pull
  needs the GH token deploy.sh injects via systemd-run EnvironmentFile).
- **Type:** operator
- **Issue:** #212  (folds in #215 — the old separate "deploy Steps 2–3" step)
- **What to run:**
  ```powershell
  wsl -d Ubuntu -u root -- bash /home/factory/void_furnace/scripts/deploy.sh
  # Then Restart operator UI (deploy restarts void_furnace.service, not void_furnace_ui.service)
  ```
- **Done when:** `git -C /home/factory/void_furnace rev-parse HEAD` == origin/master HEAD
  (with `harness/v5/` present); factory service running.
- **Depends on:** 0, 1

### Step 3: 3rd re-soak — the flip gate (v5 / Config B, zero-OAuth)
- **Problem:** `harness checkout v5`, **regenerate the llama-swap config from the single-model
  topology** (`gen-swap-config --topology scripts/llama_server/topology-config-b.toml` so only
  coder-30b is resident — no second model to swap to), `CLAUDE_CODE_OAUTH_TOKEN` unset, ≥2 real
  `void_furnace_calc` calc seeds, with a **foreground WSL shell held** (V1/#32). Observe triage →
  coder → validator → **auto-merge** on ≥1 seed. Under Config B the validator is **single-critic**
  (coder-30b), so there is no adversarial critic and T6 cannot recur — a validated PR (gates green +
  critic PASS) should auto-merge. Record per-role provider from telemetry (must be
  `llamacpp`/`llamacpp_agentic`, never `anthropic_cli`). **First live validation of Config B:**
  coder-30b now also serves triage/validator/retro/replay — roles it has not been soaked on — so
  confirm it routes + parses + auto-merges cleanly across all of them.
- **Type:** wait
- **Issue:** #216
- **Produces:** updated `documentation/findings/oss-soak-findings.md` (v5 re-soak section) +
  **emptied** `oss-soak-blockers.md` if clean.
- **Done when:** ≥1 seed produces a PR that **auto-merges**; `cost.json` shows `usd=0.0` /
  provider `llamacpp*`; `oss-soak-blockers.md` is emptied.
- **Depends on:** 2
- **If blockers persist:** Step 4.

### Step 4: Escalation — if the re-soak finds a NEW blocker (conditional)
- **Problem:** Every soak to date has surfaced exactly one new blocker
  (B1→B2→T1→T2→T3→V1→T6) the unit suite didn't. If a **T7** appears: if it's an agent-fixable defect
  (combine/recovery/adapter bug, or a coder-30b-as-lone-critic over-pass not caught by the gate-red
  guard), fix it and re-soak; if it's a model-quality residual that can't clear without bigger
  hardware, record it as a **known limitation with operator sign-off** rather than blocking the flip
  indefinitely.
- **Type:** conditional
- **Condition:** `test -s documentation/findings/oss-soak-blockers.md`
- **Issue:** #217
- **Flags:** --reviewers code
- **Produces:** the fix + updated soak evidence, OR a signed-off known-limitation note.
- **Done when:** the Step 3 blocker class no longer reproduces in a bounded re-soak, OR is recorded
  as a signed-off known limitation; `oss-soak-blockers.md` emptied/updated.
- **Depends on:** 3

### Step 5: Rebuild + verify public snapshots
- **Problem:** The Step 16 curation pass (2026-06-03) exited 0, but the tree has moved far since
  (Phase OMR 7–14, Phase J, iteration-report, the T6 fix, the Config-B spike). Rebuild against
  current HEAD and re-verify. Manifest + verifier logic are unchanged; the builder/verifier are
  **runtime-agnostic**, so Config B / v5 needs no tooling change (the new `harness/v5/prompts/` ship
  as STUBS via the version-agnostic `[factory] harness/*/prompts/*.md` glob; `harness/v5/models.toml`
  + `topology-config-b.toml` ship publicly but carry no secrets — model aliases + localhost binds,
  same class as v0–v4).
- **Type:** operator (or agent dry-run — read-only tooling, no secrets)
- **Issue:** #180
- **What to run:**
  ```powershell
  # From void_furnace repo root on Windows:
  $snap_factory = "C:/Users/abero/tmp/snapshot-factory-$(Get-Date -Format yyyyMMdd)"
  $snap_calc    = "C:/Users/abero/tmp/snapshot-calc-$(Get-Date -Format yyyyMMdd)"

  uv run python scripts/build-public-snapshot.py --type factory `
      --src C:/Users/abero/dev/void_furnace --out $snap_factory

  uv run python scripts/build-public-snapshot.py --type calc `
      --src C:/Users/abero/dev/void_furnace_calc --out $snap_calc `
      --manifest C:/Users/abero/dev/void_furnace/snapshot-exclude.manifest

  uv run python scripts/verify-public-snapshot.py --type factory $snap_factory
  uv run python scripts/verify-public-snapshot.py --type calc    $snap_calc `
      --manifest C:/Users/abero/dev/void_furnace/snapshot-exclude.manifest
  ```
- **Done when:** both `verify` commands exit 0; eyeball the factory snapshot's `harness/*/prompts/`
  (incl. `harness/v5/prompts/`) to confirm STUBS not real prompts; confirm calc has no constitution
  docs and no dangling MISSION.md/FACTORY_RULES.md references; each snapshot has exactly 1 commit.
- **Depends on:** 3, 4

### Step 6: Create public repos + push (the flip)
- **Problem:** Publish both audited snapshots as fresh public GitHub repos.
- **Type:** operator
- **Issue:** #181
- **Open question:** public repo names (OQ1). Default: `aberson/void-furnace` (factory) +
  `aberson/void-furnace-calc` (target).
- **What to run:**
  ```bash
  # From each snapshot dir (Git Bash or WSL — no secrets needed):
  cd <snapshot-dir-factory>
  gh repo create aberson/void-furnace --public --source . --remote origin --push

  cd <snapshot-dir-calc>
  gh repo create aberson/void-furnace-calc --public --source . --remote origin --push
  ```
- **Final check:**
  ```powershell
  $pushed_factory = "C:/Users/abero/tmp/pushed-factory-$(Get-Date -Format yyyyMMdd)"
  $pushed_calc    = "C:/Users/abero/tmp/pushed-calc-$(Get-Date -Format yyyyMMdd)"
  gh repo clone aberson/void-furnace      $pushed_factory
  gh repo clone aberson/void-furnace-calc $pushed_calc
  uv run python scripts/verify-public-snapshot.py --type factory $pushed_factory
  uv run python scripts/verify-public-snapshot.py --type calc    $pushed_calc `
      --manifest C:/Users/abero/dev/void_furnace/snapshot-exclude.manifest
  ```
- **Done when:** both public repos exist and are visible at github.com/aberson/; private origins
  unchanged; final secret re-scan exits 0; the private substrate still pulls from the private origin.
- **Depends on:** 5

### Step 7 (separable decision): flip production to v5
- **Problem:** Publishing the snapshots does NOT require production to run open models — the public
  repos are snapshots, not the live substrate. But the original "harness flip" goal was to run
  **production** on open models. After Step 3 is clean, decide whether to also `harness checkout v5`
  on the substrate (making Config B CURRENT in production), independent of publishing. Down-side:
  open inference is far slower than OAuth/Claude (CPU-bound MoE; coder-30b's experts offload to RAM),
  so production throughput drops — a real operating-cost-vs-throughput tradeoff to weigh. (Config B
  removes the cold-swap penalty v4 carried, so it is the *cheaper* of the open options.)
- **Type:** operator (decide)
- **Issue:** _(mint if pursued)_
- **Done when:** decision recorded; if flipping, substrate `CURRENT=v5` + a brief monitored tick
  confirms open-loop production health (routing + one real build).
- **Depends on:** 3 (clean re-soak). Not a blocker for Steps 5–6.

---

## Ordering + time estimate

```
Step 0 (land v5 to master) ────────────────────────────────── PR open; operator merges
Step 1 (T6 fix) ──────────────────────────────────────────── DONE (#225)
Step 2 (deploy) ──────────────────────────────────────────── 15 min (operator)
Step 3 (3rd re-soak — flip gate, v5) ─────────────────────── ~1 hr (operator-attended, foreground shell)
  └─ if a new blocker: Step 4 (escalation) ──────────────── hours-to-half-day (code + re-soak)
Step 5 (snapshot rebuild + verify) ───────────────────────── 30 min (agent dry-run + operator final)
Step 6 (public repos + push — THE FLIP) ──────────────────── 30 min (operator)
Step 7 (optional: flip production to v5) ─────────────────── operator decision
```

Best case (Config B's single-critic clears the auto-merge, re-soak clean): **~half a day of attended
operator time** from here to public. Realistic case: budget for **one** Step-4 fix-and-re-soak loop —
the soak history (B1→…→T6) says a fresh blocker is more likely than not, and Config B newly routes
coder-30b to triage/validator/retro/replay (unsoaked roles).

---

## Superseded (kept for history)

- **v4 path (coder-30b + general-35b, dual-critic) — RETIRED 2026-06-29** by the open-model-config
  spike. v4's coder-30b ↔ general-35b cold-swap on the 8 GB-VRAM box was the source of the
  health-check 500s, ~7-min loads, and spurious needs-human escalations (the spike's "Config C is
  impossible" finding). Config B (v5) replaces it with coder-30b for every role + a single critic.
  `harness/v4` stays in-tree as a config; it is no longer the open-runtime target.
- **v3 / 7B path (T1 plan-blob, T2 code quality)** were v3/qwen2.5-coder:7b problems; they died with
  the v3 coder path. Do not re-open them against v5 — Config B's coder is coder-30b (30B, structured
  tool_calls), the same model that produced validated mergeable PR #154.
- The former Steps 2–3 (v3 wiring `b4f3abd` + v3 coder prompt restructure `c598451`, issues
  #213/#214) are moot for the flip. Issues #213/#214 are closeable as done-but-superseded.

---

## Reference

- Open-runtime config decision (Config B): [`open-model-config-spike-results.md`](open-model-config-spike-results.md)
- Full OSS history: `documentation/public-readiness-plan.md`
- Current soak blockers: `documentation/findings/oss-soak-blockers.md`
- Soak findings (re-soak sections): `documentation/findings/oss-soak-findings.md`
- OMR runtime (v4-era detail): `documentation/open-model-runtime-plan.md`
- Substrate invocation rules: `.claude/rules/substrate-invocation.md`
- Harness deploy conflict pattern: memory `project_harness_deploy_conflict`
- Validator combine-logic + gate-red guard: [`workflows/validator.py`](../src/void_furnace/workflows/validator.py) (`_adversarial_override_suppressed`, `_gate_red_override`)
