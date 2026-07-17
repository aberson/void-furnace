# Needs-Human Triage Judge — Feature Plan

## 1. What This Feature Does

The factory escalates an issue to `factory:needs-human` whenever it gets stuck —
fix-budget exhausted, a recovery DLQ trip, a subprocess kill, or a governance
conflict. Today **every** such escalation requires a human to look at it. In
practice (the 2026-06-01/02 live runs) the large majority of escalations were
**factory false-rejects** — the factory was wrong, not the coder (a stale
size-cap, an HI-5 cross-seed citation, a content-artifact path-vs-symbol bug).
A human had to diagnose each one by hand.

This feature adds a **needs-human triage judge**: an LLM organ (Sonnet 4.6 via
the existing OAuth model client, critic-class / holdout-safe) that classifies
each `needs-human` escalation into one of three buckets and **routes** it:

1. **FALSE-REJECT** — the factory rejected sound work. Routed into a structured
   self-improvement backlog that feeds the Phase N autoresearch proposer (so the
   factory proposes a fix to its own prompts/harness). **Surfaced, never masked.**
2. **MIS-SCOPED SEED** — the issue is too big / wrong dependency order / stale
   spec. Flagged with a proposed re-scope for the operator (v1 does **not**
   auto-reseed).
3. **GENUINE-HUMAN** — real ambiguity, governance question, genuinely-too-hard.
   Left at `needs-human` for the operator, as today.

v1 is **classify + route** (no auto-fixing) driven by an **idempotent sweep**
over the un-triaged `needs-human` queue, exposed as `void_furnace triage-judge
run`. This is the first concrete step toward the operator's role shifting from
"clear the needs-human queue by hand" to "review a triaged queue + approve
self-improvement proposals."

**Why now:** unlike a rubber-stamp judge (which would drown in a noisy queue),
a *classifier that routes false-rejects into the self-improvement loop* is most
valuable precisely when false-rejects are common — every false-reject becomes a
proposer signal. So this is useful during the current bug-shakeout phase, not
only after the queue is clean. The risk to manage is **classifier accuracy**,
gated by the observation step (J7) before routing is trusted.

## 2. Existing Context

A fresh-context model should know:

- **How `needs-human` is reached** (`src/void_furnace/recovery.py`,
  `workflows/coder.py`, `orchestrator.py`):
  - `recovery.py` case 3 (`fix_attempts.count >= 2`), case 5 (triage/validator
    per-role attempt cap), case 6 (stale `needs-fix` > 24h).
  - `coder._on_failure` → `FIX_BUDGET_EXHAUSTED` (adds `factory:needs-human`,
    removes `factory:in-progress`).
  - `orchestrator._handle_subprocess_unkillable` (subprocess kill).
  - Governance conflicts (`master_plan.md`: "MISSION > FACTORY_RULES > CLAUDE;
    the factory must surface conflicts as `factory:needs-human` rather than
    guess").
- **Escalation telemetry** (`src/void_furnace/state.py`): the
  `escalation_reasons` table + `record_escalation_reason` /
  `list_escalation_reasons`. Holds R4 reason strings (`convergence_*`,
  `cost_ceiling_*`, `time_ceiling_*`). **It does NOT hold the validator's
  NEEDS_FIX text** — that ("missing st.session_state", a critic verdict) lives
  in the linked PR's comments (`github.get_pr_comments`, parsed by
  `critic_parse.parse_critic_comment`; the validator marks its comments with the
  `<!-- factory:validator` idempotency marker).
- **The self-improvement organ is shipped** (`src/void_furnace/autoresearch/`):
  - `proposer.py::propose(state, *, operator_trigger_reason, ...,
    recent_rejections)` — Sonnet 4.6 via the OAuth model client; writes an
    `Improvement` record to `harness/improvements/<id>.md`. **Operator-triggered
    today.** The `operator_trigger_reason` string is surfaced verbatim into the
    proposal prompt — this is the natural feed for false-reject signals.
  - `feedback.py::recent_rejections(harness_root=...)` — reads prior gate
    rejections from the lineage DAG and injects them into the proposer prompt.
    This is the pattern the false-reject backlog will mirror/extend.
  - `improvement.py::Improvement`, `promotion_gate.py`, `cli.py`
    (`void_furnace iteration …` / autoresearch CLI commands).
