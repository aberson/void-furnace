# void_furnace — Master Plan

> **Status:** Living master plan — the single canonical planning doc. V1 (substrate → pipeline → calculator → reproducibility) shipped; V2 self-improving-factory phases A / B / G / L / M / M-late / N shipped; V2 Phases 3–5 (judges, multi-target, kids-apps) are the forward roadmap. In progress: **Phase CV — Convergence & Valid Measurement** ([convergence-valid-measurement-plan.md](convergence-valid-measurement-plan.md)) — the de-facto gate for the open-runtime flip; its automated span (Steps 1-11 + 12-prep) shipped 2026-07-06 (dark/off-path), operator Steps 12-17 pending.
> **Last updated:** 2026-07-06 (Phase CV automated-span roll-up). Prior 2026-05-30: consolidated — folded the V2 spine + shipped-phase history + idea backlog into this doc; per-phase build detail moved to [`archive/`](archive/).
> **Authors:** Abraham Robison + Claude.

## Navigation

This document is the canonical plan. It opens with **current status + forward roadmap**, then the **architecture reference** (how the factory works today). Detailed per-phase build docs are archived; forward ideas are staged separately.

- **[Status & shipped history](#status--shipped-history)** — every phase that has landed, with archive links.
- **[V2 — Self-improving factory (forward roadmap)](#v2--self-improving-factory-forward-roadmap)** — the unshipped direction (Phases 3–5).
- **[Roadmap & idea backlog](#roadmap--idea-backlog)** — near-term next work; staged stubs in [`ideas/`](ideas/).
- **Architecture reference** — [Stack](#stack) · [Core concepts](#core-concepts) · [Data store](#data-store) · [Modules](#modules-factory-repo) · [How to run](#how-to-run).
- **Shipped build plans + investigations** → [`archive/`](archive/) ([index](archive/README.md)).
- **Operator runbook** → [`runbook.md`](runbook.md). **Wiki** → [`wiki/`](wiki/).
- **Factory profiles** (the named **robust** vs **local-only** configurations + the assembled `FactoryProfile` + drift guard, Phase FP) → [`wiki/factory-profiles.md`](wiki/factory-profiles.md).

**Appendices** (reusable reference)
- [A — Constitution templates](appendix/A-constitution-templates.md)
- [B — UAT script](appendix/B-uat-script.md)
- [C — Postmortem template](appendix/C-postmortem-template.md)
- [D — ID formats](appendix/D-id-formats.md)
- [E — Security](appendix/E-security.md)

## Table of contents

1. [What this is](#what-this-is)
2. [Status & shipped history](#status--shipped-history)
3. [V2 — Self-improving factory (forward roadmap)](#v2--self-improving-factory-forward-roadmap)
4. [Roadmap & idea backlog](#roadmap--idea-backlog)
5. **Architecture reference:**
   - [Stack](#stack)
   - [Core concepts](#core-concepts) — [Constitution](#constitution-model) · [Holdout](#holdout-principle) · [Label state machine](#issue-label-state-machine) · [Run lifecycle](#run-lifecycle) · [Recovery sweep](#recovery-sweep)
   - [Data store](#data-store)
   - [Modules (factory repo)](#modules-factory-repo)
   - [Project structure](#project-structure)
   - [Key design decisions](#key-design-decisions)
   - [Open questions / risks](#open-questions--risks)
   - [How to run](#how-to-run)
   - [Development process](#development-process)
   - [Build phases summary](#build-phases-summary)

---

## What this is

**void_furnace** is a "dark factory" — an autonomous code-generation pipeline that turns operator-filed GitHub issues into merged pull requests on a separate target repo, with no human typing code in the loop. V1's purpose is to prove the substrate works on a tiny but real product (a calculator), with reproducibility as the success criterion. It is **not** an attempt to push the frontier of agent capability; it is an attempt to build a clean, auditable, safety-property-preserving harness around Claude Code subprocesses.

The V1 thesis:

```
operator files spec issue
        │
        ▼
  Dark Factory (Planner → Coder → Critic, holdout-enforced)
        │
        ▼
  PR opened, tests + UI smoke + critic verdict + manual UAT pass
        │
        ▼
  PR auto-merged; calculator lives
```

Out of scope for V1: parallel workers, multi-target operation, web crawling, vector memory, self-modification, snapshot DB, Playwright E2E, scheduled retraining of prompts, public issue intake, factory-internal E2E test (Phase 2 IS the E2E test).

The V1 substrate thesis above is scoped to "prove the harness." The broader **project** thesis — why this exists vs. a one-shot prompt for a calculator — lives at [`wiki/why-void-furnace.md`](wiki/why-void-furnace.md). Use it as a scoping question when planning: does this work compound the loop, or polish the artifact?

V1 proved the harness. Everything after V1 is **V2 — closing the self-improvement loop**: the factory reviews its own output, proposes governance/harness edits for operator approval, and reseeds the next iteration. The shipped history below records how far that has gone; the forward roadmap names what is left.

## Status & shipped history

Every phase that has landed. Detailed build steps live in [`archive/plans/`](archive/plans/) ([index](archive/README.md)); the architecture they produced is documented in the [Architecture reference](#stack) below. Two phase-numbering schemes coexist: V1 used numeric phases (0–3 + point releases); V2 work used letter prefixes (A/B/G/L/M/N) for parallel independent tracks plus the numbered "self-improving factory" spine (1–5). They are unambiguous because the IDs don't collide.

### V1 — prove the harness (all shipped)

| Phase | What it delivered | Shipped | Detail |
|---|---|---|---|
| 0 — Substrate | Repos + CI + WSL2/systemd substrate + deploy/rotation/backup scripts | 2026-05-09 | [phase-0-substrate.md](archive/plans/phase-0-substrate.md) |
| 1 — Pipeline | triage + coder + validator workflows; orchestrator routing; holdout; auto-merge; recovery sweep | 2026-05-09 | [phase-1-pipeline.md](archive/plans/phase-1-pipeline.md) |
| 1.5 — Hardening | recovery sweep 4→6 cases; invariant assertions; diff-coverage gate (from the nine-layer investigation) | 2026-05-13 | [phase-1.5-hardening.md](archive/plans/phase-1.5-hardening.md) |
| 1.6 — Critic + triage | retro-derived: NEEDS_FIX on missing named artifact; output-property edge-case enrichment | 2026-05-13 | [phase-1.6-critic-triage.md](archive/plans/phase-1.6-critic-triage.md) |
| 1.7 — Operator UI | Streamlit operator UI (Flow / Retro / Health) on `:8502` | 2026-05-15 | [phase-1.7-operator-ui.md](archive/plans/phase-1.7-operator-ui.md) |
| 2 — Calculator | factory autonomously built the calculator (lib + CLI + UI); iteration 1 + UAT M1 | 2026-05 | [phase-2-calculator.md](archive/plans/phase-2-calculator.md) |
| 3 — Reproducibility | reset target + second autonomous run + UAT M2 + V1 sign-off | 2026-05 | [phase-3-reproducibility.md](archive/plans/phase-3-reproducibility.md) |
| 1.8 — Reliability | fix-loop feedback to coder; forensics; cost/time/convergence escalation; Ollama retro role | 2026-05-21 | [phase-1.8-reliability.md](archive/plans/phase-1.8-reliability.md) |

### V2 — close the loop (shipped phases)

| Phase | Track | What it delivered | Shipped | Detail |
|---|---|---|---|---|
| A — Scoring | spine | iteration scoring + observability spine; `iterations.jsonl` + aggregates/score schema | 2026-05-20 | [v2-phase-A-scoring.md](archive/plans/v2-phase-A-scoring.md) |
| 1 — vf-check-e2e | spine | one-shot cross-surface check of launcher + UI vs substrate truth | 2026-05 | [v2-self-improving-factory spine](archive/v2-self-improving-factory.md) |
| 2 / L — Launcher writes | spine | launcher (`:8503`) becomes the write surface; UI becomes observation-only | 2026-05-27 | [v2-phase-2-launcher-writes.md](archive/plans/v2-phase-2-launcher-writes.md) · [v2-phase-2-late.md](archive/plans/v2-phase-2-late.md) |
| B — Break-glass | track | operator escalate-to-needs-human + pause/resume write-actions in the UI | 2026-05 | [phase-break-glass-controls.md](archive/plans/phase-break-glass-controls.md) |
| G — GitHub presence | track | README / wiki / `.github/` surface brought to mature open-source-repo parity (G0–G7); repo stays private | 2026-05-21 | [phase-github-presence.md](archive/plans/phase-github-presence.md) |
| M — Multi-model | track | per-role model routing (4 adapters) + filesystem harness versioning (`harness/vN/`) + benchmark/compare CLIs | 2026-05-29 | [v2-phase-m-multi-model.md](archive/plans/v2-phase-m-multi-model.md) |
| M-late — Observability | track | telemetry harness-version stamping + Benchmarks page + per-button launcher feedback | 2026-05-29 | [phase-m-late-observability.md](archive/plans/phase-m-late-observability.md) |
| N — Autoresearch | spine | autonomous harness self-improvement: mutation proposer + promotion gate (code N0–N10 merged) | 2026-05-30 | [v2-phase-n-autoresearch.md](archive/plans/v2-phase-n-autoresearch.md) |
| F — Graphical Flow | track | static graphviz issue-state-machine on the Flow page (F0–F5 merged): per-node counts, recent-tick edge highlighting, idle/paused/budget overlay, + the F1 reconciled effective-state lookup (the "Flow doesn't always reflect status" gap fix). `st.graphviz_chart`, no new dep | 2026-06-01 | [phase-f-graphical-flow.md](archive/plans/phase-f-graphical-flow.md) |
| J — Needs-human triage judge | spine | first factory judge (precedes the Phase 3 panel): a holdout-safe Sonnet 4.6 organ classifies each `factory:needs-human` escalation into false_reject / mis_scope / genuine and routes it — false-rejects feed the Phase N proposer (*surface, never mask*), mis-scope → operator re-scope comment, genuine → leave. Idempotent `triage-judge run` sweep + Flow annotation (code J0–J6 merged; +125 tests) | 2026-06-02 | [needs-human-triage-judge-plan.md](needs-human-triage-judge-plan.md) |

> **Open tail — Phase N Manual UAT.** Phase N's build steps N0–N10 are merged, but operator-attended Manual UAT **M1** (live propose→gate cycle on the substrate) and **M2** are still pending sign-off. See the appended UAT bundle in the archived [Phase N plan](archive/plans/v2-phase-n-autoresearch.md). Tracked as the first item in [Roadmap & idea backlog](#roadmap--idea-backlog).

> **Open tail — Phase J accuracy gate.** Phase J's 7 code steps (J0–J6) are merged, but the operator accuracy gate **J7 / M1** (run `triage-judge run` over the live needs-human queue, record classifier accuracy vs ground truth, go/no-go on trusting routing) is pending — and requires a substrate deploy first. See the `## Manual UAT` section of [needs-human-triage-judge-plan.md](needs-human-triage-judge-plan.md) (issue #163).

> **Open tail — Phase F UAT.** Phase F's F0–F5 are merged, but the **F6 / M1** live-substrate operator UAT (confirm the graphviz diagram renders post-deploy, counts/sentinels land on the right nodes, edges highlight on a real tick) is pending — runs on the same substrate redeploy as Phase J's J7/M1. (Distinct M1 from Phase J's — overloaded label.) See the `## Manual UAT` section of [archive/plans/phase-f-graphical-flow.md](archive/plans/phase-f-graphical-flow.md).

> **In progress — Phase CV: Convergence & Valid Measurement (planned 2026-07-06; automated span shipped 2026-07-06).** Phase RG Step 6's soak round 1 concluded 0-for-4: #197/#198 correctly gate-escalated at intake (readiness gate working as designed, zero coder spend), while #195/#196 failed on two **diagnosed factory bugs** — the progress-blind convergence gate escalated a green PR (85/85 tests, one ruff line left), and #196's fix budget burned on byte-identical stale feedback. Phase CV fixes the convergence loop, closes the measurement-validity gaps (G1–G4), freezes the launcher, migrates inference to native-Windows llama.cpp (A1), **pre-registers the open-runtime flip gate** (D6: both admitted archetypes auto-merge zero-OAuth AND both escalation archetypes escalate at intake, two consecutive soak rounds), re-soaks against it, runs the thesis test, and holds a conditional v6 coder bake-off. **Automated span SHIPPED 2026-07-06** (Steps 1-11 + 12-prep — convergence-gate reform, red-gate fix-loop evidence, verdict-vs-gates cross-check, stale-feedback skip, hygiene fixes, measurement gaps G1–G4, launcher freeze, flip-gate pre-registration, and the Windows-inference kit): 12 checkpoint commits `fc68780..21f55b4` on master, issues #263–#274 closed, 2512 tests, mypy/ruff/format clean. **Operator/wait/conditional Steps 12-17 (#275–#281) remain PENDING** — A1 native-Windows inference migration, substrate smoke, the re-soak rounds against D6, run-once judges, the thesis test, and the conditional v6 bake-off — so nothing is deployed or flipped; the live WSL inference path and production posture are UNCHANGED (all Phase CV code is dark/off-path until the operator deploys + flips). `void_furnace.timer` stopped 2026-07-06 pending its Step 13 smoke. Plan: [convergence-valid-measurement-plan.md](convergence-valid-measurement-plan.md).

## V2 — Self-improving factory (forward roadmap)

> Folded in 2026-05-30 from the former [`v2-self-improving-factory.md`](archive/v2-self-improving-factory.md) spine (now archived). Phases 1 & 2 of this spine shipped (see history above); Phases 3–5 below are the unshipped direction.

**Thesis.** V1 proved the factory can autonomously turn an issue into a merged PR on a single bounded target (calculator). V2 closes the loop: factory output is reviewed by specialized advisor LLMs ("judges"), their findings auto-open governance-edit PRs for operator approval, merged edits seed the next iteration — same loop applied to multiple targets. End state: the operator's role shifts from "file issues + watch ticks" to "approve governance PRs + occasionally re-aim the factory." Phase N (autoresearch, shipped) closes this loop on the *factory-machinery* side; Phase 3 below closes it on the *target-product* side.

```
operator-aim → seed issues
        ↓
   Factory tick (Planner → Coder → Critic, holdout-enforced) — V1 substrate, unchanged
        ↓
   PR merged on target
        ↓
   JudgePanel (target judges + factory judges, parallel) — Phase 3
        ↓
   Retro doc + two auto-PRs (target governance + factory machinery) — Phase 3
        ↓
   Operator approves/rejects PRs
        ↓
   Reseed next iteration from judges' next-round recommendations — Phase 3
```

**Operator-side workflow goals.** Two surfaces wrap the autonomous spine: **operator-launcher** (Windows, `:8503`) is the *action* surface (submit issue, launch retro, run substrate ops via a YAML command catalog); **operator-ui** (WSL, `:8502`) is the *observation* surface (Flow / Operator / Health / Benchmarks / Autoresearch — no write actions).

### Phase 3 — Judges & auto-PR loop (the big next lift)

**Goal:** specialized advisor LLMs review factory output, propose governance edits, auto-open PRs. Cadence per-iteration to start. Sub-steps:

- **3a** — judge config format (markdown front-matter + context-pointer list + prompt body + output schema); structured findings YAML (`judge`, `findings[]` with `id`/`severity`/`evidence`/`proposed-edits[]`).
- **3b** — first **target judge** (aesthetics on calculator). Validate against the [2026-05-13 retro](retrospectives/2026-05-13-void_furnace_calc.md): does the judge surface the same findings the human retro did (overflow intent-gap, Windows-Calculator parity)? Baseline measurement.
- **3c** — first **factory judge** (e.g. planner-quality), living in `void_furnace/judges/`, not in the target.
- **3d** — JudgePanel orchestrator: parallel dispatch (concurrency limit + per-judge timeout); aggregate into one retro doc with two sections.
- **3e** — auto-PR: two PRs per iteration (target-governance edits + factory-machinery edits), both linking the retro doc.
- **3f** — reseed: on retro-PR merge, generate next iteration's seed issues from judges' next-round recommendations.
- **3g** (later) — per-handoff judges at Planner→Coder, Coder→Critic, Critic→merge boundaries.
- **3h** (later) — judge learning: track per-judge accept/reject rate, tune configs.

**Decision points:** after 3b/c (useful findings or noise? tune before scaling judge count); after 3e (does the operator trust the PR enough to merge, or need more guardrails?).

**Bifurcated retro-PR pattern:**

| | Target judges | Factory judges |
|---|---|---|
| Reviews | merged PR on target (UI, code, runtime smoke) | iteration's factory artifacts (planner output, critic verdicts, fix-attempt count, cost) |
| Configs live in | `<target-repo>/judges/` | `void_furnace/judges/` |
| Edits PR'd to | target repo (MISSION/FACTORY_RULES/CLAUDE) | void_furnace (Planner/Critic prompts, FACTORY_RULES, gates) |
| Retro location | void_furnace (canonical analysis lives factory-side) | void_furnace (same retro doc, different section) |

### Phase 4 — Multi-target factory infrastructure

**Goal:** factory simultaneously bound to N target repos (precondition for Phase 5). Sub-steps: `targets/` registry with per-target config (4a); `target_id` threaded through iterations/ticks/runs/cost (4b); tick scheduler picks a target per tick (4c); launcher/UI gain a target picker/filter (4d); deploy + reset + iteration CLI parameterized on target (4e).

### Phase 5 — Kids'-learning-apps target binding

**Goal:** prove multi-target by binding a second, less-bounded target. Spin up `void_furnace_kids` (5a); MISSION supporting single-product + catalog modes via per-iteration `mode:` (5b); FACTORY_RULES tuned to learning-app gates (does it teach? age-appropriate? engagement bar?) (5c); CLAUDE.md (5d); `judges/` (aesthetics-for-kids, learning-effectiveness, age-appropriateness, parent-comfort) (5e); first seed issues + first full-pipeline iteration (5f).

### Deferred / future (V2)

- **Per-handoff judges** (3g) and **judge learning** (3h) — defer until per-iteration judges prove their accept rate.
- **Auto-merge of governance PRs** — currently "judges propose, human disposes." Possible once judge accept rate exceeds a threshold.
- **Judge cost budgets** — N judges/iteration = N × context-window; instrument in 3d, optimize later.

### Open architectural questions (answer before Phase 3 lands)

1. **Judge conflict resolution** — when two judges propose opposing edits, does the aggregator pick one, present both, or escalate?
2. **Judge veto power** — does a high-severity finding block the governance PR, surface as a separate urgent issue, or just land in the retro?
3. **Cross-target judge sharing** — can a judge config be reused across targets, or are judges always target-specific copies?
4. **PR rejection feedback** — when the operator rejects a proposed edit, does that signal feed judge-config tuning (3h), get logged, or get discarded?

## Roadmap & idea backlog

Near-term, ordered. Forward stubs live in [`ideas/`](ideas/) ([index](ideas/README.md)); each graduates into a real plan via `/plan-feature`, lands in a recreated `documentation/plans/`, then joins the shipped-history table.

| # | Item | Why now | Next step |
|---|---|---|---|
| 1 | **Phase N Manual UAT M1/M2** | Phase N code is merged but unverified on the live substrate | Operator runs the live propose→gate cycle; sign off the archived Phase N UAT bundle |
| 2 | **Autoresearch observability** ([idea](ideas/idea-autoresearch-observability.md)) | Phase N propose cycles are invisible in real time on Flow / `/Autoresearch` | small `/plan-feature` or UI polish pass |
| 3 | **Self-generated curriculum** ([idea](ideas/idea-curriculum-self-generation.md)) | benchmark suite should track the factory's actual failure modes, not a static hand-authored set | `/plan-feature` after Phase N has ≥5 propose→gate cycles |
| 4 | **Adversarial twin factory** ([idea](ideas/idea-adversarial-twin-factory.md)) | a redteam instance surfaces shipper blind spots on a timer | `/plan-feature`; hard dep on Phase M harness routing |
| — | **V2 Phase 3 — Judges** (above) | the headline V2 lift; closes the target-side loop | scope after the observability polish lands |

## Stack

| Layer | Tool | Why |
|---|---|---|
| Language (factory + target product) | Python 3.12 | Matches `dev/AGENTS.md` standard. |
| Package manager | uv | Fast, lockfile, matches dev convention. |
| LLM | Claude Sonnet 4.6 (exact version recorded in runbook § "Versions in use" at provisioning time). An open-weight/local-model pipeline (harness `v5`+, llama.cpp) is a planned future update — TBD, not yet the default. | Held-out critic needs a strong model; cost-cheaping the safety oracle is the wrong place to save. |
| Claude Code auth | `CLAUDE_CODE_OAUTH_TOKEN` env var (subscription OAuth, not API key) | Uses operator's existing Claude subscription instead of metered API billing. systemd `EnvironmentFile=` injects the token. **Two facts that matter:** (1) the env var name is `CLAUDE_CODE_OAUTH_TOKEN`; (2) if both `CLAUDE_CODE_OAUTH_TOKEN` and `ANTHROPIC_API_KEY` are set, OAuth wins. CLI handles validation/refresh internally. |
| Agent harness | Subprocess-wrapped `claude` CLI | One subprocess per role; minimal framework lock-in; matches coleam00 reference. |
| Factory deps | `python-ulid`, `tenacity` (retry), `pytest`, `ruff`, `mypy` | Enumerated in Step 0.1's `pyproject.toml`. |
| Mutable state | SQLite (`/var/lib/void_furnace/state.db`) | Atomic WAL writes; future-proofs multi-worker V2. |
| Append-only telemetry | JSONL (`/var/lib/void_furnace/telemetry/*.jsonl`) | Cost ledger + tick history; trivially `cat`/`jq`-able. |
| GitHub client | `gh` CLI (pinned version, recorded in runbook) | Auth via PAT; already on every box; avoids Octokit dependency. |
| Runtime substrate | systemd timer + service on Ubuntu 24.04 LTS | Simplest cron-with-locking primitive; no Docker dep for V1. |
| Host | WSL2 (Ubuntu 24.04 LTS under Windows 11) | Runs on the operator's existing machine; no cloud spend; same Ubuntu 24.04 + systemd surface as a VPS would provide. |
| Factory tests | pytest + ruff + mypy (with mocked `claude` subprocess and `gh` calls) | Matches dev/ standard. |
| Factory CI | GitHub Actions on PR | Same gate stack as target repo (set up in Step 0.1). |
| Target product UI | Streamlit on port **8501** | Stays in Python; single-file UI; no JS toolchain. |
| Target product CI | GitHub Actions: pytest + ruff + ruff format --check + mypy + UI headless smoke | Validator gate list mirrors CI exactly (Step 0.2). |

## Core concepts

### Constitution model

Three docs live at the **root of the target repo** (`void_furnace_calc`) and are treated as immutable governance by the factory:

- **`MISSION.md`** — what the product is. Calculator scope, hard invariants, out-of-scope list. The factory may **reject** issues that contradict MISSION.md at triage. Template: [appendix/A](appendix/A-constitution-templates.md).
- **`FACTORY_RULES.md`** — how the factory operates *in this repo*. Triage rules, quality gates (verbatim list), protected files (allowlist of paths the factory may NOT modify), PR size cap (≤200 lines additions+deletions), fix-attempt cap (≤2), reject-bias rule. The validator reads the gate list verbatim.
- **`CLAUDE.md`** — code style + the **exact** shell commands the validator runs as gates: `uv sync`, `uv run pytest -q`, `uv run ruff check .`, `uv run ruff format --check .`, `uv run mypy src`, **and `bash scripts/ui-smoke.sh`** (Streamlit headless smoke). If any command fails, the gate fails.

Conflict precedence: MISSION > FACTORY_RULES > CLAUDE. The factory must surface conflicts as `factory:needs-human` rather than guess.

### Holdout principle

The single most-load-bearing safety property. The **critic** subprocess receives:

- The issue body (the original spec)
- The unified diff of the PR (`gh pr diff`)
- The pytest output (verbatim, including stdout/stderr)
- The UI smoke output (`scripts/ui-smoke.sh` stdout/stderr)
- The CI status output (`gh pr checks`)
- The verbatim `CLAUDE.md` gate list and `FACTORY_RULES.md` gate list

It does **NOT** receive:

- The PR description or PR title (the coder wrote those)
- Commit messages beyond subject line
- The planner's plan doc, notes, or rationale
- The coder's tool-use transcript or self-review
- Any "summary of work" the coder produced

This is enforced by **prompt-template construction** in [../src/void_furnace/prompts/critic.md](../src/void_furnace/prompts/critic.md), assembled by code in [../src/void_furnace/holdout.py](../src/void_furnace/holdout.py). The function signature literally does not accept coder-artifact arguments — type-checked. A unit test (`tests/test_holdout.py`) asserts the constructed critic prompt contains the issue body and diff but does NOT contain known coder-artifact strings.

The critic returns a structured `Verdict` dataclass (see [Modules](#modules-factory-repo)): `outcome ∈ {PASS, NEEDS_FIX, REJECT}` plus reason. PR is auto-merged only on `PASS` + green CI.

### Issue label state machine

Nine labels seeded in target repo (idempotent `gh label create -f`):

```
factory:triaging       — orchestrator picked it up; triage in progress
factory:accepted       — triage passed; ready for coder
factory:in-progress    — coder is working (worktree exists)
factory:needs-review   — PR open; awaiting validator
factory:approved       — validator PASS; ready to merge
factory:needs-fix      — validator NEEDS_FIX; coder gets one more attempt
factory:needs-human    — escalation (rules conflict, fix-cap hit, mission contradicted, subprocess unkillable)
factory:paused         — emergency stop; orchestrator skips ALL work this label is on
factory:rejected       — triage REJECT; closed with comment
```

Repo-level `factory:paused` (set by labeling any open issue with it, OR by a special `factory-paused` issue) is checked **first** every tick — it's the kill switch.

### Run lifecycle

Each unit of work is a **run**, tracked by a `run_id` (ULID, generated via `python-ulid`) and persisted under `/var/lib/void_furnace/runs/<run_id>/`:

```
/var/lib/void_furnace/runs/<run_id>/
├── meta.json             # issue #, role, started_at, ended_at, exit_code
├── clone/                # full git clone of target repo (coder/validator only)
├── prompts/
│   ├── triage.txt        # exact prompt sent to triage subprocess
│   ├── coder.txt
│   └── critic.txt
├── transcripts/
│   ├── triage.log        # raw stdout+stderr from claude subprocess (V1: not parsed)
│   ├── coder.log
│   └── critic.log
├── exit_codes.json       # {triage: 0, coder: 0, critic: 0}
└── cost.json             # per-run summary written at run end (same schema as one ledger row)
```

Transcripts are **raw stdout+stderr capture** for V1; structured JSONL parsing of Claude Code's output is V2 work (the CLI does not emit a stable JSONL format yet). `.log` extension makes that explicit.

**Cost data lives in two places:**
- `runs/<run_id>/cost.json` — per-run summary, written once at run end. Single JSON object with fields `{ts, run_id, role, input_tokens, output_tokens, cache_read_tokens, usd_signal}` — same shape as one `cost_ledger.jsonl` row. Snapshot for postmortem reading.
- `telemetry/cost_ledger.jsonl` — global append-only ledger, one row per Claude Code subprocess invocation. Single-source-of-truth for budget gate. cost.py is the writer for both.

Retention: `scripts/rotate-logs.sh` (Step 0.7) gzips runs older than 30 days into `runs/_archive/<YYYY-MM>/<run_id>.tar.gz`; archives older than 180 days are pruned. Same script truncates `cost_ledger.jsonl` and `ticks.jsonl` at 10 MB by archiving the full file and starting fresh.

### Recovery sweep

Called by orchestrator at the start of every tick. Pure function over GitHub state + SQLite state. Detects and corrects exactly **four inconsistency cases**:

1. **Stranded in-progress issue** — issue labeled `factory:in-progress` with no open PR linked. Cause: coder crashed mid-run. Fix: remove `factory:in-progress`, add `factory:accepted`, drop `runs/<run_id>/` worktree if any.
2. **Unverdicted PR** — PR labeled `factory:needs-review` with no validator comment for the current head SHA. Cause: validator crashed mid-run, OR the coder force-pushed to fix something. Fix: re-validate (next tick will pick it up).
3. **Exhausted fix budget** — issue with `fix_attempts.count >= 2`. Fix: ensure label is `factory:needs-human` (idempotent — may already be set).
4. **Stale lock** — SQLite `per_target_lock` row whose `expires_at` is in the past. Cause: tick crashed without releasing. Fix: delete row.

Each case is covered by a unit test in `tests/test_recovery.py`.

## Data store

**SQLite** (`/var/lib/void_furnace/state.db`) holds mutable state needing concurrency safety. Schema:

```sql
CREATE TABLE per_target_lock (
    issue_number INTEGER PRIMARY KEY,
    run_id TEXT NOT NULL,
    role TEXT NOT NULL,           -- triage|coder|validator
    acquired_at TEXT NOT NULL,    -- ISO8601 UTC
    expires_at TEXT NOT NULL      -- acquired_at + per-role timeout
);

CREATE TABLE fix_attempts (
    issue_number INTEGER PRIMARY KEY,
    count INTEGER NOT NULL DEFAULT 0,
    last_pr_number INTEGER,
    last_attempt_at TEXT NOT NULL
);

CREATE TABLE role_attempts (
    issue_number INTEGER NOT NULL,
    role TEXT NOT NULL,           -- triage|coder|validator
    count INTEGER NOT NULL DEFAULT 0,
    last_attempt_at TEXT NOT NULL,
    PRIMARY KEY (issue_number, role)
);
-- per-role DLQ counter (Phase 1.5 H2). Bumped by triage/validator
-- workflows on subprocess-failure or parse-failure paths; recovery
-- sweep case 5 escalates to factory:needs-human when count >= 2.

CREATE TABLE iteration (
    iteration_id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    seed_issues TEXT NOT NULL,    -- JSON list of issue numbers
    notes TEXT,
    -- V2 Phase A Step 2: version/lineage capture at iteration start.
    factory_version TEXT,         -- git rev-parse HEAD in factory clone
    target_version TEXT,          -- gh api repos/<owner>/<repo>/commits/HEAD
    governance_sha TEXT,          -- sha256(MISSION||FACTORY_RULES||CLAUDE)[:12]
    parent_iteration_id INTEGER REFERENCES iteration(iteration_id)
);

-- V2 Phase A Step 2: per-iteration aggregates materialized view.
-- Canonical source is iterations.jsonl; this is a SQLite cache for
-- UI queries. Rebuild via IterationsLedger.rebuild_sqlite_from_jsonl().
CREATE TABLE iteration_aggregates (
    iteration_id INTEGER PRIMARY KEY REFERENCES iteration(iteration_id),
    computed_at TEXT NOT NULL,
    issues_processed INTEGER NOT NULL DEFAULT 0,
    prs_merged INTEGER NOT NULL DEFAULT 0,
    prs_opened INTEGER NOT NULL DEFAULT 0,
    escalations_needs_human INTEGER NOT NULL DEFAULT 0,
    total_usd_signal REAL NOT NULL DEFAULT 0.0,
    total_input_tokens INTEGER NOT NULL DEFAULT 0,
    total_output_tokens INTEGER NOT NULL DEFAULT 0,
    total_cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    runs_triage INTEGER NOT NULL DEFAULT 0,
    runs_coder INTEGER NOT NULL DEFAULT 0,
    runs_validator INTEGER NOT NULL DEFAULT 0,
    coder_fix_retries_consumed INTEGER NOT NULL DEFAULT 0,
    role_attempt_dlq_hits INTEGER NOT NULL DEFAULT 0,
    wall_clock_s REAL NOT NULL DEFAULT 0.0,
    unkillable_subprocesses INTEGER NOT NULL DEFAULT 0,
    tick_count INTEGER NOT NULL DEFAULT 0,
    noop_tick_count INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX idx_iteration_aggregates_computed_at
    ON iteration_aggregates(computed_at);

-- V2 Phase A Step 2 (schema only; populated by Step 5 analyzer).
CREATE TABLE iteration_score (
    iteration_id INTEGER PRIMARY KEY REFERENCES iteration(iteration_id),
    computed_at TEXT NOT NULL,
    provisional INTEGER NOT NULL,
    gates_passed INTEGER NOT NULL,
    gate_failures TEXT NOT NULL,
    hi_compliance_ratio REAL,
    hi_breakdown TEXT,
    diagnostics TEXT NOT NULL,
    notes TEXT
);
```

> The lockfile is the sole tick-overlap guard; the `tick_singleton`
> table previously documented here was dead schema removed in Phase 1.5
> (`state._init_schema()` runs `DROP TABLE IF EXISTS tick_singleton`
> unconditionally to actively remove it from long-lived `state.db`
> files).

`per_target_lock` acquisition is **self-cleaning**: `state.acquire_target_lock(issue, role, timeout_s)` runs an `IMMEDIATE` transaction that first deletes any row for `issue_number` whose `expires_at < now`, then inserts. No separate janitor process needed.

`iteration` rows are written by `state.iteration_start(seed_issues) -> int` (returns new iteration_id) at the start of an iteration (Step 2.1 + 3.2a) and `state.iteration_end(iteration_id, notes)` at iteration close (Step 3.2c / 3.3). Operator invokes both via the `void_furnace iteration ...` CLI subcommands (defined in Step 1.1 main.py spec).

**JSONL append-only** (`/var/lib/void_furnace/telemetry/`):

- `cost_ledger.jsonl` — one row per Claude Code subprocess: `{ts, run_id, role, input_tokens, output_tokens, cache_read_tokens, usd_signal, iteration_id?}`
- `ticks.jsonl` — one row per orchestrator tick: `{ts, action, issue_number?, run_id?, decision, duration_ms, iteration_id?}` where `action` ∈ `triage|implement|validate|fix-pr|noop|paused`
- `iterations.jsonl` (V2 Phase A Step 2) — two row kinds keyed by `event`:
  - `{event:"iteration.start", ts, iteration_id, seed_issues, factory_version, target_version, governance_sha, notes}`
  - `{event:"iteration.end", ts, iteration_id, aggregates:{...IterationAggregates...}, notes}`

**`usd_signal` semantics:** void_furnace runs on subscription OAuth (KDD-11), so there is no marginal USD cost per Claude Code invocation. `usd_signal` is a synthesized as-if-API-metered estimate computed from token counts and current Anthropic rate-card values, used **solely** as a runaway-loop guard against pathological tick counts. Field is named `usd_signal` (not `usd_est` or `usd`) to make this explicit and prevent drift toward "this is a bill".

**Daily signal budget**: hard cap (default `VF_DAILY_BUDGET_USD=10` in `secrets.env`, configurable). Tick refuses to start a new role if today's `cost_ledger.jsonl` `usd_signal` sum would be exceeded; sets `factory:paused` repo-level if cap hit mid-tick. Resets at 00:00 UTC. The cap is a sanity stop on runaway loops, not a billing constraint.

**Corruption protection**:
- SQLite WAL mode + `PRAGMA synchronous=NORMAL`.
- JSONL writes are O_APPEND single-line; partial write on crash truncates the last line on next read (parser tolerates).
- `runs/<run_id>/` is write-once; never modified after run ends.
- Nightly cron (added in Step 0.7) snapshots `state.db` to `state.db.bak.<date>`; keeps last 7 snapshots.

**Deduplication**:
- Per-target lock prevents two roles working the same issue at once.
- `fix_attempts.count` caps retries; coder is idempotent on its own re-runs (drops worktree, re-clones).
- Validator de-duplicates verdicts: posts at most one `factory:approved` or `factory:needs-fix` comment per PR head SHA.

## Modules (factory repo)

> **Reading note.** Module specs below are reference material for orientation. The archived phase plans under [`archive/plans/`](archive/plans/) carry the normative `Done when:` criteria each module was built against — if a module spec here drifts from a Step's `Done when:`, the phase plan wins.

### `src/void_furnace/types.py`
Shared dataclasses.

**Verdict** (returned by validator):

```python
@dataclass(frozen=True)
class Verdict:
    outcome: Literal["PASS", "NEEDS_FIX", "REJECT"]
    reason: str
    raw_output: str          # claude subprocess stdout (verbatim)
    role: str                # "validator"
    run_id: str
```

**TriageVerdict** (returned by triage):

```python
@dataclass(frozen=True)
class TriageVerdict:
    decision: Literal["ACCEPT", "REJECT", "NEEDS_CLARIFICATION"]
    reason: str
    raw_output: str
    run_id: str
```

**Vocabulary convention.** All verdict-shaped enums use SCREAMING_SNAKE strings. The vocabulary is the safety surface that critic prompt templates parse against; mixed casing invites parser drift. Lowercase appears only in GitHub label names (`factory:accepted`, `factory:rejected`, etc.) — those are GitHub's surface, not ours.

**RoleResult** (returned by `subprocess_runner.run_role`):

```python
@dataclass(frozen=True)
class RoleResult:
    stdout: str
    stderr: str
    exit_code: int
    duration_s: float
    token_usage: dict | None     # parsed from claude --json output if available; else None
    killed: bool                 # True if SIGTERM/SIGKILL fired (timeout)
```

### `src/void_furnace/main.py`
CLI entrypoint. Subcommands:
- `uv run void_furnace tick` — runs one tick and exits (Type=oneshot semantics).
- `uv run void_furnace status` — prints current state from SQLite + last 5 ticks.
- `uv run void_furnace doctor` — preflight: pings `claude -p "ok"` (auth check), `gh auth status` (PAT check), opens SQLite (state-store check), reports disk-free under `/var/lib/void_furnace/`. Exits non-zero on any failure. Used after token rotation and from troubleshooting runbook.
- `uv run void_furnace iteration start <issue_nums...> [--notes "..."]` — wraps `state.iteration_start`, prints new iteration_id.
- `uv run void_furnace iteration end <id> [--notes "..."]` — wraps `state.iteration_end`.
- `uv run void_furnace iteration list` — prints all iterations (id, started_at, ended_at, seed_issues, notes).

### `src/void_furnace/orchestrator.py`
The tick loop:
1. Acquire lockfile at `/var/lib/void_furnace/lock/tick.pid` (exclusive, non-blocking). If held, exit 0 with "already-running, skipping".
2. Run [recovery sweep](#recovery-sweep).
3. Check for `factory:paused` label on any issue; if present, exit 0 with "paused".
4. Check daily `usd_signal` budget; if exceeded, set `factory:paused` and exit 0.
5. Pick one action by priority: **fix-pr > validate > implement > triage**. (Single-worker V1; one action per tick.)
6. Dispatch to corresponding workflow.
7. **Catch `SubprocessUnkillable`:** log structured error to journald, set `factory:needs-human` on the active issue with reason "subprocess unkillable, manual cleanup required", release SQLite lock + lockfile, exit 0.
8. Release lockfile; emit `ticks.jsonl` row.

### `src/void_furnace/github.py`
Thin wrapper around `gh` CLI. Functions: `list_issues_by_label`, `get_issue`, `get_pr_for_issue`, `get_pr_diff`, `get_pr_checks`, `add_label`, `remove_label`, `comment`, `merge_pr`, `close_issue`, `create_pr`. **All `gh` calls use `subprocess.run(args=[...], shell=False)`** — no shell-string interpolation, no shell injection surface. Wrapped with `tenacity` retry on transient (rate-limit, 5xx) failures and a wall-clock timeout per call.

### `src/void_furnace/state.py`
SQLite wrapper. `acquire_target_lock(issue, role, timeout_s) -> bool` (self-cleaning, see [Data store](#data-store)), `release_target_lock`, `get_fix_attempts`, `increment_fix_attempts`, `iteration_start(seed_issues) -> int`, `iteration_end(iteration_id, notes)`, `iteration_list() -> list`. All writes via `IMMEDIATE` transactions.

### `src/void_furnace/cost.py`
Cost ledger writer + daily budget checker. `record(role, run_id, usage_dict)` appends to `cost_ledger.jsonl` AND writes/updates `runs/<run_id>/cost.json`. `budget_exceeded() -> bool` sums today's `usd_signal` vs `VF_DAILY_BUDGET_USD`.

### `src/void_furnace/recovery.py`
Crash-recovery sweep — deterministic side-effecting cleaner implementing **six** enumerated inconsistency cases (extended from the original four in Phase 1.5 H2). The canonical case-by-case reference is [`documentation/wiki/recovery-sweep.md`](wiki/recovery-sweep.md); each case has a detection predicate, an action, and a regression test. Mutations are exactly the documented label / SQLite-row / worktree-dir updates, no others. Not a pure function (it touches GitHub and the filesystem); but the mutation set is fully enumerated, idempotent, and unit-tested.

### `src/void_furnace/subprocess_runner.py`
Wraps `claude` subprocess invocations with the **kill chain**:
1. `subprocess.Popen` with the role prompt as input.
2. Wall-clock cap reached → `proc.terminate()` (SIGTERM).
3. Wait 30s → if still alive, `proc.kill()` (SIGKILL).
4. Wait 5s → if still alive, log + raise `SubprocessUnkillable` (orchestrator catches per main loop step 7).

Exposes `run_role(role: str, prompt: str, cwd: Path, timeout_s: int) -> RoleResult`. Used by all three workflows. Unit-tested via a deliberately-non-cooperative child stub.

### `src/void_furnace/workflows/triage.py`
Reads issue → constructs triage prompt from `src/void_furnace/prompts/triage.md` with **issue body wrapped in `<untrusted_user_content>` block** → invokes `subprocess_runner.run_role` with 3-min cap → parses `TriageVerdict` → updates labels and posts structured comment.

### `src/void_furnace/workflows/coder.py`
1. Clones target repo to `runs/<run_id>/clone/` (fresh full clone; not a shared worktree).
2. Creates branch `factory/issue-<n>-<run_id>`.
3. Constructs coder prompt from `src/void_furnace/prompts/coder.md` with issue body in `<untrusted_user_content>` block, plus verbatim `MISSION.md`, `FACTORY_RULES.md`, `CLAUDE.md` from the cloned target.
4. Invokes `subprocess_runner.run_role` (`cwd` = clone dir) with 20-min cap.
5. Validates PR size cap (≤200 lines via `git diff --stat`) and protected-files allowlist; on violation, sets `factory:needs-human`.
6. Pushes branch; opens PR via `gh pr create` (subprocess args list, not shell-string) with structured body.
7. Sets `factory:in-progress → factory:needs-review`.
8. Cleans up worktree on failure; increments fix_attempts.

### `src/void_furnace/workflows/validator.py`
Implements the [holdout principle](#holdout-principle):
1. Fetches **only** issue body, PR diff, pytest output (by running gate commands from CLAUDE.md verbatim in a fresh worktree clone), UI smoke output, CI status.
2. Calls `holdout.build_critic_prompt(...)`. Asserts no coder-artifact strings present (defensive).
3. Invokes `subprocess_runner.run_role` with 10-min cap.
4. Parses into `Verdict`; sets `factory:approved` (PASS), `factory:needs-fix` (NEEDS_FIX), or `factory:rejected` (REJECT).
5. Posts structured comment with **Dark Factory Validation** header, verdict, reason.

### `src/void_furnace/workflows/auto_merge.py`
Triggered after validator PASS: checks `gh pr checks` for green CI; if green, `gh pr merge --squash --delete-branch`; closes linked issue.

### `src/void_furnace/holdout.py`
`build_critic_prompt(issue_body, diff, pytest_output, ui_smoke_output, ci_status, gates) -> str`. Function signature **does not accept** PR description, commit messages, planner notes, or coder transcript — type-checked. Holdout enforcement is structural, not advisory.

### `src/void_furnace/prompts/`
Markdown prompt templates. **First-class artifacts** — every prompt change is a tracked commit; `tests/test_holdout.py` enforces the critic prompt's exclusion guarantees.

## Project structure

### Factory repo (`void_furnace/`)

```
void_furnace/
├── pyproject.toml
├── README.md
├── plan.md                          # thin pointer to documentation/master_plan.md
├── .gitignore
├── .github/
│   └── workflows/
│       └── ci.yml                   # pytest + ruff + mypy on PR
├── src/
│   └── void_furnace/
│       ├── __init__.py
│       ├── main.py                  # CLI: tick / status / doctor / iteration ...
│       ├── orchestrator.py          # tick loop + SubprocessUnkillable handler
│       ├── github.py                # gh CLI wrapper (shell=False)
│       ├── subprocess_runner.py     # claude subprocess + kill chain
│       ├── workflows/
│       │   ├── __init__.py
│       │   ├── triage.py
│       │   ├── coder.py
│       │   ├── validator.py
│       │   └── auto_merge.py
│       ├── prompts/
│       │   ├── triage.md
│       │   ├── coder.md
│       │   └── critic.md            # HOLDOUT template
│       ├── holdout.py               # build_critic_prompt
│       ├── types.py                 # Verdict, TriageVerdict, RoleResult
│       ├── state.py                 # SQLite (self-cleaning locks + iteration ops)
│       ├── cost.py                  # JSONL ledger + per-run cost.json + budget
│       └── recovery.py              # 6-case crash-recovery sweep
├── tests/
│   ├── conftest.py
│   ├── test_orchestrator.py
│   ├── test_state.py
│   ├── test_cost.py
│   ├── test_subprocess_runner.py    # SIGTERM→SIGKILL escalation
│   ├── test_triage.py
│   ├── test_coder.py
│   ├── test_validator.py
│   ├── test_auto_merge.py
│   ├── test_holdout.py              # critic prompt cannot leak coder artifacts
│   ├── test_main.py                 # CLI subcommand smoke tests
│   ├── test_recovery.py             # 6 inconsistency cases
│   └── e2e/
│       └── README.md                # V2: factory-internal synthetic E2E. Not implemented in V1; Phase 2 against the calculator product is the V1 E2E.
├── scripts/
│   ├── bootstrap-vps.sh             # provision factory user, deps, dirs (Step 0.4 — no clones)
│   ├── clone-repos.sh               # clone private repos using PAT from secrets.env (Step 0.5)
│   ├── install-systemd.sh           # copy units + enable timer
│   ├── smoke-auth.sh                # systemd-run-based auth verification (Step 0.5)
│   ├── deploy.sh                    # git pull + uv sync + systemctl restart
│   ├── rotate-logs.sh               # archive runs/ + truncate JSONLs
│   ├── backup-state.sh              # nightly state.db snapshots
│   ├── reset-target.sh              # nuke target repo back to seed state
│   └── judge-iteration.sh           # one-shot LLM judge per iteration (Step 2.4)
├── systemd/
│   ├── void_furnace.service
│   └── void_furnace.timer
├── documentation/
│   ├── master_plan.md               # this file (canonical plan: status + roadmap + architecture)
│   ├── archive/                     # shipped phase plans + investigations (historical)
│   ├── ideas/                       # forward-direction stubs awaiting /plan-feature
│   ├── appendix/                    # constitution templates, UAT script, etc.
│   ├── wiki/                        # operator + architecture reference pages
│   ├── retrospectives/             # per-iteration target-product reviews
│   └── runbook.md                   # consolidated operator runbook
└── postmortems/
    ├── README.md                    # cadence (per-iteration) + template pointer
    └── _template.md
```

### Target repo (`void_furnace_calc/`)

```
void_furnace_calc/
├── README.md
├── MISSION.md                       # calculator scope + hard invariants
├── FACTORY_RULES.md                 # how factory operates here
├── CLAUDE.md                        # code style + verbatim gate commands (incl. UI smoke)
├── pyproject.toml
├── src/
│   └── void_furnace_calc/
│       ├── __init__.py
│       ├── lib.py                   # add/sub/mul/div
│       ├── cli.py                   # argparse: calc <op> <a> <b>
│       └── ui.py                    # streamlit run, port 8501
├── tests/
│   └── test_lib.py
├── scripts/
│   ├── seed-labels.sh               # gh label create -f for 9 labels
│   └── ui-smoke.sh                  # streamlit headless + curl :8501/_stcore/health
└── .github/
    ├── ISSUE_TEMPLATE/
    │   └── factory-task.md
    ├── PULL_REQUEST_TEMPLATE.md
    └── workflows/
        └── ci.yml                   # pytest + ruff + ruff format --check + mypy + ui-smoke
```

## Key design decisions

**KDD-1. Wrap Claude Code CLI rather than use Anthropic SDK directly.**
Free tool-use loop, file edits, bash, search. Subprocess overhead per role-invocation is negligible (~seconds) compared to the LLM round-trip. Mirrors coleam00; lets us steal proven prompts.

**KDD-2. Holdout principle enforced via prompt-template construction.**
Separate subprocess is necessary but not sufficient. Construction-time enforcement (`build_critic_prompt` signature literally cannot accept coder artifacts) plus a unit test (`test_holdout.py`) makes the property tractable.

**KDD-3. SQLite for mutable state, JSONL for telemetry.**
State needs concurrency safety; SQLite WAL is the simplest tool. Telemetry is append-only and benefits from line-oriented inspectability.

**KDD-4. Single worker for V1.**
Parallel workers multiply every concurrency bug by N. Multi-worker is V2 with its own design pass.

**KDD-5. PR size cap 200 lines.**
Smaller than coleam00's 500 since the V1 product is tiny. Forcing decomposition at 200 lines makes review cheap and tests crisp.

**KDD-6. Reject-bias triage (full classification, not autoaccept).**
Subscription-flat; per-call cost rationale doesn't apply on OAuth. The V1 reason is exercising the triage muscle so V2 can open intake without re-architecting. Reject-bias on ambiguous issues makes the muscle safer to ship.

**KDD-7. Fresh full clone per role, not a shared worktree.**
Full isolation prevents cross-role state leakage; clone of a tiny repo is sub-second; avoids Windows-worktree-pyc-lock bug class.

**KDD-8. Manual UAT is a named operator step, not an optional check.**
Per `feedback_name_manual_verification_handoff.md`, manual gates need explicit operator handoff. Step 2.3 is `--type operator`; build-phase will halt and prompt.

**KDD-9. systemd service is `Type=oneshot` with lockfile.**
Timer-fires-overlap is a real failure mode; oneshot + flock makes overlap impossible to corrupt state. Each tick is a discrete unit; no long-running daemon to leak memory.

**KDD-10. Both repos private for V1.**
Prompt-injection on issue bodies only matters for trusted authors; PAT scope tighter; cost-ceiling failure can't be exploited externally. Promote to public after V1 reproducibility passes if portfolio value warrants.

**KDD-11. Claude Code CLI authenticated via subscription OAuth (`CLAUDE_CODE_OAUTH_TOKEN`), not API key.**
Uses the operator's existing Claude subscription rather than metered API billing — for V1 calculator-scale workloads the subscription fixed-fee subsumes the spend entirely. **Mechanics:** the CLI accepts the OAuth token as the env var `CLAUDE_CODE_OAUTH_TOKEN` (systemd `EnvironmentFile=` injects it the same way an API key would), validates and refreshes the token internally, and prefers OAuth over `ANTHROPIC_API_KEY` if both are set. Operator generates the token once on a browser-equipped machine (local Windows) via the current Anthropic-documented subscription flow, then copies it to the VPS — covered in Step 0.5. The CLI manages refresh; operator does not implement OAuth dance.

> **Re-scoped by Phase OSS (2026-06-03):** the OAuth path is now framed as the **dev/test bridge**, not the autonomous/production target. The open-sourcing roadmap moves the autonomous loop to **open-source/local models** (no paid Anthropic API key); subscription OAuth remains the operative path for development and testing only, and stays in use until the open-model loop is proven end-to-end on the substrate (Phase OSS Steps 8–13). The "OAuth wins over `ANTHROPIC_API_KEY`" behavior is unchanged — see `src/void_furnace/models/anthropic_cli.py` and the provisional open-model config at `harness/v2/models.toml`.
>
> **Step 11 benchmark + Step 12 all-open config (2026-06-04):** the per-role benchmark (`documentation/investigations/open-model-benchmark.md`) pinned the best open model per role vs the Claude baseline. `harness/v3/models.toml` is the resulting **all-open** config — *every* role, including the coder (`ollama_agentic/qwen2.5-coder:7b`), on a local Ollama model; the documented autonomous-default candidate. It is **not** `CURRENT` (v1 still is); the Step 13 substrate soak is the gate that decides promotion. **Key finding:** open models clear an unattended bar for `triage` only — `validator/critic`, `retro`, `replay`, and `coder` are materially below baseline and open models *followed prompt-injection* on the load-bearing roles, so the public flip stays **HELD** and the evidence-backed production target is a *staged* config (triage open, the rest on baseline) until stronger open models land.

**KDD-12. UI headless smoke is a CLAUDE.md gate, not just operator UAT.**
`scripts/ui-smoke.sh` runs `streamlit run --server.headless true` and curls the health endpoint. Validator catches UI-startup regressions before the operator does, preserving the "PR auto-merged on green" property. Aesthetic/UX issues remain operator-judged at UAT.

**KDD-13. All `subprocess.run` calls use `args=[...], shell=False`.**
Issue titles, branch names, and PR titles flow into shell commands. `shell=False` with arg lists removes the shell-injection surface entirely. Documented in `github.py` and enforced in code review.

## Open questions / risks

| Item | Risk | Mitigation |
|---|---|---|
| Claude Code CLI version drift on VPS | New flag/output format breaks subprocess parsing | Pin Claude Code version in `bootstrap-vps.sh`; record in runbook § "Versions in use"; postmortem on any drift |
| Anthropic subscription throttle / 429 | Tick stalls or fails silently when subscription rate window is hit | Treat 429 as transient; `tenacity` retries 3× with exponential backoff inside `subprocess_runner`; if still failing, increment fix_attempts |
| Anthropic API multi-hour outage | Validator can't run; PRs stuck `factory:needs-review` indefinitely | Recovery sweep is idempotent; ticks emit `noop` until API recovers; cost ledger captures zero spend; operator can manually pause via `factory:paused` |
| `CLAUDE_CODE_OAUTH_TOKEN` expires or is revoked | All `claude` subprocess calls 401; tick stalls | CLI logs a clear auth error; operator runs `void_furnace doctor` to confirm 401; regenerates token on local Windows machine, scp's to VPS via the install procedure (Step 0.5), restarts service. Proactive 180-day rotation calendar reminder. Token in `secrets.env` (root:600) — never logged in `cost_ledger.jsonl` or `transcripts/*.log` |
| Anthropic Acceptable-Use Policy compliance | Autonomous code-gen on operator's account must comply with AUP | `documentation/runbook.md` § "Acceptable use" section confirms: operator account, private repos, no third-party code processed; reviewed quarterly alongside PAT rotation |
| Prompt injection in issue body | Adversarial text rewrites factory behavior | Wrap issue body in `<untrusted_user_content>` delimiter; protected-files allowlist enforced post-hoc on coder PR (validator rejects if any protected file modified); private repos limit author surface |
| Runaway loop trips subscription throttle | Pathological tick count consumes subscription rate budget; no $$ burn but throttle locks out legitimate work | Hard daily `usd_signal` cap (`VF_DAILY_BUDGET_USD`) in `secrets.env` synthesizes an as-if-API-metered estimate from token counts as a tick-rate proxy; over-budget triggers `factory:paused`; manual `factory:paused` always available |
| Factory's own bugs corrupt SQLite | `state.db` unreadable; orchestrator can't tick | Nightly cron snapshots `state.db` to `state.db.bak.<date>` (last 7 retained); recovery procedure in runbook |
| GitHub Actions CI flake | Validator sees red CI, fails good PR | Validator re-runs failed CI once via `gh run rerun`; if still red, posts `factory:needs-fix` with CI log excerpt |
| Streamlit UI hangs in headless smoke | Validator blocks on UI gate | `ui-smoke.sh` has 30s timeout on `streamlit run --server.headless true` start + curl `:8501/_stcore/health`; treat hang as gate-fail |
| Two iterations isn't reproducibility proof | "It worked twice" could still be flaky | Documented limitation; V2 runs 5 iterations with fault injection. V1 sign-off explicit about this |
| MISSION.md ambiguity reaches coder | Coder produces valid-but-wrong calculator | Triage explicitly checks each issue against MISSION; rejects if not derivable |
| `factory` user PAT scope creep | One leaked PAT = full target-repo write | Fine-grained PAT scoped to single repo with minimal scopes (issues:write, pull_requests:write, contents:write, metadata:read); 90-day expiry; rotation calendar reminder |
| systemd timer fires while tick is running | Lockfile prevents corruption but ticks queue | `OnUnitActiveSec` semantics + lockfile = naturally skipped; verified in Step 0.6 |
| Subprocess ignores SIGTERM | Tick hangs forever | `subprocess_runner` escalates SIGTERM → 30s → SIGKILL → 5s → raises `SubprocessUnkillable`; orchestrator catches → `factory:needs-human`; tested in `test_subprocess_runner.py` |
| JSONL files grow forever | Disk fill; tick parses get slow | `scripts/rotate-logs.sh` (Step 0.7) truncates at 10 MB into archive; cron-driven daily |
| `runs/<id>/` dirs pile up | Disk fill | Same `rotate-logs.sh` archives runs >30d; prunes archives >180d |

## How to run

> **Runbook role.** `documentation/runbook.md` is the single source for operator procedures (provisioning, secrets bootstrap, troubleshooting, target reset, upgrade, rotation reminders). The build steps under `plans/` fill in named sections of the runbook as their `Files:` deliverable. The "How to run" section below is a fast-path quickstart pulled from runbook content.

### First-time operator quickstart (after build is complete)

**Prerequisites:** WSL2 substrate (Ubuntu 24.04 LTS) provisioned, `bootstrap-vps.sh` run, secrets in place, both repos cloned, systemd timer enabled, `void_furnace doctor` returns 0.

```bash
# 1. SSH to VPS as factory user
ssh factory@<vps-ip>

# 2. Verify timer is active and auth is live
systemctl status void_furnace.timer
# Expected: active (waiting); next trigger in <10m
uv run void_furnace doctor
# Expected: claude OK, gh OK, sqlite OK, disk-free OK

# 3. From your local machine, file a calculator issue in target repo
gh -R <user>/void_furnace_calc issue create \
    --title "lib: implement add/sub/mul/div + tests" \
    --body-file seed-issues/01-lib.md \
    --label "factory:triaging"

# 4. Watch the factory work (SSH to VPS):
journalctl -u void_furnace.service -f
# Expected timeline:
#   t+0–10m:  triage tick → factory:accepted
#   t+10–30m: coder tick  → PR opened with factory:needs-review
#   t+30–40m: validator tick → factory:approved (or factory:needs-fix)
#   t+40m:    auto-merge tick → PR merged, issue closed

# 5. Manual UAT after PRs merge:
git -C ~/void_furnace_calc pull
uv run streamlit run src/void_furnace_calc/ui.py --server.port 8501
# Open http://localhost:8501 (or http://<vps-ip>:8501 over SSH tunnel:
#   ssh -L 8501:localhost:8501 factory@<vps-ip>); perform 4 ops; comment "M1 PASS".
```

### Local dev (factory repo only, on Windows)

```powershell
cd c:\Users\abero\dev\void_furnace
uv sync
uv run pytest -q                  # unit tests with mocked subprocess
uv run ruff check .
uv run mypy src
```

### Updating the factory on the VPS (after a code change)

```bash
ssh factory@<vps-ip>
bash ~/void_furnace/scripts/deploy.sh
# deploy.sh runs:
#   cd ~/void_furnace && git pull --ff-only
#   uv sync
#   sudo systemctl restart void_furnace.service
# After: verify with `uv run void_furnace doctor` and `journalctl -u void_furnace.service -f` on next tick.
```

### Emergency stop

```bash
# Soft stop (factory finishes current tick, then idles):
gh -R <user>/void_furnace_calc issue create \
    --title "factory:paused" \
    --label "factory:paused" \
    --body "manual pause"

# Hard stop (kills timer; current tick may finish):
ssh factory@<vps-ip> sudo systemctl stop void_furnace.timer

# Disable entirely:
ssh factory@<vps-ip> sudo systemctl disable void_furnace.timer
```

### Reproducibility cycle (V1 done-when validation)

```bash
# After first calculator merged successfully:
ssh factory@<vps-ip>
bash ~/void_furnace/scripts/reset-target.sh   # nukes branches, resets main, re-files seeds
uv run void_furnace iteration start <new issue numbers>
# wait 60–90 minutes for second autonomous run to complete
# perform M2 UAT
uv run void_furnace iteration end <id> --notes "iteration 2 result..."
# write postmortems/<date>-iteration-1-2.md synthesizing both runs
```

## Development process

This project uses the **dev/ skill pipeline**: `/plan-init` → `/plan-review` → `/repo-init --plan documentation/master_plan.md` → `/build-phase --plan documentation/master_plan.md`. Each step in the [build phases](#build-phases-summary) is a `/build-step` invocation.

**Reviewer stack** for build-step quality gates:
- Code-only steps (Phase 0 substrate, Phase 1 pipeline, Phase 3.1): `--reviewers code` (4-pass code review without runtime).
- Operator steps (provisioning, secrets, autonomous-run observation, UAT, postmortems): `--type operator` (no reviewer; operator records outcome).
- No `--reviewers full` steps in V1 — the factory has no UI of its own; the calculator UI is judged by UAT (Step 2.3 / 3.2b), not by /build-step.

**RWL boundary:** every code step is implemented in a fresh git worktree by a dev sub-agent, then 4-pass reviewed before merge to master. Defaults per `feedback_build_step_ruff_format_scope.md` apply (gates use `ruff format --check`, never write).

## Build phases summary

> This is the original V1 build-step manifest. For the full shipped history including all V2 phases, see [Status & shipped history](#status--shipped-history). All plan docs are now archived.

| Phase | Goal | Steps | Detail |
|---|---|---|---|
| 0 — Substrate | Repos exist + WSL2 substrate provisioned + systemd timer firing + deploy/rotation/backup scripts ready | 7 | [archive/plans/phase-0-substrate.md](archive/plans/phase-0-substrate.md) |
| 1 — Pipeline | Triage + coder + validator workflows; orchestrator routes correctly; holdout enforced; auto-merge gate; crash recovery handles 6 cases | 6 | [archive/plans/phase-1-pipeline.md](archive/plans/phase-1-pipeline.md) |
| 2 — Calculator product | Factory autonomously builds the calculator (lib + CLI + UI); UAT M1; LLM judge verdict | 4 | [archive/plans/phase-2-calculator.md](archive/plans/phase-2-calculator.md) |
| 3 — Reproducibility gate | Reset target + second autonomous run + UAT M2 + judge verdict + V1 sign-off postmortem | 5 | [archive/plans/phase-3-reproducibility.md](archive/plans/phase-3-reproducibility.md) |
| 4 — V2 deferred | Parallel workers, snapshot DB, multi-target, self-improvement, cost dashboard, etc. — mostly absorbed by the V2 phases above | n/a | [archive/plans/phase-4-deferred.md](archive/plans/phase-4-deferred.md) |

**Total V1 build steps: 22.** All step files share the same format: each step has `Issue:`, `Files:`, `Done when:`, `Flags:`, optional `parallel:` lines, ready for `/repo-init` to seed GitHub issues and `/build-phase` to execute.
