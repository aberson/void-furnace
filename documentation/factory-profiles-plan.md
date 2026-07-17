# Factory Profiles — Plan

## 1. What This Feature Does

Formalize a named, **exhaustive `FactoryProfile`** abstraction: one authoritative descriptor of an
entire factory configuration — its steps, topology, per-step roles/models/code, judge panel,
reject/escalation behavior, prompts, and quality gates — assembled by the harness loader from the
existing on-disk inputs and read by **both** the live dispatch path and the transparency UI.

Today that information is latent and scattered: critic topology is *inferred* from the `models.toml`
slot shape (`resolve_validator_slots`), the steps→roles→code map lives in the UI module
(`STEP_PROVENANCE`), the topology lives in `build_state_graph()`, and version metadata lives in
`manifest.json`. There is no single object that answers "which factory am I running, and what does it
do at every step?" The two factories the project actually runs — **robust** (`harness/v1`: dual-critic
Claude + DeepSeek, paid) and **local-only** (`harness/v5` / Config B: single coder-30b critic, local)
— differ only in their judge panel + provider mix, but nothing names or guards that distinction. This
feature gives each a declared, validated, displayable identity, and lays the path for richer profiles
(e.g. a local multi-judge panel) without a paid API.

Built **descriptive-first**: Phase 1 lands the assembled profile + a drift guard + the UI surface as
the authoritative *description* (dispatch unchanged, now cross-checked); Phase 2 flips dispatch to read
the profile as the *authority*; Phase 3 (deferred) adds a Switchboard-backed multi-judge panel.

## 2. Existing Context