- **Roadmap fit** (`documentation/master_plan.md`): V2 Phase 3 is "Judges &
  auto-PR loop"; 3a defines a judge-config format (markdown front-matter +
  context-pointer list + prompt + output schema + structured findings YAML);
  3c is "first **factory** judge, living in `void_furnace/judges/`". **This
  feature is that first factory judge**, scoped narrowly to the needs-human
  queue, and it **precedes** the broader Phase 3 judge panel while **feeding**
  Phase N. It reuses 3a's judge-config shape (bootstrapping a minimal version).
- **Holdout principle** (`CLAUDE.md`): the critic never sees coder artifacts.
  This judge is critic-class — its inputs are the issue spec, the escalation
  reason, the **validator's** verdict, and the PR diff (all of which the
  validator already saw; holdout-safe). It MUST NOT read the coder's transcript
  / prompt / run-dir internals.
- **Subscription OAuth only** — use the existing `models.get_client` /
  `anthropic_cli` path (same as the proposer + critic), never an API key.

## 3. Scope

**In scope (v1):**
- A new factory judge under `src/void_furnace/judges/` that classifies a
  `needs-human` escalation into {false-reject, mis-scope, genuine}.
- A holdout-safe escalation-context reader.
- An idempotent sweep over un-triaged `needs-human` issues + a `void_furnace
  triage-judge run` CLI command.
- Routing: false-reject → self-improvement backlog (proposer feed); mis-scope →
  operator-facing re-scope proposal (comment/label, no auto-reseed); genuine →
  leave at `needs-human`.
- A read-only UI annotation of the `needs-human` queue with the judge's verdict.
- An observation step that measures the false/genuine split + verdict accuracy
  and gates whether routing is trusted.

**Explicitly out of scope (v1, deferred):**
- **Auto-fixing**: no auto-reseed of mis-scoped issues, no auto-triggering of
  the proposer (the proposer stays operator-triggered; the judge only *feeds*
  its backlog). Auto-act is a v2 once accuracy is proven.
- The broader Phase 3 **target-judge** panel and JudgePanel orchestrator (3b/3d
  onward) — separate plan.
