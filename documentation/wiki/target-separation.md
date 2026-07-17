# Target separation

Why void_furnace and void_furnace_calc are separate repos, what each one owns, and how the no-cross-touch invariant is enforced.

## The two repos

| Repo | Purpose | Visibility | Owners |
|---|---|---|---|
| `aberson/void_furnace` | Factory machinery: orchestrator, workflows, prompts, scripts, tests, operator UI | Private (Phase G keeps it that way) | Operator + factory's PAT (read-only) |
| `aberson/void_furnace_calc` | Target product: Python calculator library + CLI + Streamlit UI | Private | Operator + factory's PAT (read-write via the protected-files allowlist) |

Both repos are owned by the same GitHub user. The separation is logical, not organizational — the factory could in principle target any repo, but as of plan-draft time the only sanctioned target is `void_furnace_calc`.

## What lives in the factory repo

- `src/void_furnace/` — the orchestrator, the 5 workflow modules, the holdout prompt builder, the labels SSOT, the recovery sweep, the SQLite + filesystem + telemetry surfaces, the CLI.
- `src/void_furnace_ui/` — the Streamlit operator UI (5 pages, 8 service modules).
- `tests/` — ~680 tests + 3 AST-guarded invariants (holdout signature, labels SSOT, UI-services-cannot-import-streamlit).
- `scripts/` — `deploy.sh`, `install-systemd.sh`, `reset-target.sh`, `_dashboard.sh`, etc.
- `systemd/` — the 3 unit files (`void_furnace.service`, `void_furnace.timer`, `void_furnace_ui.service`).
- `documentation/plans/` — the plan documents that become GitHub issues.
- `documentation/wiki/` — this wiki.
- `documentation/investigations/` — one-off deep dives that feed plans.
- `documentation/retrospectives/` — per-iteration target-product reviews (cite PRs on `void_furnace_calc`).
- `postmortems/` — dated incident + UAT writeups.
- `seed-issues/*.md` — body templates the Submit page loads.

## What lives in the target repo

- `src/void_furnace_calc/` — the calculator library (`ops.py`, `cli.py`, `__init__.py`).
- `tests/` — pytest suite for the target product.
- `ui-app.py` — the Streamlit calculator UI (port 8501).
- `ui-smoke.sh` — UI smoke test that runs as part of CI.
- `MISSION.md` — what the calculator must be. Hard invariants HI-1 through HI-5 are defined here.
- `FACTORY_RULES.md` — what the factory may do to this repo. The protected-files list lives here.
- `CLAUDE.md` — what gates the factory must run. Verbatim in every role's prompt.
- `.github/workflows/ci.yml` — the target's CI.

The three governance docs (`MISSION.md`, `FACTORY_RULES.md`, `CLAUDE.md`) are the most important files in the target repo. They are read verbatim into every role's prompt. The factory never modifies them — the protected-files allowlist enforces this.

## The no-cross-touch invariant

The factory does NOT modify its own code in the same iteration that modifies target code. Concretely:

- Operator-time edits to factory code go through the factory's plan pipeline (`/plan-feature` → `/build-phase`) and land in `aberson/void_furnace`.
- Factory-time edits to target code go through the target's tick lifecycle (triage → coder → critic → auto-merge) and land in `aberson/void_furnace_calc`.

The two paths never overlap. A factory tick cannot edit factory code; an operator PR cannot edit target code without first updating the governance docs.

This separation is the same boundary as the holdout principle: the factory authenticates against the target via a fine-grained PAT scoped to that one repo. The PAT cannot read the factory repo. The factory's own clone of itself is read-only from the validator's perspective.

## The protected-files allowlist

The factory's coder workflow can write to most of the target repo's files. The protected-files allowlist is the explicit "but not these" list:

- `MISSION.md` — operator-time governance.
- `FACTORY_RULES.md` — operator-time governance.
- `CLAUDE.md` — operator-time governance.
- `.github/workflows/*.yml` — operator-time CI.
- `ui-smoke.sh` — operator-time smoke test.
- `[project.dependencies]` block of `pyproject.toml` — adding/removing deps is operator-time.

A coder PR that modifies any of these files is **auto-rejected** by the validator's pre-flight check, before the critic ever runs. The verdict is REJECT without consuming a critic call.

The allowlist is in `src/void_furnace/policy.py:PROTECTED_FILES` — single source of truth. To add a path to the allowlist, edit `policy.py`; reviewers will see the PR.

## How the factory authenticates against the target

`/etc/void_furnace/secrets.env` on the substrate holds a GitHub fine-grained PAT scoped to `aberson/void_furnace_calc` only. The PAT has:

- `Read & write` on Contents (so the coder can push branches)
- `Read & write` on Issues (so triage can apply labels and post comments)
- `Read & write` on Pull requests (so the validator can post comments + auto-merge can merge)
- `Read` on Metadata (basic repo access)

Critically, the PAT does NOT have access to `aberson/void_furnace`. A compromised PAT can mess up the target but cannot touch the factory.

The PAT is loaded into the factory subprocess via `systemd-run --uid=factory -p EnvironmentFile=/etc/void_furnace/secrets.env` so it never appears in the operator's shell history.

## What happens when an iteration finds a factory bug

The factory cannot fix its own bugs. When an iteration hits a factory bug (recovery sweep escalation, validator parse failure, etc.), the operator's path is:

1. The factory escalates the issue to `factory:needs-human` (recovery case 3, 5, or 6).
2. The operator investigates, identifies the factory bug.
3. The operator files an issue against `aberson/void_furnace` (using `.github/ISSUE_TEMPLATE/factory-bug.yml`).
4. The operator (or `/plan-feature`) writes a plan step to fix the bug.
5. The fix lands on `aberson/void_furnace` master.
6. The operator deploys to the substrate (`scripts/deploy.sh`).
7. The original target issue can now be retried (manually re-labeled, or via a target reset for the next iteration).

This loop is intentionally slow and operator-mediated. The factory is not self-healing; it's self-honest (it escalates rather than masking the failure) and the operator is the bridge between iterations.

The V2 self-improvement direction sketches a path where the factory proposes mutations to its own skills via retro processing. Until that lands, factory bugs are operator-fixed.

## What the wiki page does NOT cover

- **Setting up a NEW target.** That's a Phase 0 concern — see [`../master_plan.md` § Phase 0](../master_plan.md). The short version: create the repo, write the three governance docs, run `scripts/reset-target.sh` to seed it.
- **Migrating an existing repo to be a target.** Not yet supported. The factory expects the `1d12f47` seed commit shape on `void_furnace_calc` and the reset-target script is hardcoded to that. Generalization is V2-ish.
- **Multi-target operation.** Explicitly out of V1 scope.

## See also

- [`factory-architecture.md`](factory-architecture.md) for the factory side.
- [`holdout-principle.md`](holdout-principle.md) for the safety boundary that mirrors this repo boundary.
- [`deploying.md`](deploying.md) for how factory changes ship to the substrate.
- `src/void_furnace/policy.py` for the PROTECTED_FILES allowlist.
- The target repo's `MISSION.md`, `FACTORY_RULES.md`, `CLAUDE.md` — read-only from the factory side.