- **Harness versioning** — `harness/<v>/` holds `models.toml` (roles→models) + `prompts/` +
  `manifest.json` (a plain `dict[str, Any]`, [loader.py:327](../src/void_furnace/harness/loader.py#L327)).
  `harness/CURRENT` is a pointer (= `v1`). `loader.current()` returns a `HarnessSnapshot`
  (version/prompts/models/manifest).
- **Critic topology is already inferred** — `resolve_validator_slots`
  ([loader.py:532](../src/void_furnace/harness/loader.py#L532)) returns `(primary, None)` for a unified
  `validator` slot (single-critic) or `(primary, adversarial)` for split slots (dual-critic). Called
  once, by [validator.py:1203](../src/void_furnace/workflows/validator.py#L1203).
- **Per-role model resolution** — `resolve_assignment(role, fallback)`
  ([loader.py:468](../src/void_furnace/harness/loader.py#L468)) is called by the triage / coder / retro
  / replay / validator workflows (live tick), each with a hardcoded fallback constant.
- **Step provenance lives UI-side** — `STEP_PROVENANCE` (action → `candidate_roles` + `code_module`)
  is defined in [state_graph.py:346](../src/void_furnace_ui/services/state_graph.py#L346) and consumed
  by `model_provenance.py` (the "Models & code per step" table) + `app.py`'s
  `_render_combined_transparency`. Judge-count-per-validate-step is already *derivable* there (the
  validate row's `candidate_roles` filter to whichever judges are configured).
- **Reject invariant (shipped, PR #229)** — `factory:rejected` is **triage-only**; the validator never
  terminally rejects a built PR (`validator._reject_to_needs_fix` downgrades any model REJECT →
  NEEDS_FIX, all providers). Both profiles share this behavior + the same state machine.
- **Switchboard** (`dev/switchboard`) — `local_judge(...) → Verdict | Defer`, the building block for a
  local multi-judge panel (Phase 3, deferred).

## 3. Scope

**In:**
- A `FactoryProfile` (+ `ProfileStep`) dataclass assembled in-memory from the existing harness inputs,
  owning the **full harness**: steps, topology, per-step roles/models/code, judge panel, reject/
  escalation behavior, prompts (by ref/hash), and quality gates.
- A declared `profile` block in each `manifest.json` (`name` + `provider_class` + judge declaration),
  naming `robust` (v1) and `local-only` (v5) and classifying the intermediate versions.
- A **consistency guard**: load-time validation that the declared profile matches the assembled
  reality (slot shape, provider class), failing loudly with a stable error on drift.
- The Flow page surfaces the profile name + the exhaustive descriptor + a judges-per-validate-step
  annotation.
- A docs reference contrasting the profiles.
- Phase 2: dispatch (`resolve_validator_slots`, `resolve_assignment`) reads the assembled profile.

**Out (explicitly):**
- **Switchboard multi-judge panel** — Phase 3, deferred ("much larger lift"). Stubbed as a future
  phase, not designed in depth here.
- No new on-disk file format — the profile is **assembled** from the existing `models.toml` /
  `STEP_PROVENANCE` / `build_state_graph()` / `manifest.json`; those files stay.
- No change to the reject invariant (shipped in PR #229) or the state-machine topology.
- No paid-API introduction.

## 4. Impact Analysis

| File | Change Type | Reason | Verified |
|---|---|---|---|
| `src/void_furnace/factory_spec.py` | create | New home for the step→role→code provenance + `ProfileStep`, moved factory-side so the profile (factory module) can own it without importing the UI | n/a (new) |
| `src/void_furnace/harness/profile.py` | create | `FactoryProfile` dataclass + `assemble_profile(snapshot)` + the consistency validator | n/a (new) |
| `src/void_furnace_ui/services/state_graph.py` | refactor | Move `STEP_PROVENANCE` + `StepProvenance` to `factory_spec`; re-export for back-compat | grep'd consumers: `model_provenance.py:29,77`, `app.py:346` (2 import sites) |
| `src/void_furnace_ui/services/model_provenance.py` | modify | Import provenance from `factory_spec`; read the assembled profile | grep'd: imports `STEP_PROVENANCE` at line 29, iterates at 77 (1 consumer) |
| `src/void_furnace_ui/app.py` | modify | `_render_combined_transparency` shows profile name + judges-per-step annotation | grep'd: `_render_combined_transparency` (app.py:383), STEP_PROVENANCE ref (app.py:346) |
| `src/void_furnace/harness/loader.py` | extend | Add `current_profile()` / `HarnessSnapshot.profile` (assembles via `harness.profile`) | `current()` at 420, `HarnessSnapshot` at 94; manifest already `dict[str,Any]` |
| `src/void_furnace/harness/__init__.py` | extend | Export `FactoryProfile`, `current_profile` | re-export list at 39-50 |
| `harness/v0..v5/manifest.json` (×6) | modify | Add the declared `profile` block | manifests are plain dicts; v1/v5 read this session |
| `src/void_furnace/harness/loader.py` (`resolve_validator_slots`, `resolve_assignment`) | modify (Phase 2) | Read the assembled profile as dispatch authority | callers: `validator.py:1203` (slots), triage/coder/retro/replay/validator (resolve_assignment) — grep'd 6 call sites |
| `documentation/wiki/factory-profiles.md` | create | Profiles reference + contrast table | n/a (new) |
| `CLAUDE.md`, `documentation/master_plan.md` | modify | Pointer to the profiles doc | n/a (docs) |

## 5. New Components

- **`factory_spec.py`** — factory-side home for `ProfileStep` (action, roles, code module, judge slots)
  and the canonical step→role→code provenance (moved from `state_graph.py`). The UI imports from here.
- **`harness/profile.py`** — `FactoryProfile` (immutable): `name`, `provider_class` (`paid|local`),
  `steps: tuple[ProfileStep]`, `topology` (edges), `judge_panel` (validate-step judges), `reject_policy`
  (the triage-only invariant), `prompt_hashes`, `gate_commands`, + manifest metadata. Plus
  `assemble_profile(snapshot) -> FactoryProfile` and `validate_profile(profile, snapshot)` (the drift
  guard).
- **Declared `profile` block** in each `manifest.json`: `{"name": ..., "provider_class": ...,
  "judges": [...]}` — the human-named handle + the few facts the guard cross-checks.
- **Flow-page profile surface** — profile caption + judges-per-validate-step annotation in the existing
  transparency render.

## 6. Design Decisions

- **Assembled object, not a new file format** (operator pick). The loader assembles one authoritative
  `FactoryProfile` from the existing inputs; `models.toml` / `STEP_PROVENANCE` / `build_state_graph()` /
  `manifest.json` remain the on-disk sources. Avoids a risky migration of the whole harness corpus while
  still delivering one exhaustive descriptor. Alternative (new `profile.toml` owning everything) rejected
  for blast radius.
- **Full-harness coverage** (operator pick). The profile owns steps + topology + models + code + judges
  + behavior + prompts + gates — a literal complete-harness descriptor — by *referencing/assembling* the
  existing declarations, not re-authoring them. The one real refactor this forces: move `STEP_PROVENANCE`
  factory-side (it is factory knowledge that currently lives in the UI module), so the profile can own it
  without the factory importing the UI.
- **Descriptive-first rollout** (operator pick). Phase 1 proves the assembled descriptor matches live
  reality (guard + display) before Phase 2 lets it drive the validate/dispatch tick that runs every
  cycle. De-risks the load-bearing path.
- **Declared `profile` + consistency guard** rather than pure inference or pure metadata. The manifest
  *declares* the profile; the loader *assembles* the reality; the guard *asserts they agree* with a
  stable error — pairing the config with a startup safety check (workspace security rule: configs drift,
  docs don't enforce).
- **Profile taxonomy** — a friendly `name` over a small backing descriptor (`provider_class` + judge
  panel), extensible to future names (`local-panel`, `claude-solo`). v1 = `robust`, v5 = `local-only`;
  v0 = `claude-solo` (single-critic Claude rollback); v2–v4 classified by their actual shape during
  Step 3.

## 7. Build Steps

<!-- autofix-applied: 2026-06-30 -->
### Step 1: Move step-provenance factory-side
- **Type:** code
- **Problem:** Move `STEP_PROVENANCE` + `StepProvenance` from `void_furnace_ui/services/state_graph.py` into a new factory module `src/void_furnace/factory_spec.py`; re-export from `state_graph` for back-compat so UI consumers keep working. Pure refactor, no behavior change.
- **Issue:** #231#
- **Flags:** --reviewers code
- **Produces:** `src/void_furnace/factory_spec.py`; updated imports in `model_provenance.py`, `app.py`, `state_graph.py`
- **Done when:** `uv run pytest tests/test_void_furnace_ui/ -q` green (401+); `mypy src` clean; no import cycle (factory module must NOT import `void_furnace_ui`)
- **Depends on:** none
- **Status:** DONE (2026-06-30)

<!-- autofix-applied: 2026-06-30 -->
### Step 2: FactoryProfile dataclass + assembler
- **Type:** code
- **Problem:** Define `FactoryProfile` + `assemble_profile(snapshot) -> FactoryProfile` in `src/void_furnace/harness/profile.py`, assembling steps/roles/models/code/judges/topology/prompts/gates from the existing snapshot + `factory_spec` + `build_state_graph()`. Read-only; nothing consumes it yet.
- **Issue:** #232#
- **Flags:** --reviewers code
- **Produces:** `src/void_furnace/harness/profile.py` with `FactoryProfile`, `assemble_profile`
- **Done when:** unit tests assert `assemble_profile(current())` yields the right judge panel for a v1-shaped and a v5-shaped snapshot (2 judges vs 1); `mypy src` clean
- **Depends on:** 1
- **Status:** DONE (2026-06-30)

<!-- autofix-applied: 2026-06-30 -->
### Step 3: Declared profile block in manifests + loader accessor
- **Type:** code
- **Problem:** Add a `profile` block (`name` + `provider_class` + `judges`) to `harness/v0..v5/manifest.json` (v1=robust, v5=local-only, v0=claude-solo, v2–v4 by actual shape); add `current_profile()` + `HarnessSnapshot.profile` to the loader; export from `harness/__init__.py`.
- **Issue:** #233#
- **Flags:** --reviewers code
- **Produces:** updated `manifest.json` ×6; `loader.current_profile()`; `harness` exports
- **Done when:** `uv run void_furnace harness show v1` and `... v5` print the declared profile; loader round-trips it; `mypy src` clean
- **Depends on:** 2
- **Status:** DONE (2026-06-30)

<!-- autofix-applied: 2026-06-30 -->
### Step 4: Consistency guard (drift safety check)
- **Type:** code
- **Problem:** Add `validate_profile(profile, snapshot)` that asserts the *declared* profile (name/provider_class/judge count) matches the *assembled* reality (slot shape, provider classes), raising a stable, identifiable error on drift. Wire it into the load path so a mismatched harness fails loudly rather than silently mis-describing itself.
- **Issue:** #234#
- **Flags:** --reviewers code
- **Produces:** `validate_profile` + load-path wiring + a stable error type/code
- **Done when:** a test mutating a manifest's declared `judges` to disagree with `models.toml` raises the guard error; all real harness versions (v0–v5) pass the guard
- **Depends on:** 3
- **Status:** DONE (2026-06-30)

<!-- autofix-applied: 2026-06-30 -->
### Step 5: Flow-page profile surface
- **Type:** code
- **Problem:** Extend `_render_combined_transparency` / `model_provenance` to show the active profile name + provider class + a judges-per-validate-step annotation, sourced from the assembled `FactoryProfile`. Read-only display.
- **Issue:** #235#
- **Flags:** --reviewers code
- **Produces:** updated `app.py` / `model_provenance.py`; AppTest-style UI test
- **Done when:** an AppTest asserts the profile caption + judge-count annotation render for a v1 and v5 snapshot; `uv run pytest tests/test_void_furnace_ui/ -q` green
- **Depends on:** 3
- **Note:** `--reviewers code` (not `runtime`) — the Flow page is served on the WSL substrate `:8502`; a fresh local Playwright session can't reach it, so runtime reviewers would produce empty evidence (auth/substrate-gate downgrade).
- **Status:** DONE (2026-06-30)

### Step 6: Profiles documentation
- **Problem:** Write `documentation/wiki/factory-profiles.md` — the robust-vs-local-only contrast table (judge panel, provider class, cost, use) + how the profile is assembled + the guard; add pointers from `CLAUDE.md` and `master_plan.md`.
- **Issue:** #236#
- **Type:** code
- **Flags:** --reviewers code
- **Produces:** `documentation/wiki/factory-profiles.md`; updated pointers
- **Done when:** doc exists, contrast table covers v0–v5, `/plan-wrap`-clean
- **Depends on:** 4
- **Status:** DONE (2026-06-30)

<!-- autofix-applied: 2026-06-30 -->
### Step 7: Profile-driven dispatch (Phase 2)
- **Type:** code
- **Problem:** Flip `resolve_validator_slots` + `resolve_assignment` to read the assembled `FactoryProfile` as the dispatch authority (replacing the slot-shape inference), keeping the hardcoded fallbacks for FALLBACK_VERSION / missing-role / R8 catastrophe. Behavior must be byte-identical for v1 and v5 (the profile encodes what inference already concluded).
- **Issue:** #237#
- **Flags:** --reviewers code
- **Produces:** profile-driven `resolve_validator_slots` / `resolve_assignment`; soak-observability log lines preserved
- **Done when:** existing validator + harness tests green unchanged (v1 dual-critic, v5 single-critic route identically); a new test asserts dispatch matches the profile's declared panel
- **Depends on:** 4
- **Status:** DONE (2026-06-30)

### Step 8: Substrate smoke gate — profile-driven routing
- **Problem:** On the live WSL2 substrate, run one real tick under `harness checkout v1` and one under `v5`, confirming the profile-driven dispatch routes every role to the declared model with zero mocks (v1 → Claude+DeepSeek validate; v5 → coder-30b validate), per the substrate-testing rule (unit tests + review are necessary-not-sufficient).
- **Issue:** #238#
- **Type:** operator
- **Flags:** --reviewers auto
- **Produces:** smoke-gate observation notes (no code artifact)
- **Done when:** operator confirms both profiles route correctly in `journalctl` (`harness.model_resolved` lines match the profile) and the guard logged no drift
- **Depends on:** 7

## Phase 3 — Switchboard multi-judge panel (DEFERRED — future plan)

Out of scope for this plan. Future direction: extend the `local-only` profile's judge panel from a single
coder-30b critic to a **multi-judge panel** of local models via Switchboard (`dev/switchboard`'s
`local_judge(...) → Verdict | Defer`), giving the local factory a real adversarial/panel without a paid
API. Touches the validate dispatch (N judges, vote aggregation), the profile schema (`judges: [...]` with
N entries), and the Flow annotation. Scope it as its own `/plan-feature` when Phases 1–2 have landed and a
v5 soak is healthy.

## 8. Risks and Open Questions

| Item | Risk | Mitigation |
|---|---|---|
| Moving `STEP_PROVENANCE` factory-side (Step 1) | Import cycle / breaking UI consumers | Re-export from `state_graph` for back-compat; assert no `void_furnace → void_furnace_ui` import in tests |
| Profile-driven dispatch (Step 7) changes the live validate tick | A routing regression breaks every iteration | Descriptive-first proves the descriptor matches reality first; Step 7 requires byte-identical routing for v1/v5; Step 8 substrate smoke before any soak |
| Classifying v2–v4 profiles | The intermediate experimental versions don't map cleanly to robust/local-only | Classify by actual shape (provider class + judge count); a profile name is descriptive, not load-bearing, for non-CURRENT versions |
| Drift guard too strict | A legitimate harness fails to load | Guard checks only the few declared facts (name/provider_class/judge count) vs assembled reality, not the full corpus; stable error code so operators can diagnose |
| Full-harness coverage scope creep | "Owns everything" balloons the assembler | The profile *references/assembles* existing declarations; it does not re-author prompts/gates/topology |

## 9. Testing Strategy

- **Unit:** `assemble_profile` yields the correct panel/provider-class for v1- and v5-shaped snapshots;
  `validate_profile` raises on a deliberately-mismatched manifest; the loader round-trips the declared
  block.
- **Regression (existing):** the full validator + harness + UI suites must stay green — Step 7 in
  particular must not change v1/v5 routing (assert dispatch == prior behavior). Watch for test diffs that
  *codify* a routing change (suspect per the storage-shape rule).
- **Layering:** a test asserting `void_furnace.factory_spec` / `harness.profile` do NOT import
  `void_furnace_ui` (no factory→UI dependency).
- **UI:** AppTest asserts the profile caption + judges-per-step annotation render for both profiles.
- **End-to-end (Step 8):** live substrate smoke under v1 and v5 — the production caller (the tick) routes
  per the profile, with `harness.model_resolved` journal lines matching and no guard drift. This is the
  necessary-and-sufficient gate per the substrate-testing rule; Phase 2 must not be declared done on
  green unit tests alone.

---

**Status:** Phase 1 + Phase 2 (**automated Steps 1–7) SHIPPED 2026-06-30** via `/build-phase` on branch `plan/factory-profiles` (issues #231–#237 closed; 2284 tests / mypy / ruff green; not merged/pushed). **Step 8 (#238)** — operator substrate smoke gate — remains. Phase 3 (Switchboard multi-judge panel) deferred. Note: plan §2's "Reject invariant (shipped, PR #229)" premise is **inaccurate** — #229 is still OPEN (docs reframed to "intended, pending #229" during Step 6).
**Base:** branched off `origin/master` (`3c56c44`, the Config-B merge) — local `master` is stale.
