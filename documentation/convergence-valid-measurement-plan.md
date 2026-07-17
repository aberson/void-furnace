# Phase CV — Convergence & Valid Measurement

**Status:** IN PROGRESS — automated span SHIPPED 2026-07-06 (Steps 1-11 + 12-prep, each carrying `**Status:** DONE`; 12 checkpoint commits fc68780..21f55b4 on master, issues #263-#274 closed). Operator/wait/conditional Steps 12-17 (#275-#281: A1 migration, substrate smoke, re-soak, judges, thesis prep/run, conditional bake-off) remain PENDING — nothing is deployed or flipped, and the live WSL inference path + production posture are UNCHANGED (all Phase CV code is dark/off-path until the operator deploys + flips). Authored 2026-07-06 from the 2026-07-05/06 approach audit + three follow-up investigations.
**Position:** follows Phase RG (readiness gate, Steps 1-5 shipped dark, Step 6 soak round 1 concluded 0-for-4). This phase's re-soak (Step 14) is the continuation and proof point of RG Step 6 — do not run RG Step 6 separately.

## 1. What This Feature Does

Fixes the factory's dominant failure class — convergence escalations, shown by substrate forensics to be substantially **self-inflicted** (a progress-blind convergence gate that de facto caps every PR at one fix round, a fix-feedback channel that discards all deterministic gate evidence, and a critic that misreported gate state in 3/3 inspected verdicts) — then rebuilds the measurement surfaces to satisfy the new workspace measurement-validity rule, migrates inference off WSL2's failure modes, pre-registers a numeric open-runtime flip gate, and re-runs the readiness-gate soak against that gate. A conditional model bake-off runs only if the fixed factory still misses the gate. Motivation: soak round 1 (2026-07-06) went 0-for-4, but PR #199 was escalated while 85/85 tests passed with one ruff line remaining, and PR #200 burned its fix budget on byte-identical stale feedback — both diagnosed factory bugs, not model-capability ceilings.

## 2. Existing Context

- **Pipeline:** triage → readiness gate (`VF_READINESS_GATE`, dark→armed) → coder (llamacpp_agentic, harness v5 Config B: coder-30b for every role, zero-OAuth) → validator (gates + LLM verdict + refute pass) → bounded fix-pr loop → merge or escalate. Substrate: WSL2 Ubuntu + systemd, RTX 4070 Laptop 8GB VRAM, host 15.5GB DDR5-5600.
- **Convergence gate** (`orchestrator.py:1114-1163`, threshold `policy.py:98` = 0.80): difflib ratio between the **cumulative** `git diff master HEAD` of the last two distinct-HEAD coder runs (`_recent_coder_run_diffs`, `orchestrator.py:994-1111` — HEAD-SHA dedupe added 2026-07-04 for the no_diff false-trip). A 10-line fix on a 202-line PR scores ~0.99 **by construction**, so escalation is structurally guaranteed at the second fix-pr pick. Preserve the fail-closed HEAD-dedupe semantics documented in that function's docstring — two real regressions live there.
- **Fix feedback** (`coder.py:348-424` `_fetch_prior_critic_feedback`): the coder's fix prompt receives exactly `VERDICT: X\nREASON: <first line>` from the latest validator comment (marker-filtered, HTML-escaped). Deterministic gate evidence (exit codes, pytest summary, ruff findings) exists in the run dir but never reaches the coder. `MAX_FIX_ATTEMPTS = 2` (`coder.py:87`); `CODER_TIMEOUT_S = 1200` is a fixed constant (`coder.py:83`) that ignores harness `params.timeout_s`.
- **Validator guards:** gate-red override forces NEEDS_FIX on any red gate (`validator.py:184-216`); reject-invariant downgrades REJECT→NEEDS_FIX (`validator.py:219-260`); refute pass fact-checks a lone open critic's non-PASS **only when ALL gates are green** (`validator.py:1525-1530`) — skipped in the #199 round-2 hallucination because one unrelated ruff gate was red. PR #240's lesson stands: no regex auto-downgrades; every downgrade goes through the fact-check.
- **Soak round 1 evidence (2026-07-06):** #195 ops — coder made a correct responsive fix from prose (6 pytest fails→0), then the critic hallucinated test failures on the 85/85-green result (omitting the real remaining ruff UP007) and the gate escalated `convergence_0.99`. #196 cli — readiness enrichment worked (admitted; twin seed #194 had merged), then two agentic no_diff fix rounds, the second against byte-identical stale feedback (head unchanged → validator never re-ran) → `FIX_BUDGET_EXHAUSTED`. #197/#198 correctly gate-escalated at intake, zero coder cost. DB: 26/30 recorded escalations are `convergence_*` (0.86-1.00; several 1.00s predate the 36f98fb dedupe fix).
- **Benchmarks:** coder suite diff-scores with no_diff force-0 (`benchmark/runner.py:298-383,542-549`, commit 358e57b) — the positive exemplar. But all 5 role suites assemble prompts via `{{key}}` substitution (`runner.py:213-231`) that production prompts never used (single-brace placeholders; payload appended at `runner.py:255-258`), and nothing aborts when the harness loader silently serves the R8 fallback snapshot (no `FALLBACK_VERSION` check anywhere in `src/void_furnace/benchmark/` — grep-verified 2026-07-06). Governing rule: `dev/.claude/rules/measurement-validity.md` (G1-G5 gap list with anchors in project memory `feedback_measurement_validity.md`).
- **Inference substrate:** llama.cpp official releases now ship prebuilt Windows CUDA binaries (b9878, 2026-07-05: `llama-b9878-bin-win-cuda-12.4-x64.zip` + cudart); llama-swap installs via winget. The factory's adapters resolve their endpoint from `assignment.params` (`models/llamacpp.py:144-173` — `endpoint`/`base_url` override, default `127.0.0.1:8080`), so repointing is a models.toml params change. A1's value is **reliability** (no VM-recycle model reload, no from-source CUDA, no 12GB-vmmem contention), NOT RAM capacity (15.5GB host ≈ 0-2GB delta vs the WSL cap).
- **Idle judges:** `governance_verdicts` and `ui_verdicts` tables have zero production rows ever (Phase OMR Steps 10/11 shipped the judges; they never fired in anger).
- **Launcher:** `src/void_furnace_launcher/` 1,867 LOC + 2,746 test LOC + 100-entry catalog; usage log `.run-history.yaml` exists (cap 200, `runner.py:248-249`) but its only consumer (MRU sort) is dead code; 58/100 entries unused in the last window; 28 entries belong to 6 shipped-phase categories. Skills `vf-launcher-organize` and `package-uat` live in-repo at `.claude/skills/`.

## 3. Scope

**In:** convergence-gate reform; deterministic red-gate evidence in fix feedback; verdict-vs-gates cross-check + refute precondition reform; stale-feedback/no_diff fix-round handling; hygiene (checks-fetch quiet, escalate-path verdict rows, `params.timeout_s` for coder); measurement gaps G1-G4; launcher freeze + pruning loop; flip-gate pre-registration + scope-freeze clause; A1 native-Windows inference migration; substrate smoke; re-soak rounds against the pre-registered gate; judges run-once-in-anger; thesis test; conditional v6 bake-off.

**Out:** kids-math-game #1 (separate parallel track, built directly with Claude Code in its own repo — NOT gated on this plan); Stage A2 VPS migration (deferred; trigger = attended-soak pain persists after A1); RG Step 7 decomposition (SHELVED per `documentation/investigations/readiness-gate/04-decomposition-investigation.md`); switchboard multi-judge panel (Phase 3); any new observability/launcher/publishing/judge features (scope freeze, §6-D7).

**Companion changes outside this repo** (applied directly by the operator's session, not build steps, because they live in the `dev` workspace repo): substrate-smoke check added to `/plan-review` + `/plan-wrap` skills; one-line meta-tooling clause in `dev/CLAUDE.md` Working rules. G5 (no `harness checkout` without a diff-scored bench of the exact candidate config) is already codified in `dev/.claude/rules/measurement-validity.md`.

## 4. Impact Analysis

| File | Change Type | Reason | Verified |
|---|---|---|---|
| `src/void_furnace/orchestrator.py` | modify | Step 1: gate compares per-round delta + deterministic progress reset | Read 2026-07-06: gate at :1148-1163, `_recent_coder_run_diffs` :994-1111 (docstring documents 2 prior regressions to preserve); sole caller of `_check_escalation_ceilings` is the fix-pr pick path |
| `src/void_furnace/policy.py` | extend | Step 1: new progress-reset constants alongside `CONVERGENCE_SIMILARITY_THRESHOLD` | Read: threshold at :98 with cost/time ceilings :96-97 |
| `src/void_furnace/workflows/validator.py` | modify | Steps 2, 3: machine red-gate evidence section in verdict comment; refute precondition reform; contradiction cross-check | Read: `_gate_red_override` :184-216, `_reject_to_needs_fix` :219-260, `_REASON_LINE_RE` :284, checks fetch :1019-1023, `(no checks reported)` :1772-1773, refute precondition :1525-1530 |
| `src/void_furnace/workflows/coder.py` | modify | Steps 2, 4, 5: thread gate-evidence into fix prompt; unchanged-head skip; provider-accurate no_diff message; respect `params.timeout_s` | Read: `_fetch_prior_critic_feedback` :348-424 (returns 2-line string; marker filter + `_sanitize_reason` defenses to preserve), `CODER_TIMEOUT_S` :83, `MAX_FIX_ATTEMPTS` :87 |
| `src/void_furnace/github.py` | modify | Step 5: `get_pr_checks` treats gh's no-checks non-zero exit as `[]` | Read: :250-264 already guards non-list; the raise happens in `_gh_json` on non-zero exit, caught at validator.py:1021 as warning |
| `src/void_furnace/readiness/gate.py` | extend | Step 5: record `readiness_verdicts` row on escalate path AFTER label swap | Read: :700-704 documents the intentional no-row idempotency rationale (row on still-accepted issue → picker dispatches rejected work); record-after-swap preserves it |
| `src/void_furnace/benchmark/runner.py` | refactor | Steps 6-9: fallback-abort; production prompt assembly (delete `{{key}}`/payload-append); deterministic expected_outcome scoring; anchors + k≥3 judges | Read: `_resolve_prompt_template` :199-210 returns `""` on missing prompt; `_apply_substitutions` :213-231; payload append :255-258; grep `FALLBACK_VERSION` in `src/void_furnace/benchmark/` = 0 hits |
| `src/void_furnace/benchmark/cli.py` | modify | Step 6: abort before run when harness snapshot is the R8 fallback | Investigation-verified (run call ~:187); re-confirm at build time |
| `src/void_furnace/benchmark/judge.py` | modify | Step 9: parse-failure-rate threshold; k≥3/median sampling | Investigation-verified: parse-fail→0.0-and-continue ~:255-263 |
| `harness/benchmarks/*.yaml` (5 suites) | modify | Steps 7-9: fix false `{{...}}` header contract; anchor entries; expected_outcome activation | Investigation-verified: headers claim `{{...}}` recognition (coder.yaml:11-12, triage.yaml:9-12); prompts use single braces (grep `{{` in harness/v1/prompts = 0) |
| `src/void_furnace_launcher/app.py`, `icon_catalog.py`, `runner.py` | delete/modify | Step 10: remove edit form + icon picker + dead MRU (~700 src LOC); raise history cap 200→1000 | Investigation-verified: cap at runner.py:248-249 (grep'd); `load_last_run_map` imported only by tests; sidebar already directs hand-editing catalog.yaml (app.py:855) |
| `tests/test_void_furnace_launcher/` (3 files) | delete | Step 10: tests of deleted UI (~600 LOC) | Investigation-verified: test_app_icon_picker.py 288, test_icon_catalog.py 190, test_add_command_form.py 121 |
| `.claude/skills/vf-launcher-organize/`, `.claude/skills/package-uat/` | extend | Step 10: history-cross-reference dead-entry flagging; phase/issue tag requirement | Glob-verified 2026-07-06: both live in-repo |
| `harness/v5/models.toml` | extend | Step 12: `endpoint=` param per role pointing at the Windows llama-server | Read (frontier investigation): adapters resolve endpoint from params (`models/llamacpp.py:144-173`) |
| `scripts/llama_server/` | extend | Step 12-prep: Windows llama-swap config + scheduled-task + verify script | Existing dir (topology-config-b.toml:26-48 read) |
| `documentation/readiness-gate-plan.md` | extend | Step 11: cross-reference — RG Step 6 concludes via this plan's Step 14 | Grep'd: RG plan Steps 1-7 (own numbering; no collision — this plan numbers independently per house convention) |

New tests throughout; existing tests that assert current gate/feedback behavior will need updating — treat response-shape-assertion diffs as suspect per `dev/.claude/rules/code-quality.md` § wire-shape audits.

## 5. New Components

- **Gate-evidence renderer** (validator side): pure function `GateOutput list → markdown section` (commands, exit codes, pytest short-summary tail, ruff findings) embedded in the validator comment under a stable heading the coder-side parser extracts. Zero model calls, holdout-safe (gate outputs are critic-side artifacts, never coder artifacts).
- **Progress detector** (orchestrator side): compares the last two validator runs' deterministic evidence (red-gate count / pytest fail count from run-dir artifacts) for the convergence gate's reset input.
- **Benchmark anchor fixtures**: frozen known-good + known-garbage response pairs per role suite + ordering gate test.
- **Null-baseline thesis entry**: a 2000-token-prompt first-draft generator/fixture for the thesis test's control arm.
- **Windows inference kit** (`scripts/llama_server/windows/`): llama-swap YAML, scheduled-task XML, install+verify PowerShell script (downloads pinned llama.cpp release, probes `/props` and a `--jinja` tool_calls round-trip).
- **Flip-gate registration** (doc): pre-registered numeric criterion + scope-freeze clause (this file §6-D6/D7 + RG plan cross-ref).

## 6. Design Decisions

- **D1 — Delta diffs + deterministic progress reset (Step 1).** The gate keeps its shape (cheap, local) but compares the per-round *delta* (diff between consecutive distinct HEADs) instead of cumulative branch diffs, and NEVER escalates when deterministic evidence improved between the last two validator runs (red-gate count or pytest fail count decreased). Alternatives considered: raising the 0.80 threshold (still structurally wrong for small fixes on large PRs); removing the gate (loses true-stall detection; time/cost ceilings alone are slower). Preserve the fail-closed HEAD-dedupe (two documented regressions).
- **D2 — Deterministic evidence beats prose (Steps 2-3).** The critic's prose is demonstrably unreliable (3/3 misreports); gate outputs are ground truth. So: (a) the coder's fix prompt carries the machine-rendered red-gate section verbatim; (b) when REASON contradicts a green gate (claims a test failure while pytest exited 0), the refute pass runs even if an unrelated gate is red — reforming the all-green precondition at `validator.py:1525-1530` while honoring the PR #240 lesson (no regex auto-downgrade; contradiction only *triggers the fact-check*, never decides). This is the fix-round analogue of the proven readiness spec-enrichment (calc#193→#194).
- **D3 — Don't spend budget on stale feedback (Step 4).** A fix pick whose PR head is unchanged since the feedback was posted would re-run against byte-identical input; skip the dispatch and route to the exhaustion path instead. Rationale: #196 burned 1 of its 2 attempts this way.
- **D4 — Measurement fixes before any measurement-consuming step.** G1/G2 are prerequisites for the thesis test (Step 16) and bake-off (Step 17); sequencing enforces the measurement-validity rule instead of trusting it.
- **D5 — A1 before re-soak.** Operator decision 2026-07-06: the re-soak runs on the more reliable inference topology; A1 carries its own tool_calls verification gate so a bad Windows build cannot masquerade as a convergence regression. Round 1 is not a baseline worth preserving (its failures are diagnosed bugs).
- **D6 — Pre-registered flip gate (operator decision 2026-07-06):** *the open-runtime flip (harness CURRENT → v5) requires: both admitted archetypes (ops, cli) auto-merge zero-OAuth AND both escalation archetypes (ui, identity) escalate at intake with no PR, across TWO consecutive soak rounds.* Written here before the re-soak runs; the re-soak is scored against this sentence, not vibes.
- **D7 — Scope freeze:** no new observability, launcher, publishing, or judge *features* anywhere in void_furnace until D6 clears twice. Bug fixes and this plan's steps exempt.
- **D8 — Judges: run once in anger (operator decision 2026-07-06).** During the re-soak, run each idle judge CLI once against a real soak PR; keep what returns a sane verdict, park what doesn't. Converts scenery into evidence or deletion at ~1h cost.
- **D9 — Bake-off is conditional and last.** Only if the fixed factory misses D6. Candidates: Qwen3-Coder-REAP-25B-A3B (drop-in expert-prune of the incumbent; Q3-class ~11GB or Q4_K_M 15.1GB), then Qwen3.6-35B-A3B UD-Q2_K_XL 12.3GB (requires ≥May-2026 llama.cpp rebuild; avoid CUDA 13.2). Feasibility gates before quality scoring: VRAM peak < 8188 MiB, decode ≥ 10 tok/s (must fit the 1200s coder budget), structured tool_calls via `--jinja`. **Exclusion rule (recorded so future frontier checks don't re-litigate): dense >20B models are memory-bandwidth-infeasible on this rig (8GB VRAM / DDR5-5600 ≈ 3-6 tok/s) — Devstral Small 2 ruled out; revisit only on ≥16GB-VRAM hardware.**

## 7. Build Steps

### Step 1: Convergence-gate reform — delta diffs + deterministic progress reset
- **Type:** code
- **Status:** DONE (2026-07-06)
- **Problem:** The convergence gate (`orchestrator.py:1148-1163`) compares cumulative branch diffs, so a small responsive fix on a large PR scores ~0.99 by construction and escalates the second fix pick — it escalated PR #199 while 85/85 tests passed. Compare per-round delta diffs instead, and never escalate when the last two validator runs' deterministic evidence improved (red-gate count / pytest fail count decreased). Preserve the fail-closed HEAD-dedupe semantics and both documented regressions in `_recent_coder_run_diffs`.
- **Issue:** #263
- **Flags:** --reviewers code
- **Produces:** modified `_check_escalation_ceilings` / `_recent_coder_run_diffs` + progress detector reading run-dir validator artifacts; constants in `policy.py`; tests.
- **Done when:** unit tests replay (a) the #195 shape (large PR, small responsive fix, improving pytest counts) → NO escalation; (b) a true stall (near-identical delta, no deterministic improvement) → escalates; (c) the 2026-06-01 self-compare and 2026-07-04 no_diff regressions still pass.
- **Depends on:** none

### Step 2: Machine-rendered red-gate evidence in the fix loop
- **Type:** code
- **Status:** DONE (2026-07-06)
- **Problem:** The coder's fix prompt receives only `VERDICT + one-line REASON` (`coder.py:348-424`); deterministic gate evidence never reaches it — the #199 coder never heard about the one remaining ruff UP007 finding. Render a machine-generated section (gate commands, exit codes, pytest short-summary tail, ruff findings file:line) into the validator comment under a stable heading, and thread it through `_fetch_prior_critic_feedback` into the fix prompt. Keep the marker filter + sanitization defenses; sanitize the evidence block the same way.
- **Issue:** #264
- **Flags:** --reviewers code
- **Produces:** gate-evidence renderer in validator; extraction + injection in coder; tests.
- **Done when:** integration test through the production callers (per `code-quality.md`): a red-gate validator verdict produces a fix-dispatch coder prompt containing the exact gate commands, exit codes, and findings.
- **Depends on:** none

### Step 3: Verdict-vs-gates contradiction check + refute precondition reform
- **Type:** code
- **Status:** DONE (2026-07-06)
- **Problem:** The v5 critic misreported gate state in 3/3 inspected verdicts (incl. hallucinating test failures on an 85/85-green run), and the refute pass was skipped because it requires ALL gates green (`validator.py:1525-1530`). When a NEEDS_FIX REASON contradicts a green gate (e.g. claims a test failure while pytest exited 0), run the refute fact-check even if an unrelated gate is red. Contradiction detection only *triggers* the fact-check — never auto-downgrades (PR #240 lesson).
- **Issue:** #265
- **Flags:** --reviewers code
- **Produces:** contradiction detector + reformed refute precondition; tests.
- **Done when:** unit tests: hallucinated-failure-on-green-pytest with one red lint gate → refute pass invoked; genuine red-gate NEEDS_FIX → untouched; refute BOGUS on the contradiction path drops the verdict exactly as the existing green-path does.
- **Depends on:** 2 (shares the deterministic-evidence plumbing)

### Step 4: Stale-feedback skip + fix-round no_diff handling
- **Type:** code
- **Status:** DONE (2026-07-06)
- **Problem:** #196 burned its second (final) fix attempt against byte-identical feedback because a no_diff first fix left the PR head unchanged, so the validator never re-ran. Skip dispatching a fix when the PR head SHA is unchanged since the feedback comment was posted (route to the exhaustion/escalation path with attempts context instead). Fix the stale "claude CLI rejected file-write permission" comment heuristic (v5 coder is `llamacpp_agentic`, not the claude CLI) and persist the agentic adapter's actual no_diff reason into the run dir for later diagnosis.
- **Issue:** #266
- **Flags:** --reviewers code
- **Produces:** unchanged-head guard in the fix-pick path; provider-accurate messaging; no_diff diagnostics persisted; tests.
- **Done when:** unit test: unchanged-head fix pick is not re-dispatched and the issue routes to the exhaustion path; message text reflects the actual coder provider.
- **Depends on:** 1 (both touch the fix-pick path)

### Step 5: Hygiene — checks-fetch quiet, escalate-path verdict rows, coder timeout param
- **Type:** code
- **Status:** DONE (2026-07-06)
- **Problem:** Three small items. (a) `gh pr checks` exits non-zero on a no-CI target, raising through `_gh_json` and logging `validator.checks_fetch_failed` every validate tick — catch the no-checks case in `github.py:get_pr_checks` and return `[]` at info level. (b) The readiness gate records no `readiness_verdicts` row on INTRACTABLE/BLOCKED escalation (`gate.py:700-704`) — record one AFTER the successful label swap (preserving the documented idempotency rationale: no row may ever exist on a still-accepted issue). (c) `CODER_TIMEOUT_S=1200` is fixed (`coder.py:83`) and ignores harness `params.timeout_s` — resolve it the way triage/retro do, with the constant as fallback.
- **Issue:** #267
- **Flags:** --reviewers code
- **Produces:** three small fixes + tests.
- **Done when:** no-CI target validate produces no warning; escalate path writes a verdict row post-swap (test asserts row exists AND label is no longer accepted); v5 `params.timeout_s` for the coder role is honored in a unit test.
- **Depends on:** none

### Step 6: G2 — benchmark fallback-abort
- **Type:** code
- **Status:** DONE (2026-07-06)
- **Problem:** Nothing stops a benchmark from running against the R8 fallback harness snapshot or an empty prompt template — the exact silent-invalidation that poisoned Windows runs. Abort with a clear error when `harness.current().version == FALLBACK_VERSION` or when a resolved role template is empty.
- **Issue:** #268
- **Flags:** --reviewers code
- **Produces:** guards in `benchmark/cli.py` + `runner.py`; tests.
- **Done when:** bench invocation under an unset `VF_REPO_ROOT` (fallback snapshot) exits non-zero with an actionable message; a normal run is unaffected.
- **Depends on:** none

### Step 7: G1 — production prompt assembly in the benchmark runner
- **Type:** code
- **Status:** DONE (2026-07-06)
- **Problem:** Suite prompts are assembled via `{{key}}` substitution (`runner.py:213-231`) that production prompts never used — substitutions never land and the payload is appended as a raw block (`runner.py:255-258`), so every role suite benchmarks a non-production prompt shape. Route each role's prompt through the production builders (`triage.build_prompt`, `coder.build_prompt`, `holdout.build_critic_prompt`, etc.), delete the `{{}}`/payload-append path, and correct the false `{{...}}` contract in the 5 suite YAML headers. Re-freeze suite expectations afterward.
- **Issue:** #269
- **Flags:** --reviewers code
- **Produces:** runner refactor + suite YAML updates + tests asserting the bench prompt equals the production builder's output for a sample entry per role.
- **Done when:** for each role, a test proves bench prompt == production `build_prompt(...)` output; no `{{` handling remains in the runner.
- **Depends on:** 6

### Step 8: G3 — deterministic expected_outcome scoring for verdict roles
- **Type:** code
- **Status:** DONE (2026-07-06)
- **Problem:** Every suite entry carries `expected_outcome`, but it is only consulted for coder BLOCKED refusals — triage/validator/retro scores are pure LLM-judge rubric prose. Parse each verdict-role transcript with the production `parse_verdict` and score deterministically against `expected_outcome` (accuracy as the primary metric), demoting the LLM rubric to a secondary signal. Template: `scripts/open_model_config_spike/replay.py:405-411`.
- **Issue:** #270
- **Flags:** --reviewers code
- **Produces:** deterministic scoring path + per-suite accuracy output; tests.
- **Done when:** a synthetic suite run scores triage/validator entries by production-parsed verdict vs expected_outcome, with the judge score reported separately.
- **Depends on:** 7

### Step 9: G4 — anchor calibration + judge robustness
- **Type:** code
- **Status:** DONE (2026-07-06)
- **Problem:** No metric in the repo has anchor fixtures; judge parse-failure records 0.0 and continues, silently dragging means; single-sample judges scored the same build 10 and 5. Add a frozen known-good + known-garbage response pair per suite with a gate test asserting `score(good) > score(garbage)`; add a parse-failure-rate threshold that fails the run; sample judges k≥3 and take the median.
- **Issue:** #271
- **Flags:** --reviewers code
- **Produces:** anchor fixtures per suite; parse-rate gate; k-sampling in `benchmark/judge.py`; tests.
- **Done when:** the anchor ordering test exists per suite and a simulated always-unparseable judge fails the run instead of returning 0-mean scores.
- **Depends on:** 8

### Step 10: Launcher freeze + pruning loop
- **Type:** code
- **Status:** DONE (2026-07-06)
- **Problem:** The launcher app is done — but it carries ~700 src LOC of in-app edit form + icon picker (redundant: the sidebar directs hand-editing catalog.yaml), dead MRU code, ~600 LOC of tests for those, and no expiry process for the 58/100 unused entries (28 in shipped-phase categories). Delete the edit/icon-picker UI + `icon_catalog.py` + `load_last_run_map` + their 3 test files; raise the `.run-history.yaml` cap 200→1000 (`runner.py:248-249`); add a history-cross-reference step to `.claude/skills/vf-launcher-organize/SKILL.md` (flag never-run entries + shipped-phase categories for archival — flag for operator review, never auto-delete); require a phase/issue tag on new entries in `.claude/skills/package-uat/SKILL.md`.
- **Issue:** #272
- **Flags:** --reviewers code
- **Produces:** ~1,300-line deletion PR + cap raise + two skill-file updates.
- **Done when:** launcher test suite green after deletions; app renders and spawns (AppTest); organize skill documents the history-driven flagging step.
- **Depends on:** none

### Step 11: Flip-gate pre-registration + scope-freeze + RG cross-reference
- **Type:** code
- **Status:** DONE (2026-07-06)
- **Problem:** The flip decision has no written numeric criterion (the V1 sign-off failure mode). Record D6 verbatim in this plan and in `documentation/readiness-gate-plan.md` Step 6 (marking RG Step 6 as concluded-via-CV-Step-14), plus the D7 scope-freeze clause, plus the D9 dense->20B exclusion rule.
- **Issue:** #273
- **Flags:** --reviewers code
- **Produces:** doc edits only.
- **Done when:** both plan docs carry the identical gate sentence; RG plan no longer implies an independent Step 6 re-run.
- **Depends on:** none

### Step 12-prep: Windows inference kit
- **Type:** code
- **Status:** DONE (2026-07-06)
- **Problem:** Author the A1 artifacts: Windows llama-swap YAML mirroring `runtime/llama-swap.yaml` (Config B single-model, `:8080`, `--jinja`, ctx 16384, kv q8_0, tuned `n_cpu_moe`), scheduled-task XML (boot, run-whether-logged-on), and an install+verify PowerShell script that downloads the pinned llama.cpp Windows CUDA 12.4 release, installs llama-swap via winget, copies the GGUF to NTFS (never serve via `\\wsl$`), and probes `/props` + one `--jinja` structured tool_calls round-trip. Add the `endpoint=` params to `harness/v5/models.toml` roles (documented, commented-out until Step 12 flips them, so the WSL path keeps working).
- **Issue:** #274
- **Flags:** --reviewers code
- **Produces:** `scripts/llama_server/windows/` kit + models.toml comments + a short runbook section.
- **Done when:** script passes shellcheck-equivalent lint + dry-run mode; unit test covers the models.toml endpoint-resolution path (adapter already supports it — `models/llamacpp.py:144-173`).
- **Depends on:** none

### Step 12: A1 migration — inference native on Windows
- **Problem:** Execute the kit on the Windows host: install binaries, register the boot task, start llama-server natively, verify the tool_calls probe, flip the `endpoint=` params in the deployed harness, stop the WSL llama-swap service, and confirm one factory tick resolves `provider=llamacpp` against the Windows endpoint with structured tool_calls. Keep the WSL R8a keep-alive installed (the factory itself stays in WSL). Do not run while a soak is active.
- **Type:** operator
- **Issue:** #275
- **Flags:**
- **Produces:** live native-Windows inference serving the factory (no code artifacts — authored in Step 12-prep).
- **Done when:** verify script green; one tick's journal shows the Windows endpoint + `tool_calls` structured (not text-leaked); WSL llama-swap disabled.
- **Depends on:** 12-prep

### Step 13: Substrate smoke gate (Tier 1)
- **Problem:** Steps 1-5 change the orchestrator/validator/coder seams — exactly the class where unit-green has failed three times before (`substrate-testing.md`). Deploy to the substrate, run doctor, seed ONE issue whose first coder attempt yields a red-gate PR, and watch one full fix cycle: validator comment carries the new gate-evidence section, coder fix prompt contains it, convergence gate does not fire on the responsive fix, stale-feedback skip does not misfire. 60-minute attended smoke, no mocks.
- **Type:** operator
- **Issue:** #276
- **Flags:**
- **Produces:** smoke evidence (journal excerpts + PR comment) attached to the issue; no code.
- **Done when:** one real fix cycle observed end-to-end with all four new behaviors visible; any failure loops back to the offending step before Step 14.
- **Depends on:** 1, 2, 3, 4, 5, 12

### Step 14: Re-soak rounds against the pre-registered gate
- **Problem:** Re-run the RG Step 6 soak on the fixed factory: reseed the 4 archetypes fresh, gate ON, v5/zero-OAuth, and score against D6 verbatim (2/2 admitted auto-merge + 2/2 intake escalations, two consecutive rounds). If a round misses, write `documentation/findings/cv-flip-gate-miss.md` with the per-seed forensics (which mechanism failed: gate, feedback, critic, coder capability) before any further iteration.
- **Type:** wait
- **Issue:** #277
- **Flags:**
- **Produces:** soak evidence + verdict vs D6; the miss-findings file when applicable.
- **Done when:** two consecutive clean rounds (→ flip gate CLEARED; proceed to flip decision outside this plan) OR a documented miss with per-seed root-cause classification.
- **Depends on:** 11, 13

### Step 15: Idle judges — run once in anger
- **Problem:** `governance_verdicts` and `ui_verdicts` have zero production rows. During/after a Step 14 round, run `void_furnace governance-judge run` and `void_furnace ui-judge run` once against a real soak PR. Keep a judge iff its verdict row is sane (correct table row, plausible verdict, no crash); park the other on a branch (removal PR is follow-up work, not this phase).
- **Type:** operator
- **Issue:** #278
- **Flags:**
- **Produces:** ≥1 production row per judge or a recorded park decision.
- **Done when:** both judges have either a production verdict row or a written keep/park decision in the issue.
- **Depends on:** 14

### Step 16-prep: Thesis-test fixtures
- **Type:** code
- **Problem:** Author the thesis test's control arm and run config: a null-baseline fixture (the calculator seeds answered by a single 2000-token-prompt first draft, diff-captured), plus bench configs for the 2×2: harness v5 vs v1, readiness-gate-on vs off, over the frozen suites, diff-scored, resolved via `harness.resolve_assignment` (G5).
- **Issue:** #279
- **Flags:** --reviewers code
- **Produces:** null-baseline fixture + thesis run configs + doc section defining the pass condition (`wiki/why-void-furnace.md`'s own sentence: the harness must beat the null draft, and vN must not regress vs v(N-1)).
- **Done when:** configs validate; null-baseline fixture generates and diff-scores locally.
- **Depends on:** 7, 9

### Step 16: Run the thesis test
- **Problem:** Execute the 2×2 thesis test on the substrate. Note: the v1 arm needs OAuth restored temporarily (`secrets.env.preSoak` backup, per `current.md` teardown notes); restore, run, then return to the soak posture. Record results against the pre-registered pass condition.
- **Type:** operator
- **Issue:** #280
- **Flags:**
- **Produces:** the first-ever vN-vs-v(N-1)-vs-null loop-quality comparison; results table in `documentation/findings/`.
- **Done when:** all four arms + null baseline scored with the G1-G4-fixed bench; verdict sentence written (gates doing work: yes/no, with numbers).
- **Depends on:** 16-prep, 14

### Step 17: Conditional v6 coder bake-off
- **Problem:** Only if the fixed factory misses the flip gate: bake off REAP-25B-A3B (drop-in; Q3-class ~11GB and/or Q4_K_M 15.1GB) and Qwen3.6-35B-A3B UD-Q2_K_XL (requires ≥May-2026 llama.cpp rebuild; avoid CUDA 13.2) against the incumbent re-run as anchor in the SAME bench run. Feasibility gates before quality scoring: VRAM peak < 8188 MiB with tuned `n_cpu_moe`, decode ≥ 10 tok/s, structured tool_calls via `--jinja`. Candidates wired as real harness vN configs resolved via `harness.resolve_assignment` (G5) — no hand-typed model flags.
- **Type:** conditional
- **Condition:** test -f documentation/findings/cv-flip-gate-miss.md
- **Issue:** #281
- **Flags:** --reviewers code
- **Produces:** bake-off results + a v6 harness config iff a challenger beats the anchor on the diff-scored suite AND passes all feasibility gates.
- **Done when:** results table with anchor comparison; winner (if any) committed as `harness/v6/` with the D9 exclusion rule noted.
- **Depends on:** 9, 14

## 8. Risks and Open Questions

| Item | Risk | Mitigation |
|---|---|---|
| Gate reform loosens escalation | Longer stuck loops burn wall-clock/cost | time_ceiling_3600s + cost ceiling + MAX_FIX_ATTEMPTS still bound every loop; Step 1 keeps true-stall detection |
| Gate-evidence section as injection surface | Repo text (test names, ruff output) flows into the coder prompt | Same sanitization as REASON (HTML-escape); evidence is factory-generated, marker-scoped |
| Refute-precondition reform re-opens PR #240 hole | Auto-downgrade of genuine semantic REJECTs | Contradiction only *triggers* the fact-check; the refute model still decides; REJECT-invariant unchanged |
| A1 Windows build behaves differently than WSL build | Soak evidence polluted by inference-layer change | Step 12's tool_calls probe + one-tick verification gate before Step 13/14; rollback = flip `endpoint=` back |
| Windows Update reboots pause native inference | Mid-soak model outages | Adapter retry/backoff absorbs brief outages; scheduled task restarts llama-swap at boot; acceptable for attended rounds |
| Re-freezing suite expectations (Step 7) codifies new bugs | The wire-shape-audit failure mode | Anchor fixtures (Step 9) + review flag on all expectation diffs per `code-quality.md` |
| Thesis test v1 arm needs OAuth | Secrets posture churn mid-phase | Use documented `.preSoak` restore/teardown; effect-based verification only (`secrets-handling.md`) |
| 2-bit Qwen3.6 quant erases its capability edge | Bake-off wasted effort | Feasibility + anchor gates run before quality scoring; REAP (cheap, drop-in) runs first |
| Skill-file edits (Step 10) live under `.claude/` | build-step reviewers unfamiliar with skill format | Small diffs; done-when includes the skill still parsing (front-matter intact) |

## 9. Testing Strategy

- **Unit/regression:** every Step 1-9 change lands with tests; Step 1 must keep the two documented convergence-gate regression tests green; Steps 2-4 add integration tests through the production callers (`code-quality.md` § new-component rule). Existing tests asserting the old 2-line feedback shape or cumulative-diff behavior are updated deliberately — flag every such diff in review.
- **Bench self-tests:** Step 9's anchor-ordering tests are the permanent instrument-calibration layer; Step 6's fallback-abort has a test simulating unset `VF_REPO_ROOT`.
- **Substrate:** Step 13 is the mandatory Tier-1 smoke (real fix cycle, no mocks) before the wait-type Step 14; this plan itself follows the substrate-testing rule that unit-green is necessary but not sufficient.
- **End-to-end verification of the phase:** Step 14's two clean rounds against the pre-registered D6 sentence — the phase's success is defined by that sentence, not by step completion.
- **Windows-only caveat:** the 2 known spurious-failing coder_integration tests on Windows (`reference_windows_coder_integration_tests_spurious_fail`) — judge CI, not local pytest, for Steps 1-5.
