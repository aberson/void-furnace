# Sonnet-Window Revisit Plan — void_furnace

**Status:** DONE — Opus diff re-review complete 2026-06-17; window EXPANDED Jun 4–17 (see "Re-review results" below)
**Created:** 2026-06-16
**Owner:** operator + Opus session

## Why this exists

A `latest`-channel CLI auto-update (~2026-06-05) silently reset the model from Opus to
Sonnet. Interactive main-loop sessions ran on Sonnet from ~Jun 5 to ~Jun 11 before noticed.
Root cause + fix: `dev/CLAUDE.md` Environment section, memory
`feedback_model_pin_opus_autoupdate_reset`.

void_furnace had the **largest Sonnet surface** (~216 interactive sessions in window) —
most of Phase OMR (multi-model routing) and Phase OSS-F finalization landed here under Sonnet.
Revisit depth: **diff re-review with Opus**.

**Window expanded 2026-06-17.** The initial plan was framed "Jun 4–12, Phase OMR + OSS-F"
but its tables started at the OMR work and **silently skipped the Jun 4–5 Phase OSS
open-model cluster** — which is squarely in the contamination window and is higher-stakes
than some of what it did cover (M5 model-routing wiring, open-coder text-tool-call recovery,
the v3 all-open config + per-role model selection). The expanded re-review enumerated all 66
commits Jun 4 → today and reviewed every uncovered substantive one. The forward tail (Jun
12 → Jun 17) is docs + this session — no substantive code there; the two OSS-F "checkpoint"
commits (ff124f9/bad4388) are pure 1-line state markers carrying no unique code; the 17 tail
docs commits had 0 false claims on audit.

## Scope caveat

Much of this work used `/build-phase` + `/build-step`, which spawn developer/reviewer
sub-agents. Sub-agent model pinning may differ from the main loop — but **orchestration,
plan authoring, smoke-gate triage, and any inline main-loop edits were Sonnet**. The
judgment-heavy decisions (routing design, bake-off scoring, blocker triage) are the concern.

## Commits in window (Jun 4–17) — Phase OSS + OMR + OSS-F

### Phase OSS (open-model loop, Jun 4–5) — HIGH priority — ADDED 2026-06-17 (initial plan missed this)

| Commit | Date | What | Re-review focus |
|--------|------|------|-----------------|
| 2b8d185 | 06-04 | Step 11: open-model per-role benchmark + selections (harness/v3) | **Model selection** — Phase OSS analogue of the bake-off |
| fb52e0e | 06-04 | Step 12: all-open harness/v3 config (coder on open agentic) | Config consistency; CURRENT stays v1 |
| 94b18b4 | 06-04 | Step 12.5: wire role workflows to resolve models from harness (M5) | **Routing wiring** — load-bearing; v1 byte-identity |
| c250559 | 06-04 | strip ANSI escapes from local-model (ollama) stdout | Verdict/token-parse safety |
| 5a5642f | 06-04 | launcher: Step 13 soak buttons + Substrate HEAD perms | Launcher command safety |
| ad74307 | 06-05 | recover text-emitted tool calls on open models (ollama_agentic) | Sibling of the Step-4 `type:"function"` bug |
| 264a3c0 | 06-05 | feat(ui): deployed code SHA + active harness on every page | Precursor to OMR Step 14 |
| bcc2c65 | 06-05 | commit the open coder's work before the guardrails | Guardrails still gate after commit |
| 94be07a | 06-07 | iteration-report plan + catalog.yaml launcher escaping fix | YAML/escaping correctness |

### Phase OMR (multi-model routing) — HIGH priority (core architecture)