- Per-handoff judges (3g) and judge accept/reject learning (3h).
- Auto-merge of any governance/self-improvement PR (stays "judge proposes,
  human disposes").
- Tick-loop integration (the sweep is CLI/launcher-invoked in v1; wiring it into
  the orchestrator tick is a later option).

## 4. Impact Analysis

| File | Change Type | Reason | Verified |
|---|---|---|---|
| `src/void_furnace/judges/__init__.py` | create | new judges package | glob: `src/void_furnace/judges/` does not exist yet (no matches) |
| `src/void_furnace/judges/needs_human_triage.py` | create | the judge: build prompt, invoke model, parse verdict | new |
| `src/void_furnace/judges/context.py` | create | holdout-safe escalation-context reader | new |
| `src/void_furnace/judges/config/needs_human_triage.md` | create | minimal 3a-style judge-config (taxonomy + output schema) | new |
| `src/void_furnace/state.py` | extend | new `triage_verdicts` table + `record_triage_verdict` / `get_triage_verdict` / `list_triage_verdicts` (idempotency + history); mirror the `escalation_reasons` table pattern | read state.py:181-189 (escalation_reasons DDL + index) + 833-900 (record/list methods) — pattern to mirror; no signature changes to existing methods |
| `src/void_furnace/autoresearch/feedback.py` | extend | add a false-reject backlog source the proposer can read (sibling to `recent_rejections`), OR a helper to format a false-reject finding into an `operator_trigger_reason` | read feedback.py top + proposer.py:722-775 (`propose` takes `operator_trigger_reason` + `recent_rejections=feedback.recent_rejections(...)`) — extension point confirmed, no breaking change |
| `src/void_furnace/autoresearch/proposer.py` | none (read-only consumer) | `propose()` already accepts `operator_trigger_reason`; the false-reject backlog feeds it without a signature change | read propose() signature (722-731) — `operator_trigger_reason: str` already present |
| `src/void_furnace/main.py` (or `autoresearch/cli.py`) | extend | register `triage-judge run` subcommand | grep: existing CLI subcommands registered in `main.build_parser` / `autoresearch/cli.py` (`iteration …`) — add a sibling |
| `src/void_furnace/labels.py` | extend (maybe) | optional `factory:triage-*` marker label(s) for verdict bucket, IF labels (not just the verdict store) drive the UI/sweep idempotency | read labels.py:28-66 (ALL_LABELS + LABEL_TO_GROUP); adding a label requires updating `ALL_LABELS`/`LABEL_TO_GROUP` + the `state_graph` drift test (`test_state_graph.py`) + `test_labels.py` AST guard — enumerated so it isn't missed |
| `src/void_furnace_ui/services/flow_state.py` or a new service | extend | surface the judge verdict per needs-human issue for the UI | grep: `flow_state` already classifies needs-human (lines 131, 186-214); add a verdict lookup |
| `src/void_furnace_ui/app.py` | extend | annotate the needs-human rows / detail view with the judge's bucket + reasoning | grep: `app.py` renders the Flow list + detail; read-only annotation |
| `operator-launcher/catalog.yaml` + `documentation/wiki/launcher-commands.md` | extend | launcher button for `triage-judge run` + matching ⓘ help bullet (sync-guard) | read catalog cleanup-category pattern + `test_catalog.py` sync-guard (every id needs a help bullet) |

## 5. New Components

- **`judges/` package** — the home for factory judges (Phase 3 3c location).
- **`judges/needs_human_triage.py`** — `classify(context) -> TriageVerdict`.
  Builds the prompt from the judge-config + context, invokes Sonnet 4.6 via
  `models.get_client` (OAuth), parses a structured verdict. `TriageVerdict` =
  `{bucket: "false_reject" | "mis_scope" | "genuine", confidence: float,
  reasoning: str, proposed_action: str, head_sha: str}`. Lenient parser +
  trailing strict-format block (per `feedback_llm_strict_output_format_recency`).
- **`judges/context.py`** — `gather(issue_number, gh, state, git) ->
  EscalationContext`: the **holdout-safe** input bundle (issue title+body,
  `list_escalation_reasons` rows, the linked PR's validator/critic verdict
  comments via `get_pr_comments` + `parse_critic_comment`, the PR diff via
  `get_pr_diff`). Explicitly excludes any coder transcript/run-dir content.
- **`judges/config/needs_human_triage.md`** — minimal judge-config (3a shape):
  front-matter (model, inputs) + the three-bucket taxonomy with worked examples
  drawn from this session's real false-rejects (cap drift, HI-5 citation,
  content-artifact) + the output schema.
- **`state.triage_verdicts`** — one row per (issue_number, head_sha, verdict)
  so the sweep is idempotent (skip an issue already triaged at its current head)
  and verdicts are auditable/measurable.
- **False-reject backlog** — structured findings on the **filesystem** under
  `harness/false_rejects/<id>.md`, where `<id>` is a **ULID** (same id scheme as
  the existing `harness/improvements/<id>.md` records — generate via the
  `python-ulid` dependency the factory already uses). Filesystem (not a state
  table) for consistency with `harness/improvements/` + human auditability.
  `feedback.py` exposes these findings to the proposer's
  `operator_trigger_reason`. This is the "surface, don't mask" artifact:
  false-rejects accumulate visibly as self-improvement fuel.
- **`triage_judge.sweep()` + `void_furnace triage-judge run`** — the idempotent
  sweep (mirrors `recovery.sweep`): list `needs-human` issues, skip those with a
  current-head verdict, classify the rest, route by bucket, persist.

## 6. Design Decisions

- **Classify + route, not auto-fix (operator decision).** v1 produces verdicts
  and routes them (false-reject → backlog, mis-scope → operator flag, genuine →
  leave) but never auto-reseeds or auto-mutates the factory. Rationale: a wrong
  classification that silently re-seeds or triggers a self-mutation is
  high-blast-radius; routing-only keeps a human/promotion-gate in every
  state-changing path while still draining + directing the queue. Auto-act is a
  v2 gated on measured accuracy.
- **Sweep, not on-escalation hook or tick-integration (operator decision).** An
  idempotent sweep over un-triaged `needs-human` issues mirrors the existing
  `recovery.sweep` + iteration-CLI patterns: bounded cost (only un-triaged
  issues × one LLM call), non-invasive (no edits to the many escalation sites),
  re-runnable, launcher-friendly. Tick-integration is deferred.
