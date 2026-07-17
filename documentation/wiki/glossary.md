# Glossary

Project-specific terms. The factory has accumulated jargon over the build phases; this page is the one place where every term has a definition. Cross-linked from [`faq.md`](faq.md) and the [`index.md`](index.md) TOC.

## Holdout (a.k.a. holdout principle, holdout barrier, KDD-2)

The critic subprocess never sees coder artifacts. The critic's prompt is constructed from the issue body, the unified `git diff`, pytest stdout/stderr, ui-smoke stdout/stderr, `gh pr checks`, and the target repo's `CLAUDE.md` + `FACTORY_RULES.md` verbatim — and nothing else. The PR description, PR title, commit message body, planner notes, and coder tool transcript are structurally excluded.

The enforcement is in the function signature of `src/void_furnace/holdout.py:build_critic_prompt`. Adding a coder-artifact parameter would require changing the signature; the AST guard test [`tests/test_holdout.py::test_signature_excludes_coder_artifacts`](../../tests/test_holdout.py) walks the function and asserts the parameter set. Documentation is not a control — signatures and tests are.

See [`holdout-principle.md`](holdout-principle.md) for the full diagram and rationale.

## KDD-N (Key Design Decision N)

Numbered architectural commitments documented in [`documentation/master_plan.md` § Key design decisions](../master_plan.md). Used as shorthand in plans, postmortems, and PRs.

Most-referenced:

- **KDD-2** — Holdout principle (see above).
- **KDD-11** — Claude Code CLI authenticated via subscription OAuth (`CLAUDE_CODE_OAUTH_TOKEN`), not API key. Different billing model; the factory's tick budget is wall-clock, not per-call. **What runs today:** the live harness (`v1`) runs every role on Claude via OAuth. **Future update (TBD):** a later harness version (`v5`+) will run the loop on an open-weight/local-model pipeline (no paid API key, no subscription); `CURRENT` stays `v1` until that open pipeline is proven to ship mergeable PRs.
- **KDD-13** — `void_furnace_ui` is a separate package from `void_furnace`. The UI service modules cannot import streamlit (AST-guarded). Separation enables the UI to run as a different systemd unit with its own deploy lifecycle.

The full list is in the master plan.

## Run (a.k.a. run_id)