| Commit | Date | What | Re-review focus |
|--------|------|------|-----------------|
| a1979d0 | 06-05 | plan + Qwen3-Coder-30B feasibility | Plan soundness — everything downstream depends on it |
| 7a3cc4c | 06-05 | Step 1: llama-server + llama-swap lifecycle | Lifecycle correctness, resource leaks |
| 8372037 | 06-05 | Step 3: llamacpp provider + single-shot adapter | Adapter contract vs ModelClient protocol |
| 839bc46 | 06-05 | Step 4: llamacpp agentic adapter + shared tools | Agentic loop correctness |
| 358e57b | 06-05 | Step 5: score coder benchmark on diff not transcript | Scoring logic — easy to get subtly wrong |
| 47166ec | 06-05 | Step 9: Playwright screenshot wrapper | — |
| 58cb19f / 13db170 | 06-05 | Steps 12/13: system-metrics service + Health page | Metric accuracy |
| 013bf99 | 06-06 | two llama.cpp runtime bugs on Step 2 bring-up | Were the fixes correct? |
| d2fdb7b / 51fe296 | 06-06 | Step 6: model bake-off (coder-30b / general-35b) + cleanup | **Bake-off winner selection** — judgment-critical |
| 46df18a | 06-06 | Step 7: harness v4 all-llamacpp from winners | Depends on Step 6 being right |
| 39a01c2 | 06-06 | Step 10: VL UI-judge (#194) | Judge correctness |
| 2effa1f | 06-06 | Step 11: governance-compliance judge (#195) | Judge correctness |
| 9dfbb7e | 06-06 | Step 14: transparency layer (#198) | — |
| 7ea4ad9 | 06-07 | B1 cold-swap timeout fix | Fix correctness — concurrency-adjacent |
| df68790 | 06-07 | Step 15 smoke gate — v4 routing, **2 blockers found** | Were blockers correctly triaged? Re-check the 2 blockers |

### Iteration-report subfeature (Jun 7) — MEDIUM

| Commit | Date | What |
|--------|------|------|
| 6596362 / 7d86b3d | 06-07 | iter-report module: assemble + render |
| 225086f / 43284db | 06-07 | CLI wiring |
| 3049f72 / f73cfdd | 06-07 | launcher buttons |
| 3519b87 / 8f04477 | 06-07/08 | docs |

### Phase OSS-F finalization (Jun 11) — MEDIUM

| Commit | Date | What | Re-review focus |
|--------|------|------|-----------------|
| 43675ac | 06-11 | OSS-F finalization plan | Plan soundness |
| b4f3abd | 06-11 | Step 2: wire num_ctx + num_predict into ollama_agentic | Param wiring correctness |
| c598451 | 06-11 | Step 3: restructure v3 coder prompt for 7B models | Prompt-engineering judgment |
| 5fd4f82 | 06-11 | evals for vf-launcher-organize | — |

## Procedure (per commit)

1. Opus session: `git -C c:/Users/abero/dev/void_furnace show <sha>`.
2. For HIGH items, also re-run the relevant test slice (`uv run pytest <path>`).
3. Verdict: `OK | needs-fix | revert`. Pipeline below.
4. Highest-leverage re-checks: **Step 6 bake-off winner**, **Step 15 smoke-gate blocker
   triage**, **B1 cold-swap fix** — wrong calls here have the widest blast radius.

## Re-review checklist

- [x] OMR plan (a1979d0) sound — **OK** (evidence-backed feasibility, acyclic DAG, honestly scoped)
- [x] Step 6 bake-off winner selection correct (d2fdb7b) — **OK, EVIDENCED** (winner rests on the judge-independent no_diff signal — general-35b wrote zero files on 2/3 coder prompts — not the noise-bound mean gap)
- [x] Step 15 two blockers correctly identified + triaged (df68790) — **OK** (B1=structural/fixed, B2=quality/retry; v4-routing confirmed evidenced)
- [x] B1 cold-swap fix correct (7ea4ad9) — **OK** (units consistent, OAuth-safe, complete for the B1 manifestation; validator/replay un-tunable via params = latent backlog note)
- [~] OMR adapters (Steps 3/4) honor ModelClient protocol — Step 3 (8372037) **OK**; Step 4 (839bc46) **needs-fix** (recovered text-tool-calls omit OpenAI-required `tool_calls[].type:"function"`)
- [x] OSS-F prompt restructure (c598451) sound — **OK** (real T1 win = removed ~9k-token governance inlining; recency lesson followed; holdout intact)
- [x] Full test suite green at current HEAD — **2188 passed locally** (above ~2177 baseline); 2 Windows-only subprocess-spawn artifacts (pass on Linux CI); CI red = pre-existing unrelated `ollama`-not-on-PATH set
- [x] **(expansion)** Phase OSS M5 routing wiring (94b18b4) — **needs-fix** (v1 byte-identity sound; `harness checkout v0` rollback broken; tick crashes on malformed config)
- [x] **(expansion)** Phase OSS v3 per-role selection (2b8d185) — **needs-fix** (coder pick measured on the transcript not the diff; doc overstates confidence; flip-HELD still correct)
- [x] **(expansion)** Phase OSS open-coder recovery (ad74307) — **OK** (the Step-4 `type:"function"` bug is llamacpp-only; ollama recovery is byte-correct)
- [x] **(expansion)** soak-button launcher (5a5642f) — **needs-fix** (unguarded JSON parse + missing secrets-backup button)
- [x] **(expansion)** window completeness Jun 4→17 — all 66 commits enumerated; 11 uncovered substantive ones reviewed; checkpoints carry no code; tail docs 0 false claims. (Re-audited 2026-06-17 — see "Coverage re-audit follow-up" below: one more substantive commit, `e2d81f4`, was un-itemized; reviewed → benign + Opus-authored.)

## Re-review results (2026-06-17 — Opus)

Two passes. **Pass 1** swept the 30 originally-tabulated SHAs (9 parallel adversarial agents + full suite + primary-source verification of the two load-bearing findings). **Pass 2** (window expansion) enumerated all 66 commits Jun 4 → today, then re-reviewed the 11 uncovered substantive commits via a Workflow (review → adversarial-verify → docs/checkpoint audit).

**Combined: 0 reverts. 8 needs-fix across the full expanded window. Everything else OK.** The highest-leverage decisions all held — OMR bake-off winner *evidenced*, B1 fix correct, Step 15 triage accurate, adapter protocol conformance sound, and the feared ollama text-tool-call sibling (ad74307) is clean (the `type:"function"` bug is llamacpp-only). The two new *significant* judgment findings: the Phase OSS v3 per-role **selection (2b8d185)** was measured on a broken metric (scored the agentic transcript, not the diff — the exact bug `358e57b` later fixed; the v3 coder pick is affirmatively wrong as an unattended builder, though the flip-HELD conclusion is still correct/safe), and the **M5 routing (94b18b4)** silently broke the documented `harness checkout v0` all-Claude rollback.

### Pass 2 — expansion verdicts (Phase OSS cluster + tail)

| SHA | Verdict | Note |
|-----|---------|------|
| ad74307 OSS text-tool recovery | OK | ollama's native tool-call shape has no `type`/`id` → recovery is byte-correct; the Step-4 llamacpp bug does NOT propagate here. Conservative parser |
| **94b18b4 M5 routing wiring** | **needs-fix** | core sound (CURRENT=v1 byte-identical, all 6 tick roles wired); but unified `validator` slot is silently unconsumed → `harness checkout v0` (documented all-Claude / DeepSeek-outage rollback) still routes the adversarial critic to DeepSeek. Untested. Plus minor: a malformed models.toml crashes the tick (`ConfigValidationError` not caught) instead of failing safe to the R8 fallback |
| **2b8d185 Step 11 selections** | **needs-fix** | v3 per-role selections weakly evidenced: coder pick (qwen2.5-coder:7b) scored the agentic **transcript not the diff** (358e57b later fixed this) → 100% no_diff in the next-day soak; 4/5 role benchmarks didn't exercise the production prompt path. HOLD conclusion correct, but doc overstates confidence ("decisive"/"hard FAIL"). Fix = doc caveats |
| fb52e0e Step 12 v3 config | OK | internally consistent; CURRENT correctly left at v1; minor/cosmetic only |
| bcc2c65 commit-before-guardrails | OK | fix correct; protected-files + size cap + holdout still gate after the commit |
| 264a3c0 deployed-SHA UI | OK | reads SHA/harness correctly, graceful degradation; no conflict with later Step 14 |
| c250559 ANSI-strip | OK | regex IS the canonical ECMA-48 strip-ansi pattern (a Pass-2 "significant" finding was **overturned** on verify — first reviewer misparsed the backslash escaping); strips the CSI seqs the verdict parsers care about. Minor OSC defense-in-depth gap only |
| 94be07a catalog escaping | OK | YAML valid, escaping fix correct |
| **5a5642f soak-button launcher** | **needs-fix** | two operator-launcher bugs: (1) `oss-soak-4-cost-rows` does `map(json.loads, filter(None,…))` with no per-line try/except → crashes on a torn JSONL line (production reader cost.py:185-189 HAS the guard; the button doesn't); (2) `oss-soak-1-oauth-restore` restores from `secrets.env.preSoak` but NO button creates that backup → restore fails. Launcher-only, repair-in-place |
| 0ff0184 / 5695714 test-format | OK | format/lint only, no behavior change |
| ff124f9 / bad4388 checkpoints | OK | pure 1-line state markers, no unique code |
| 17 docs commits (dated **Jun 4–7**, not "Jun 12–17" — see re-audit below) | OK | 0 false claims (no wrong test counts, no unsupported DONE, no stale pointers) |

### Pass 1 — original 30 SHAs

| SHA | Verdict | Note |
|-----|---------|------|
| a1979d0 OMR plan | OK | evidence-backed, acyclic DAG |
| 7a3cc4c Step 1 lifecycle | OK | reaping delegated to llama-swap+systemd; minor n_ctx-per-slot caveat at parallel>1 |
| 8372037 Step 3 single-shot | OK | protocol-conformant, registered across all 5 sites |
| **839bc46 Step 4 agentic** | **needs-fix** | recovered tool-calls re-sent without `type:"function"` → strict llama-server can 400 next turn; 1-line fix at llamacpp_agentic.py:480-485 |
| 358e57b Step 5 diff-score | OK | sound; minor run_bash-artifact no_diff escape (follow-up note) |
| 47166ec Step 9 screenshot | OK | cleanup correct; minor slow-fail poll |
| 58cb19f Step 12 metrics | OK | CPU interval correct, nvidia-smi safe; cosmetic MiB-vs-MB label |
| 13db170 Step 13 Health | OK | None-guarded rendering |
| 013bf99 Step 2 runtime bugs | OK | both fixes correct + complete |
| d2fdb7b Step 6 bake-off | OK | winner EVIDENCED (no_diff signal, not noisy mean) |
| **51fe296 Step 6 cleanup** | **needs-fix** | deleted the credential-free regression test under a "hygiene" label — restore or justify; cost-source + max_tokens dedupe correct |
| 46df18a Step 7 harness v4 | OK | faithfully encodes winners; fingerprint self-consistent; CURRENT held at v1 |
| **39a01c2 Step 10 UI-judge** | **needs-fix** | "VL" judge ships base64 as prompt TEXT to `claude -p` → never decoded as image, so it judges nothing real; also idempotency-locks PR at false-negative on capture failure. Advisory-only (nothing gates on it) so it misleads rather than breaks |
| **2effa1f Step 11 gov-judge** | **needs-fix** | minor — protected-files list duplicated in prompt md (drift risk vs policy.PROTECTED_FILES); otherwise holdout-safe + sound |
| 9dfbb7e Step 14 transparency | OK | /props projection correct; graceful fallback |
| 7ea4ad9 B1 cold-swap fix | OK | correct, complete for B1; validator/replay un-tunable = latent note |
| df68790 Step 15 smoke gate | OK | blocker triage accurate; v4-routing confirmed evidenced |
| **6596362/7d86b3d iter-report module** | **needs-fix** | `_get_validator_verdict_snippets` queries non-existent `validator_verdicts` table → that report section silently always empty; no test catches it |
| 225086f/43284db iter-report CLI | OK | arg parsing + routing sound |
| 3049f72/f73cfdd iter-report launcher | OK | valid YAML, secrets via systemd-run, accurate descriptions |
| 3519b87/8f04477 iter-report docs | OK | match code (validator-snippet claim aspirational until module defect fixed) |
| 43675ac OSS-F plan | OK | T1/T2 diagnosis correct, punch-list coherent |
| b4f3abd OSS-F num_ctx wire | OK | ollama option NAMES correct (`options.num_ctx`/`options.num_predict`); fingerprint verified; one inert stale `temperature` param name in a test stub |
| c598451 OSS-F prompt restructure | OK | removed ~9k-token governance inlining (the real T1 win); fingerprint verified |
| 5fd4f82 launcher-organize evals | OK | well-formed |

**Pipeline for all 8 needs-fix items (resolves the former dangling "Pipeline below" reference):**

Pass 1 (original 30):

1. **839bc46** (functional, 1-line) — add `tc_dict["type"] = "function"` during tool-call normalization. Verify against live llama-server at next Step 15 smoke.
2. **39a01c2** (design decision) — the VL judge needs the image delivered as a real `image` content block (not base64-in-text). Either wire image-block delivery through the adapter, or re-label the judge as text-only / disable until vision delivery exists. Low urgency (advisory-only).
3. **6596362** (functional) — point `_get_validator_verdict_snippets` at the real source (PR-comment validator markers) or delete the field+section.
4. **51fe296** (low) — restore the credential-free regression test or document why it's redundant.
5. **2effa1f** (low) — inject `policy.PROTECTED_FILES` into the governance-judge prompt at build time, or add a parity test.

Pass 2 (window expansion):

6. **94b18b4** (significant) — make the validator workflow / `resolve_assignment` route both sub-slots from a unified `validator` models.toml slot (single-critic mode), OR reconcile v0 + the runbook + the `MissingProviderCredential` message to the split-only contract. Add a test for `harness checkout v0`. Also widen `current()`'s `except` to catch `ConfigValidationError` so a malformed checked-out models.toml fails safe to the R8 fallback instead of crashing the tick.
7. **2b8d185** (significant, doc-fix) — add explicit caveats to the Step 11 selection doc: name the transcript-vs-diff confound (coder) and the prompt-path/substitution divergence (4/5 non-coder roles); soften "best-available open coder" / "decisive" / "hard FAIL". The underlying code bug was already fixed (358e57b); v3's coder pick should be re-benchmarked on the diff metric before any flip to v3.
8. **5a5642f** (significant, launcher-only) — add a per-line `try/except` to `oss-soak-4-cost-rows`; add an `oss-soak-0` backup button that creates `secrets.env.preSoak` (and cross-reference it from the restore button) so the OAuth restore path is not a dangling reference.

None of the 8 are in the live `v1`/OAuth production path — all live in the not-yet-flipped open-model machinery (v3/v4) or operator-launcher tooling. **Caveat for the flip:** items 6 (v0 rollback) and 7 (v3 coder pick on a broken metric) directly bear on any future `harness checkout v3`/`v0` — re-benchmark the v3 coder on the diff metric and fix the v0 rollback before relying on either.

## Coverage re-audit follow-up (2026-06-17, Opus)

A second Opus pass re-derived coverage from the **`Co-Authored-By` model trailer** on every
commit (a sharper contamination signal than author date) and cross-checked it against the
tables above. Result: **coverage of Sonnet edits is complete.** Three corrections to the prose
above, none of which change a verdict:

1. **Precise contamination boundary.** The Opus→Sonnet downgrade landed mid-**Jun 6**, between
   `d2fdb7b` (last Opus 4.8 commit, 14:09) and `51fe296` (first Sonnet 4.6 commit, 14:31). The
   true **Sonnet-authored** window is `51fe296` → `c598451`, **25 commits, all Jun 6–11**. No
   Sonnet-trailer commit exists before `51fe296`. Every Sonnet-authored substantive commit
   received an explicit verdict above (the 4 needs-fix among them: #221/#222/#223 + excluded
   #2; the rest OK; Sonnet docs commits sit in the docs bucket).
2. **The Jun 4–5 cluster was Opus, not Sonnet.** The "Phase OSS open-model cluster" this plan
   added in the expansion (`94b18b4`, `2b8d185`, `5a5642f`, `ad74307`, `c250559`, `bcc2c65`,
   `264a3c0`, …) all carry the **Claude Opus 4.8** trailer — so the re-review was *broader*
   than the actual contamination, which errs safe. Notably, 3 of the 8 findings (#220 M5
   routing, #224 soak launcher, excluded #7 v3 selection) come from **Opus-authored** commits.
   The "17 tail docs" bucket likewise dates **Jun 4–7**; the Jun 12–17 tail is 100%
   this-session revisit/fix work.
3. **One un-itemized substantive commit: `e2d81f4`** (Jun 4 12:44, `refactor(ui): remove
   autoresearch status line from Flow page top`, +1/-2 in `app.py`). It appeared in no per-SHA
   table and no grouped bucket. Reviewed now → **OK, benign**: a clean redundant-call removal
   (the status still renders on the Health page; no dangling reference at HEAD) and
   **Opus-4.8-authored / pre-downgrade** — not a Sonnet edit. No action.