- **Holdout-safe input set.** The judge reads only what the validator already
  saw (spec, validator verdict, diff) + escalation telemetry — never coder
  internals. This keeps it critic-class and preserves the holdout invariant.
  Alternative considered (give it the coder transcript for richer diagnosis):
  rejected — violates holdout and isn't needed to tell "factory wrong" from
  "coder stuck."
- **False-reject feed via `operator_trigger_reason`, not a new proposer entry.**
  The proposer already accepts a free-text trigger reason and a
  `recent_rejections` list; the backlog plugs into those rather than adding a
  parallel proposal path. Keeps one proposer, one promotion gate.
- **Verdict store keyed by `(issue_number, head_sha)`.** Idempotency must
  survive a new coder attempt: if the PR head changes, the issue is re-triaged
  (the prior verdict may be stale). Mirrors the validator's head-SHA idempotency
  marker.
- **Bucket taxonomy seeded from real incidents.** The judge-config's worked
  examples are this session's actual false-rejects + the stale-ui-seed
  mis-scope, so the classifier is anchored to the failure taxonomy we've
  observed, not invented categories.

## 7. Build Steps

> Step headings are numeric (`### Step N:`) per `/build-phase`'s heading walker
> (`.claude/rules/plan-and-issue-flow.md` § "Plan format requirements"); the
> `J<n>` mnemonic is kept as a label in each title.

<!-- autofix-applied: 2026-06-01 -->
### Step 0: J0 — Classification schema + judge-config
- **Problem:** Define the `TriageVerdict` dataclass (bucket / confidence / reasoning / proposed_action / head_sha) + a lenient parser with a strict trailing-format contract, and author the minimal 3a-style judge-config markdown (taxonomy + worked examples from real incidents + output schema). No model call yet.
- **Type:** code
- **Issue:** #156
- **Flags:** --reviewers code
- **Produces:** `judges/__init__.py`, `judges/needs_human_triage.py` (schema + parser only), `judges/config/needs_human_triage.md`
- **Done when:** unit tests parse a well-formed verdict, a preamble-prefixed verdict (lenient), and a malformed one (safe default → low-confidence "genuine"); config loads.
- **Depends on:** none
- **Status:** DONE (2026-06-01)

<!-- autofix-applied: 2026-06-01 -->
### Step 1: J1 — Holdout-safe escalation-context reader
- **Problem:** Build `judges/context.py::gather(...)` assembling the holdout-safe input bundle — issue title+body, `state.list_escalation_reasons`, the linked PR's validator/critic verdict comments (`get_pr_comments` + `parse_critic_comment`, filtered to the validator marker), and the PR diff. Explicitly exclude coder transcript / run-dir content.
- **Type:** code
- **Issue:** #157
- **Flags:** --reviewers code
- **Produces:** `judges/context.py` + `EscalationContext`
- **Done when:** unit tests (injected gh/state/git fakes) assert the bundle includes spec + escalation reasons + validator verdict + diff, and a holdout test asserts no coder-transcript field is ever populated.
- **Depends on:** Step 0
- **Status:** DONE (2026-06-01)

<!-- autofix-applied: 2026-06-01 -->
### Step 2: J2 — The triage judge (model invocation)
- **Problem:** Implement `classify(context) -> TriageVerdict` — render the judge-config prompt with the context, invoke Sonnet 4.6 via `models.get_client` (OAuth), parse the verdict. Cost-ledger the call.
- **Type:** code
- **Issue:** #158
- **Flags:** --reviewers code
- **Produces:** `classify()` in `judges/needs_human_triage.py`
- **Done when:** unit test with a stubbed model client returns each of the three buckets from canned responses; a malformed response yields the safe default; the cost-ledger records the call.
- **Depends on:** Step 1
- **Status:** DONE (2026-06-01)

<!-- autofix-applied: 2026-06-01 -->
### Step 3: J3 — Verdict store + idempotent sweep + CLI (classify only)
- **Problem:** Add `state.triage_verdicts` (table + `record_triage_verdict` / `get_triage_verdict` / `list_triage_verdicts`, mirroring `escalation_reasons`). Implement `triage_judge.sweep()` (list `needs-human` issues, skip those already triaged at current head, classify the rest, persist) and register `void_furnace triage-judge run`. **Classify + persist only — routing is Step 4/Step 5.**
- **Type:** code
- **Issue:** #159
- **Flags:** --reviewers code
- **Produces:** state migration + methods, `sweep()`, CLI subcommand
- **Done when:** an integration test invokes the **production CLI entry point** end-to-end against fake gh/state/model and asserts a verdict row is persisted per un-triaged issue and a second run is a no-op (idempotent at unchanged head, re-triages at changed head). (Satisfies the "new component reached through its production caller" rule.)
- **Depends on:** Step 2
- **Status:** DONE (2026-06-02)

