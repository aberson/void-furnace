# Readiness Gate — Feature Plan

**Status:** PLANNED (not started)
**Author:** 2026-07-04
**Investigation:** [`documentation/investigations/readiness-gate/`](investigations/readiness-gate/00-README.md)

## 1. What This Is

A new **intake stage** that sits between triage's ACCEPT and the coder's implement, adapting the
workload to the open coder's capability envelope BEFORE the coder burns attempts. It has two
exit paths (the operator's original "tractify" framing):

- **Enrich → approve:** an under-specified but fixable issue is rewritten with the implicit
  requirement made explicit, then re-admitted for the coder.
- **Reject → needs-human:** an issue the coder cannot complete even well-specified (a capability
  ceiling), or one blocked on unmerged dependencies, is escalated with a reasoned verdict instead
  of consuming a coder run.

**Objective:** raise the factory's autonomous first-pass success rate on the **v5 open runtime**
(coder-30b, zero-OAuth) by (a) closing spec gaps the open coder can't infer and (b) not spending
coder attempts on infeasible work.

**Why now (evidence):** Spec-enrichment is already proven in production — calc#191 stuck twice on
a strict-mypy annotation gap; the same spec + an explicit annotation clause merged (#193→#194),
zero-OAuth. And the #185 Streamlit issue burned multiple coder attempts before escalating — a
reject gate would have caught it at intake. See the investigation for the labeled dataset and the
feasibility-judge accuracy result.

## 2. Design (grounded in the subsystem map)

### 2.1 Hook point & label lifecycle

A new picker branch in `_pick_next_action` ([orchestrator.py:479](../src/void_furnace/orchestrator.py))
inserted **between `validate` and `implement`**, operating on `factory:accepted` issues. Add one
label `factory:refining` (LabelGroup.INTAKE) in [labels.py](../src/void_furnace/labels.py). The
gate is idempotent (keyed on issue + spec-hash), records transitions via
`state.record_label_transition(role='orchestrator', run_id=None)` (the ceiling-escalation
pattern), and dispatches nothing itself — the issue recycles to the coder on a later tick once it
passes. Preserve the single-entry-point invariant for `factory:accepted` (only triage.ACCEPT and
recovery.case1 write it today; the gate re-admits enriched issues as the third writer — update the
AST label guard accordingly).

### 2.2 What lifts from existing organs (reuse, don't rebuild)

| Capability | Reuse from | Specifics |
|---|---|---|
| Feasibility judgment | Phase J triage judge | `classify()` + `parse_triage_verdict()` + the verdict schema (bucket/confidence/reasoning/proposed_action), run PROACTIVELY. `mis_scope`→enrich signal, `genuine`→reject-to-human. Lenient parser, fail-safe default, injection-framed DATA section, `(issue, spec-hash)` idempotency, cost-ledger. |
| Enrichment (issue rewriter) | autoresearch proposer | `_DefaultLLMClient` pattern, RN11 data-fencing, `_parse_llm_response`, propose-a-candidate discipline. Enrichment is a TEXT transform (lighter than the proposer's code patch). |
| Scope-narrowing guard | Phase OMR governance judge | `classify(diff, factory_rules, mission)` + `_build_prompt` (injects `policy.PROTECTED_FILES` — single source of truth). Gate enriched/decomposed issues so "tractability" can't drop a hard invariant or touch a protected file (the G2 firewall). |
| Model routing | harness | `harness.resolve_assignment('readiness_gate', fallback)` + `harness.current().profile.provider_class`. See 2.4. |

**The readiness verdict** (`ReadinessVerdict`, produced by the feasibility judgment — a DISTINCT
bucket enum from triage's `TriageVerdict`, but reusing its lenient parser + confidence +
fail-toward-safe machinery):

| field | type | note |
|---|---|---|
| `bucket` | `TRACTABLE` \| `ENRICHABLE` \| `INTRACTABLE` \| `BLOCKED` | TRACTABLE → admit to implement; ENRICHABLE → enrich then admit; INTRACTABLE / BLOCKED → needs-human |
| `confidence` | float [0.0, 1.0] | route only at/above the confidence threshold; below → fail-toward-admit (let the coder try) |
| `reasoning` | str | one sentence |
| `enrichment` | str | the exact spec addition when `ENRICHABLE`, else empty |

### 2.3 Holdout

The gate sees ONLY the issue spec + target config/constitution/exemplars (all repo-external,
validator-visible). It never reads coder transcripts, run dirs, or role stdout — same boundary
triage already respects. A holdout regression test asserts the gate's inputs are disjoint from the
coder-artifact blocklist.

### 2.4 Profile-aware model routing (fixes the #246 pattern)

Unlike the triage + governance judges (OAuth-hardcoded → inert on v5, issue #246), this organ is
profile-aware from day one: define a fallback `RoleAssignment` constant, call
`harness.resolve_assignment('readiness_gate', fallback)`, add `[roles.readiness_gate]` to every
`models.toml` (v1/v3/v4/v5). Doing this cleanly yields the template to retrofit #246 across the
other judges (a follow-on, out of scope here).

## 3. Decisions

**Resolved:**
- Hook point: a new stage (accepted→refining→implement), NOT folded into triage (triage judges
  validity/scope; this judges coder-feasibility + enriches).
- Enrichment output: in-place issue-body edit + a provenance comment (coder path unchanged), not a
  shadow artifact.
- Build order: feasibility-reject first (highest value, catches capability-ceiling waste),
  enrichment second, decomposition last (gated on separate evidence).

**Resolved (by Step 1, 2026-07-04 — see [`investigations/readiness-gate/03-judge-bench.md`](investigations/readiness-gate/03-judge-bench.md)):**
- **The feasibility-judge implementation = (C) the deterministic classifier.** On the substrate
  bench it scored **8/8** on the spec-bearing cases (4/4 on the real canonical archetypes — matching
  the Claude ceiling) while being fully local, zero-cost, zero-latency, and **zero-OAuth**. Per the
  §3 rule, a local path clearing the bar means no fallback to Claude. **(B)** was disqualified
  twice: coder-30b takes **>5 min per classification** on the substrate (untenable intake latency)
  *and* mode-collapses to ~0/4 (Investigation 02). **(A)** Claude is the accuracy ceiling but
  reintroduces OAuth for the judge slice and is unnecessary now that C matches it. Consequence for
  the build: **the gate makes zero model calls — no `models.toml` routing, no OAuth** (Steps 2–4
  re-scoped accordingly). C's failure direction is **fail-toward-admit** (nothing matched →
  TRACTABLE → the coder tries), so no tractable issue is falsely rejected; A stays the documented
  fallback if a future, more diverse workload ever shows C false-rejecting.

## 4. Steps

<!-- autofix-applied: 2026-07-04 -->
### Step 1-prep: Build the judge-bench harness
**Problem:** The judge-path decision (Step 1) needs a reproducible benchmark. Build the harness: a
labeled-set builder (enlarge beyond the n=4 calc archetypes using the escalation history in the
state DB + a handful of authored specs across difficulty classes), the candidate judge runners —
**(B)** few-shot coder-30b + a general-instruct local model, **(C)** the deterministic
history-derived classifier (touches-Streamlit→INTRACTABLE, "depends on" unmerged→BLOCKED,
strict-mypy + no annotation clause→ENRICHABLE, else TRACTABLE), and **(A)** Claude as the ceiling —
and a scorer against the Investigation-01 ground-truth key.
**Type:** code
**Issue:** #250
**Flags:** --reviewers code (research tooling; not shipped factory code)
**Produces:** `scripts/readiness_bench/` (labeled-set builder + judge runners + scorer) + tests.
**Status:** DONE (2026-07-04)

### Step 1: Run the judge bench + decide the judge path
**Problem:** coder-30b as the zero-shot feasibility judge scores 0/4 (Investigation 02). Run the
Step 1-prep harness on the substrate over the enlarged labeled set, then pick the judge path per the
§3 decision rule: the highest-accuracy path clearing the bar; fall back to **(A)** hybrid Claude
intake if no local path (B/C) clears it. Record the decision so Steps 2-4 can be specified against
it. **This step is an intentional operator gate** — build-phase halts here for the measurement +
decision; Steps 2-4 resume after.
**Type:** operator
**Issue:** #251
**Flags:** operator
**Produces:** `documentation/investigations/readiness-gate/03-judge-bench.md` (accuracy table +
chosen judge path). No code artifact — the harness is Step 1-prep.
**Status:** DONE (2026-07-04) — decision: **(C) deterministic** (8/8 spec-bearing, zero-OAuth). See 03-judge-bench.md.

### Step 2: Promote the deterministic judge into `src/` behind a pluggable seam
**Problem:** Step 1 chose the **deterministic** classifier (path C) — a zero-model, zero-OAuth
judge. Promote it from the research bench (`scripts/readiness_bench/`) into
`src/void_furnace/readiness/judge.py`: the `ReadinessVerdict` (4-bucket TRACTABLE / ENRICHABLE /
INTRACTABLE / BLOCKED) + the classifier rules (Streamlit→INTRACTABLE, unmerged-dep→BLOCKED,
strict-mypy-no-annotation→ENRICHABLE, else TRACTABLE) behind a small `ReadinessJudge` protocol seam
so a stronger judge can swap in later WITHOUT re-plumbing the gate. **No `models.toml` /
`harness.resolve_assignment` routing** — a zero-model judge is inherently v5-safe and cannot hit the
#246 freeze-out; document that as an explicit non-goal in the module. (The bench copy under
`scripts/readiness_bench/` stays as the offline benchmark; the src/ copy is the production judge.)
**Type:** code
**Issue:** #252
**Flags:** parallel-safe (new leaf module + tests; no picker change yet)
**Produces:** `src/void_furnace/readiness/judge.py` (+ package `__init__.py`) with the `ReadinessJudge` seam + the promoted deterministic judge + `ReadinessVerdict`; a test asserting 4/4 on the canonical archetypes and fail-toward-admit (no-match → TRACTABLE).
**Status:** DONE (2026-07-04)

### Step 3: Feasibility-reject gate
**Problem:** Issues the coder can't do (capability ceiling) or that are blocked on deps consume
coder attempts before escalating (the #185 waste). Add the intake gate: a new picker branch (4a)
over `factory:accepted` issues that runs the Step 2 deterministic judge **directly** (no model
routing) and, on INTRACTABLE/BLOCKED (and, until Step 4, ENRICHABLE), transitions the issue to
`factory:needs-human` with a reasoned verdict comment; TRACTABLE leaves it `accepted`. New
`factory:refining` label, idempotency by (issue, spec-hash), holdout regression test, and the
single-entry-point invariant update for `factory:accepted` (the gate re-admit is the third writer
alongside triage.ACCEPT + recovery.case1 — update the AST label guard). Integration test through
the production picker (`_pick_next_action`) asserting an INTRACTABLE seed reaches `needs-human`
end-to-end.
**Type:** code
**Issue:** #253
**Flags:** none (touches orchestrator picker + labels.py — sequential after Step 2)
**Produces:** `src/void_furnace/readiness/gate.py` + picker branch + `factory:refining` label + tests.
**Status:** DONE (2026-07-04) — ships dark behind `VF_READINESS_GATE` (default OFF).

### Step 4: Spec-enrichment (template) + scope-narrowing guard
**Problem:** ENRICHABLE issues (the strict-mypy annotation gap the open coder can't infer, proven
on calc#193) currently route to a human; automate them. For an ENRICHABLE verdict, rewrite the
issue body in-place by **appending** the judge's `enrichment` field (a deterministic TEMPLATE — the
strict-mypy full-annotation clause; **no LLM proposer**) + a provenance comment, then re-admit to
`factory:accepted`. Guard it with a **deterministic** scope-narrowing check (keeps zero-OAuth): the
enrichment must be additive-only — it may not remove or alter existing spec lines and may not
reference a `policy.PROTECTED_FILES` path (an append-only annotation clause cannot narrow scope by
construction; assert it, rather than calling the OAuth-bound governance judge). Idempotent (don't
re-enrich an already-enriched spec; keyed on spec-hash).
**Type:** code
**Issue:** #254
**Flags:** none (sequential after Step 3)
**Produces:** enrichment path in `readiness/gate.py` + a deterministic additive-only/protected-files guard + tests (incl. a guard test that rejects a non-additive or protected-file-referencing enrichment).
**Status:** DONE (2026-07-04) — crash-safe (stays accepted), attempt-capped; behind `VF_READINESS_GATE`.

### Step 5: Flow-page observability
**Problem:** The operator can't see the readiness gate's decisions. Annotate the INTAKE stage on
the Flow page with each accepted issue's readiness verdict/enrichment, read-only, mirroring the J6
triage-verdict annotation. NOTE (post-Step-4 re-scope): the deterministic enrichment keeps issues
at `factory:accepted` (crash-safety) — `factory:refining` is reserved and never live — so the
observability source is the **DB records** (`readiness_verdicts` + `readiness_enrichments`), not a
live `factory:refining` count. Read the latest readiness verdict (bucket + reasoning) and any
enrichment marker per issue and surface them on the intake-stage annotation exactly as
`triage_verdicts` are surfaced today (`flow_state._read_triage_verdicts` → `IssueStage.triage_verdict`
→ `app.py`).
**Type:** code
**Issue:** #255
**Flags:** parallel-safe (UI only)
**Produces:** Flow-page readiness annotation (`_read_readiness_verdicts`/`_read_readiness_enrichments` + `IssueStage.readiness_verdict`/`readiness_enrichment` + app.py render) + AppTest coverage.
**Status:** DONE (2026-07-04)

### Step 6: Substrate soak — measure the autonomous-success lift
**Problem:** The gate's value is a hypothesis until measured live. Deploy, run the v5 soak with the
gate active over a reseeded seed set, and measure first-pass success rate + coder attempts saved vs.
the gate-off baseline. Confirm no false-rejects of tractable work and no scope-narrowing slips.
**Type:** wait
**Issue:** #256
**Flags:** operator
**Produces:** a soak result appended to the investigation with the measured lift.
**Status:** CONCLUDED (round 1, 2026-07-06) — 0-for-4, and **NOT re-run independently**. #197/#198 correctly gate-escalated at intake (gate working as designed); #195/#196 failed on two diagnosed FACTORY bugs (a progress-blind convergence gate that de-facto capped every PR at one fix round; a fix budget burned on byte-identical stale feedback) — NOT model-capability ceilings. This step's continuation is **Phase CV Step 14** (the re-soak on the CV-fixed factory + native-Windows inference in `convergence-valid-measurement-plan.md`), scored against the pre-registered flip gate below. Do not schedule a separate RG Step 6 re-run.

**Pre-registered flip gate (Phase CV D6 — operator decision 2026-07-06; this sentence is identical to `convergence-valid-measurement-plan.md` §6 D6):** *the open-runtime flip (harness CURRENT → v5) requires: both admitted archetypes (ops, cli) auto-merge zero-OAuth AND both escalation archetypes (ui, identity) escalate at intake with no PR, across TWO consecutive soak rounds.* Written before the re-soak runs; the re-soak is scored against this sentence, not vibes.

**Scope freeze (Phase CV D7):** no new observability, launcher, publishing, or judge *features* anywhere in void_furnace until the D6 gate clears twice. Bug fixes and Phase CV's own steps are exempt.

**Bake-off exclusion (Phase CV D9):** a conditional v6 coder bake-off runs only if the CV-fixed factory misses D6 (Phase CV Step 17); its candidates are Qwen3-Coder-REAP-25B-A3B and Qwen3.6-35B-A3B UD-Q2_K_XL. **Recorded so future frontier checks don't re-litigate: dense >20B models are memory-bandwidth-infeasible on this rig (8GB VRAM / DDR5-5600 ≈ 3-6 tok/s) — Devstral Small 2 ruled out; revisit only on ≥16GB-VRAM hardware.**

### Step 7 (GATED): Issue decomposition
**Problem:** Multi-concern issues too large for one coder pass could be split into tractable
sub-issues. This is the expensive, risky slice (integration seams, silent scope-narrowing) and is
built ONLY if Step 1/Step 6 evidence shows single-issue enrichment + reject is insufficient AND a
decomposition experiment shows net success-rate gain after counting integration failures. Aggregate
governance check across all sub-issues is mandatory.
**Type:** code (conditional)
**Condition:** `test -f documentation/investigations/readiness-gate/04-decomposition-justified.md`
**Issue:** #257
**Flags:** conditional
**Produces:** decomposition path + aggregate governance guard, or a documented decision not to build.
**Status:** NOT STARTED

## 5. Risks

- **Self-assessment blind spot (measured).** coder-30b can't judge its own tractability
  (Investigation 02). Mitigated by Step 1's judge-path decision + the capability profile being
  derived from history, not a hand-list.
- **Silent scope-narrowing.** Enrichment/decomposition could achieve "tractability" by dropping a
  hard requirement (the G2 incident). Mitigated by the mandatory governance-judge guard (Step 4/7).
- **Latency on the slow open runtime.** An extra intake pass per issue costs time. Mitigated by
  idempotency (judge once per spec-hash) and gating the gate to run only on `accepted` issues.
- **Over-rejection.** A gate that false-rejects tractable work is worse than none. Mitigated by
  fail-toward-admit defaults (uncertain → let the coder try) and Step 6's false-reject check.

## 6. Investigation reference

- [`00-README.md`](investigations/readiness-gate/00-README.md) — index + bottom line.
- [`01-labeled-history.md`](investigations/readiness-gate/01-labeled-history.md) — the dataset.
- [`02-feasibility-judge-accuracy.md`](investigations/readiness-gate/02-feasibility-judge-accuracy.md) — Claude 4/4 vs coder-30b 0/4.
- [`03-judge-bench.md`](investigations/readiness-gate/03-judge-bench.md) — substrate bench result + decision: **(C) deterministic**.

## 7. Build status (2026-07-04)

**Steps 1–5 DONE + pushed to `origin/master` (`71017d8`). Issues #250–#255 closed. 2423 tests passing, 0 type errors, 0 lint violations.** The gate ships **DARK** behind `VF_READINESS_GATE` (default OFF) — inert in production until an operator activates it. Judge path = **(C) deterministic** (Step 1). The gate: promote judge to `src/void_furnace/readiness/` (2) → feasibility-reject picker branch (3) → template spec-enrichment, crash-safe + attempt-capped (4) → read-only Flow annotation (5).

**Remaining (operator/gated):**
- **Step 6 (#256, `wait`)** — the substrate soak. **CONCLUDED round 1 (0-for-4, 2026-07-06) and NOT re-run independently:** its continuation is **Phase CV Step 14** (re-soak on the CV-fixed factory + native-Windows inference), scored against the pre-registered Phase CV D6 flip gate recorded in Step 6 above. The open-runtime flip proof point now lives in Phase CV, not a separate RG Step 6 re-run.
- **Step 7 (#257, `conditional`)** — issue decomposition, built ONLY if Step 6 evidence shows enrich+reject is insufficient (`test -f 04-decomposition-justified.md`).

**Follow-ups (not blocking):** the labeled-set history cases carry no spec body — fetch real issue spec text from GitHub before trusting the judge on novel domains. `factory:refining` is reserved (enrichment stays `accepted` for crash-safety).