One subprocess invocation of a role (triage, coder, critic, auto-merge). Each run gets a `run_id` (a [ULID](https://github.com/ulid/spec)) and a directory under `runs/<run_id>/` containing `meta.json`, `prompts/`, `transcripts/`, `exit_codes.json`, `cost.json`.

A tick fires zero, one, or two runs depending on what's left to do (e.g. a tick might run triage then coder for the same issue). The run is the atomic unit of factory work; the tick is the dispatch unit.

## Tick

One systemd-triggered invocation of `void_furnace.service`. Fires every 10 minutes. Each tick acquires the lockfile, runs the recovery sweep, picks an issue or PR to advance, dispatches the appropriate role subprocess, writes telemetry, and releases the lock. The orchestrator decides what to do based on label state and the recovery cases.

A tick that finds nothing to do is a no-op tick — the timer fires, the lockfile is acquired and released, and `state.db` shows no new rows. No-op ticks are normal; they cost essentially nothing.

See [`tick-lifecycle.md`](tick-lifecycle.md) for the full sequence.

## Iteration (a.k.a. iteration_id, Gen-N)

A full attempt at building the target product end-to-end. Each iteration starts from a target-repo reset (`scripts/reset-target.sh`) which deletes all factory-authored content and re-files the seed issues; ends when the target either ships (all hard invariants PASS, all seed issues closed with merged PRs) or escalates beyond what the operator wants to retry.

`iteration_id=1` is Gen-0 (the historical baseline that hit zombie PRs). `iteration_id=2` is Gen-1 (in flight at plan-draft time; running against the new Decimal HI-1 + single-surface HI-3 governance). The V2 self-improvement direction frames future iterations as "generations" with the factory mutating its own skills between them.

## Generation (a.k.a. Gen-N)

The V2 framing for an iteration. Generation 0 = the historical baseline (`iteration_id=1`). Generation 1 = the first iteration after target retro edits 1+2 (`iteration_id=2`). Future generations under the V2 self-improvement direction would be produced by the factory mutating its own skills between runs and recording the proposed mutations.

## Governance SHA

The commit hash on the target repo (`void_furnace_calc`) that defines the three governance docs at iteration start. Recorded in `runs/<run_id>/meta.json` so each role's verdict can be traced back to the exact constitution it was working against. Used by retros to identify "which version of MISSION.md was this iteration measured against?"

When the operator edits a governance doc mid-iteration, the next iteration's governance SHA changes; previously-merged PRs are not retroactively re-validated.

## role_attempts

A SQLite table (`role_attempts(issue_number, role, count, last_attempted_at)`) that counts how many times each role has been re-run for a given issue without converging on a verdict. Recovery sweep case 5 escalates `count >= 2` to `factory:needs-human`. Coder fix-attempts are counted in the separate `fix_attempts` table (handled by recovery case 3).

Introduced in Phase 1.5 H2.

## factory_version

The commit SHA of `void_furnace` master at the moment a tick fires. Recorded in `runs/<run_id>/meta.json`. Used by retros to identify which version of the factory produced a given PR, and by iteration aggregates to detect factory-side regressions across versions.

## usd_signal

Synthesized per-tick cost number derived from claude subprocess token counts. The factory runs on subscription OAuth (flat-fee), so `usd_signal` is NOT a real bill — it's a proxy for "how much capacity did this tick consume relative to its peers?" Aggregated in `cost_ledger.jsonl` and surfaced on the Health page in the operator UI.

## factory:* labels

Nine GitHub labels that drive the orchestrator's state machine. Single source of truth: [`src/void_furnace/labels.py`](../../src/void_furnace/labels.py) (`ALL_LABELS` tuple + `LABEL_TO_GROUP` dict). The labels are:

- `factory:triaging`
- `factory:accepted`
- `factory:in-progress`
- `factory:needs-review`
- `factory:approved`
- `factory:needs-fix`
- `factory:rejected`
- `factory:needs-human`
- `factory:paused`

Inline `"factory:..."` string literals outside `labels.py` are AST-guarded against by [`tests/test_labels.py`](../../tests/test_labels.py). See [`label-vocabulary.md`](label-vocabulary.md) for what each label means and which transitions are legal.

## LabelGroup

A `StrEnum` in `labels.py` that classifies the 9 labels into 6 lifecycle groups (INTAKE, IN_FLIGHT, TERMINAL_OK, NEEDS_RETRY, TERMINAL_REJECTED, ESCALATION) plus a 7th UNLABELED group for transient state-machine gaps. Consumed by the operator UI's Flow page to color stage chips and decide whether to surface an issue as "ready to be picked up" or "mid-iteration."

## Three-doc constitution

The set of governance docs the target repo (`void_furnace_calc`) ships with: `MISSION.md`, `FACTORY_RULES.md`, `CLAUDE.md`. The factory reads these verbatim into every role's prompt; precedence is MISSION > FACTORY_RULES > CLAUDE for conflict resolution.

These docs are operator-controlled by design — the factory never edits them. The protected-files allowlist auto-rejects coder PRs that touch them.

## Protected files allowlist

A set of file paths in the target repo that coder PRs are forbidden from modifying. Currently: `MISSION.md`, `FACTORY_RULES.md`, `CLAUDE.md`, `.github/workflows/*.yml`, `ui-smoke.sh`, and `[project.dependencies]` in `pyproject.toml`. Enforced by the validator pre-flight; protected-touch PRs get a verdict of REJECT without the critic ever running.

## Hard Invariant (HI-N)

Numbered properties the target product must satisfy. Defined in the target repo's `MISSION.md`. Each iteration's aggregate scoring evaluates HI compliance (PASS / FAIL / N/A) per invariant.

Current HIs on `void_furnace_calc` after the 2026-05-15 retro edits:

- **HI-1** — `void_furnace_calc.ops` exposes four pure functions (`add`/`subtract`/`multiply`/`divide`) over arbitrary-precision `Decimal`.
- **HI-3** — Single-surface Streamlit UI (Windows-Calculator-style; replaced the original multi-tab UI).

HI-2, HI-4, HI-5 etc. exist in MISSION.md; the V2 Phase A analyzer (`mission_artifacts.py`) auto-scores all of them per iteration.

## Substrate

The runtime environment the factory ships against: WSL2 + Ubuntu 24.04 LTS + systemd timer + `factory` user + `/etc/void_furnace/secrets.env`. Both production and development run on a WSL2 substrate (Ubuntu 24.04 LTS under Windows 11) on the operator's machine.

The substrate is intentionally simple — systemd-as-cron, sqlite-as-state, file-system-as-telemetry. No Docker, no Kubernetes, no message queue. See [`substrate.md`](substrate.md) for the full setup.