<!-- autofix-applied: 2026-06-01 -->
### Step 4: J4 — Route mis-scope + genuine
- **Problem:** On a `mis_scope` verdict, post an operator-facing comment with the judge's proposed re-scope (and an optional `factory:` marker label) — **no auto-reseed**. On `genuine`, leave the issue at `needs-human` (verdict recorded for the UI). Both are idempotent (don't re-comment an already-routed verdict).
- **Type:** code
- **Issue:** #160
- **Flags:** --reviewers code
- **Produces:** routing in `sweep()` for the mis-scope + genuine buckets
- **Done when:** unit tests assert a mis-scope verdict produces exactly one re-scope comment (idempotent on re-run) and a genuine verdict produces none; neither closes/reseeds the issue.
- **Depends on:** Step 3
- **Status:** DONE (2026-06-02)

<!-- autofix-applied: 2026-06-01 -->
### Step 5: J5 — False-reject backlog + proposer feed
- **Problem:** On a `false_reject` verdict, write a structured finding to the false-reject backlog and extend `autoresearch/feedback.py` so the proposer can surface accumulated false-reject findings via its `operator_trigger_reason` / a `recent_rejections`-style source. The proposer stays operator-triggered; this only makes the signal available + visible. **Surface, never mask.**
- **Type:** code
- **Issue:** #161
- **Flags:** --reviewers code
- **Produces:** false-reject backlog store + `feedback.py` extension
- **Done when:** unit test asserts a false-reject verdict appends a structured finding; a `feedback`-layer test asserts the proposer's context can read accumulated false-reject findings (verified against `proposer.propose`'s `operator_trigger_reason` / `recent_rejections` inputs). Holdout test: the backlog finding carries only validator/spec-derived text, no coder internals.
- **Depends on:** Step 3
- **Status:** DONE (2026-06-02)

<!-- autofix-applied: 2026-06-01 -->
### Step 6: J6 — UI surface: annotate the needs-human queue
- **Problem:** Surface each needs-human issue's triage verdict (bucket + confidence + one-line reasoning) on the Flow/Operator page (read-only annotation), so the operator sees a *triaged* queue. Add the `triage-judge run` launcher button + ⓘ help bullet.
- **Type:** code
- **Issue:** #162
- **Flags:** --reviewers code
- **Produces:** `flow_state`/`app.py` annotation + catalog entry + wiki bullet
- **Done when:** an AppTest asserts a needs-human issue with a stored verdict renders its bucket + reasoning; the catalog loads with the new entry and the sync-guard test passes. (Reviewers `code` not `runtime`: the operator UI is WSL-served and not reachable by a fresh Playwright session — auth/reach downgrade — so AppTest is the evidence path, consistent with the rest of this UI.)
- **Depends on:** Step 3
- **Status:** DONE (2026-06-02)

<!-- autofix-applied: 2026-06-01 -->
### Step 7: J7 — Observation + accuracy gate
- **Problem:** Run `triage-judge run` over the live `needs-human` queue (the real escalations). Spot-check each verdict against ground truth, record the false/genuine split + the classifier's accuracy, and decide whether routing (Step 4/Step 5 effects) is trustworthy enough to rely on — or whether the judge-config needs tuning first. This is the deliberate end-to-end observation of the autonomous organ (it is sweep-invoked, not a continuous daemon, but it does take state-changing actions on real issues, so it must be watched against reality before trust).
- **Type:** operator
- **Issue:** #163
- **Done when:** operator has a recorded table of {issue, judge bucket, true bucket, agree?} over the live queue + a go/no-go on trusting routing (and a tuning list if no-go). **Prereq:** deploy the Phase J master to the substrate + restart the operator UI first (the `triage-judge run` CLI + `triage_verdicts` table + Flow annotation only exist post-deploy). **Run via the operator-launcher button "Run triage judge"** (catalog id `triage-judge-run`), which wraps the secrets-safe form: `wsl -d Ubuntu -u root -- systemd-run --uid=factory --gid=factory --pipe --collect --quiet -p EnvironmentFile=/etc/void_furnace/secrets.env bash -lc 'cd /home/factory/void_furnace && uv run void_furnace triage-judge run'`. Do NOT use a bare `wsl -d Ubuntu -u factory -- bash -lc '...'` — it loads no `secrets.env`, so claude + gh come up unauthenticated (the N9 first-propose substrate bug). Full procedure: the `## Manual UAT` section (M1) below.
- **Depends on:** Step 4, Step 5, Step 6

## 8. Risks and Open Questions

| Item | Risk | Mitigation |
|---|---|---|
| Classifier accuracy | A wrong "false-reject" could feed the proposer a bad signal; a wrong "genuine" hides a real factory bug | v1 is route-only (no auto-fix); J7 measures accuracy against ground truth before trust; verdicts are stored + UI-visible for operator audit |
| Masking bugs | A judge that "handles" escalations could hide the factory bugs that loud escalations surface | Core design principle: false-rejects are *surfaced* into the self-improvement backlog (visible, feeds the proposer), never silently absorbed; genuine + mis-scope verdicts annotate, don't close |
| Holdout leak | Giving the judge coder internals to "diagnose better" would break the holdout invariant | `context.gather` is restricted to validator-visible inputs; J1 includes an explicit holdout test asserting no coder-transcript field is populated |
| LLM cost | One Sonnet call per un-triaged escalation | Sweep only triages un-triaged issues (idempotent at head); cost-ledgered; bounded by queue size, not tick cadence |
| Distinguishing false-reject from genuinely-hard | The validator's NEEDS_FIX text isn't always conclusive | The judge gets the validator verdict + the diff + escalation reasons; low-confidence verdicts default to "genuine" (fail toward the human) |
| **Precondition (soft, not hard)** | The plan assumed a clean queue is needed first; in fact classify+route *thrives* on a noisy queue (false-rejects → self-improvement signal) | Build now; J7's accuracy gate — not the queue's noise level — is the real readiness signal. (Open question: a minimum confidence threshold for routing vs. leaving to the human.) |
| New label (if used) | Adding a `factory:triage-*` label touches `ALL_LABELS` + the `state_graph` drift test + `test_labels.py` AST guard | Enumerated in Impact Analysis; prefer the verdict store over a label if a label isn't strictly needed |

**Resolved v1 decisions (sensible defaults; all tunable, surfaced for awareness):**
1. **Confidence threshold:** v1 routes a verdict at `confidence >= 0.6`; below that the issue is treated as `genuine` (left for the human — fail toward the operator). The threshold is a single constant, re-tunable after Step 7's accuracy measurement.
2. **Backlog dedup:** v1 keeps each false-reject finding (recurrence frequency is itself a priority signal); de-duplication / clustering of repeated patterns is the proposer's concern, not the judge's.
3. **J6 scope:** v1 is annotate-only (read-only verdict display, per §3 Scope); a one-click "accept the judge's re-scope" operator action is explicitly v2.

## 9. Testing Strategy

- **Unit (per step):** verdict parsing (well-formed / preamble / malformed →
  safe default); context bundle contents + the **holdout exclusion** assertion;
  `classify()` over stubbed model responses for all three buckets; routing
  idempotency (one comment / one backlog finding per verdict, no-op on re-run);
  state `triage_verdicts` round-trip + `(issue, head_sha)` idempotency.
- **Integration smoke gate (J3):** drive the **production CLI** (`triage-judge
  run`) end-to-end against fake gh/state/model — assert verdicts persist, the
  sweep is idempotent at unchanged head and re-triages at changed head. This is
  the real-wiring gate that mocked unit tests can't cover (producer→consumer:
  escalation telemetry + PR verdicts → judge → verdict store/route).
- **Existing tests that may move:** none of the existing escalation paths change
  behavior (the judge is additive). The launcher catalog sync-guard
  (`test_catalog.py`) must stay green (new entry + wiki bullet). If a label is
  added, `test_labels.py` (AST guard) + `test_state_graph.py` (drift) must be
  updated in the same step.
- **End-to-end observation (J7):** run the sweep over the live `needs-human`
  queue on the substrate; compare verdicts to operator ground truth; record the
  false/genuine split + accuracy; go/no-go on trusting routing. This is the step
  that proves the organ works against real escalations, not just fixtures —
  required because the judge takes state-changing actions on real issues.

## Manual UAT

*Generated by /build-phase on 2026-06-02. Append-only; re-running the phase adds new items below, never modifies existing ones.*

Note: Step 7 (Type: operator) has no `Produces:` field — treated as pure-observation, no split fired. (Confirmed correct: J7 is an observation + accuracy gate that produces a recorded measurement, not a code artifact.)

### M1: J7 — Observation + accuracy gate
- **Source step:** Step 7 (from this plan's §7)
- **Issue:** #163
- **Prerequisite (substrate deploy):** the Phase J judge code (master `67eb88c`) is NOT yet on the substrate — it currently runs a pre-Phase-J commit. The `triage-judge run` sweep + the `triage_verdicts` table + the Flow annotation only exist after a deploy. So J7 requires, in order: **Deploy master to substrate** → **Restart operator UI** → then the sweep below. (Agent cannot run the deploy — auto-mode blocks production deploys; click the launcher buttons.) Keep a foreground WSL shell open (#32 idle-shutdown SIGTERMs long runs).
- **Commands:**
  ```powershell
  # 1. Deploy + restart UI (operator launcher buttons): "Deploy master to substrate", then "Restart operator UI".
  # 2. Run the sweep over the live needs-human queue — click the launcher button "Run triage judge"
  #    (catalog id triage-judge-run). It wraps the secrets-safe systemd-run+EnvironmentFile form:
  #      wsl -d Ubuntu -u root -- systemd-run --uid=factory --gid=factory --pipe --collect --quiet \
  #        -p EnvironmentFile=/etc/void_furnace/secrets.env \
  #        bash -lc 'cd /home/factory/void_furnace && uv run void_furnace triage-judge run'
  #    NOTE: do NOT run the plan §7 bare `wsl -u factory -- bash -lc ...` form — it does NOT load
  #    secrets.env, so claude + gh come up unauthenticated (the N9 first-propose substrate bug).
  # 3. Inspect the per-issue verdicts on the operator UI Flow page detail view (the J6 annotation),
  #    or query the store directly:
  wsl -d Ubuntu -u factory -- bash -lc 'cd /home/factory/void_furnace && sqlite3 /var/lib/void_furnace/state/state.db "SELECT issue_number, bucket, confidence, substr(reasoning,1,80) FROM triage_verdicts ORDER BY recorded_at DESC;"'
  ```
- **What to look for:**

  | Check | Expected outcome |
  |---|---|
  | The sweep JSON counts (in the spawned window) | `{"triaged": N, "skipped": M, "errors": K}` — N>0 on the first run over the live queue; a second run is all-`skipped` (idempotent at unchanged head) |
  | Per-issue verdicts (Flow detail view / sqlite) | One verdict per un-triaged needs-human issue: a `false_reject` / `mis_scope` / `genuine` bucket + a confidence + reasoning that cites the validator/spec evidence |
  | Accuracy table (operator records) | A table of `{issue, judge bucket, true bucket, agree?}` over the live queue. Today's live escalations (ui #82, identity #83 on void_furnace_calc — content-artifact false-rejects) are the natural ground-truth probes: the judge should classify them `false_reject` |
  | Routing actions | `mis_scope` → exactly one operator re-scope comment on the issue (no reseed/close); `false_reject` → one `harness/false_rejects/<ulid>.md` finding; `genuine`/low-confidence(<0.6) → left at needs-human |
  | False-reject backlog | `ls /home/factory/void_furnace/harness/false_rejects/` shows one finding per false_reject verdict — visible self-improvement fuel for the Phase N proposer |
  | **Go/no-go** | Decide whether the classifier's accuracy is high enough to TRUST routing. If accuracy is low, tune `judges/config/needs_human_triage.md` (the taxonomy/examples) and/or `ROUTING_CONFIDENCE_THRESHOLD` (default 0.6) before relying on the false-reject/mis-scope routing. Readiness gate is classifier accuracy, not queue noise. |

  Report the outcome:
  - PASS / go → routing is trustworthy; the needs-human queue is now triaged + false-rejects feed self-improvement.
  - NO-GO → record the tuning list (config examples + threshold) for a follow-up.
