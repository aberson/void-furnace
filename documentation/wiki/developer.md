# Developer guide

For editing factory code (the `void_furnace` repo). Operator-side commands live in [`operator.md`](operator.md); substrate-side commands in [`substrate.md`](substrate.md).

## One-time setup

```powershell
git clone https://github.com/aberson/void_furnace.git c:\Users\abero\dev\void_furnace
cd c:\Users\abero\dev\void_furnace
uv sync                  # base deps
uv sync --extra ui       # UI deps (streamlit + streamlit-autorefresh)
```

The `--extra ui` flag is needed for mypy to resolve `streamlit` + `streamlit_autorefresh` stubs. Without it, mypy reports ~14 import-not-found errors that are entirely environmental.

## Local gates

The five commands the CI workflow runs verbatim, in order:

```powershell
uv run pytest -q
uv run mypy src
uv run ruff check .
uv run ruff format --check .
```

Run them before every push. CI on every PR and master push runs the same. The first command is the slowest (~30s); the other three are sub-second.

Test count baseline (2026-06-03, after Phase OSS Steps 1–7): **1794 passed, 2 skipped**. Tests should never regress below this without a corresponding plan step that documents the change.

## Build pipeline

The factory builds itself the same way the operator builds plans: skill chain.

```
/plan-init or /plan-feature   →  documentation/<name>-plan.md
        │
        ▼
/plan-review                  →  gap-check + autofix
        │
        ▼
/plan-wrap                    →  clean-context check + autofix
        │
        ▼
/repo-sync                    →  mint GitHub issues from plan steps
        │
        ▼
/build-phase                  →  walk plan + dispatch /build-step per row
        │
        ▼
/repo-update                  →  commit + update docs + push
```

For a single-step change (typo fix, one-file refactor): `/build-step --problem "..." --issue N --reviewers code` skipping the plan. For a multi-step phase: write the plan, run `/plan-expedite`, run `/build-phase --plan documentation/<file>-plan.md`.

Active forward plans live at `documentation/<name>-plan.md` (e.g. `public-readiness-plan.md`); shipped plans are archived under `documentation/archive/plans/`. Each step in a plan's Build steps section becomes one GitHub issue via `/repo-sync`. The issues are rich bodies (problem + done-when + flags + depends-on) so a fresh-context LLM picking up `/build-step` from the issue alone has enough to work with.

### Public-snapshot tooling (Phase OSS)

`scripts/build-public-snapshot.py --type {factory,calc} --src <repo> --out <dir>` produces a curated, history-free public export: it copies tracked files minus `snapshot-exclude.manifest`, stubs the real prompts (factory mode; canonical stubs in `snapshot-stubs/prompts/`, see `PROMPTS.md`), omits the calc constitution (calc mode), and makes a single commit. `scripts/verify-public-snapshot.py --type {factory,calc} <dir>` is the fail-loud audit gate (secrets, leaked excluded paths, calc-constitution presence, dangling links, cross-project refs). Both run on Windows (Python, no bash). The private origins stay the source of truth; the public repo is a re-runnable export, not a live mirror.

## Running a tick manually

For local debugging (not against the production substrate):

```powershell
cd c:\Users\abero\dev\void_furnace
$env:VF_TARGET_REPO = "aberson/void_furnace_calc"
$env:VF_STATE_DIR = ".\var\state"
$env:VF_RUNS_DIR = ".\var\runs"
uv run void_furnace doctor      # confirm gh + claude auth
uv run void_furnace tick        # one tick
```

Set `VF_CONFIG_DIR` if you want overrides; otherwise defaults from `config.py` apply.

Local ticks run as the current shell's user, not `factory`. They write to local `var/state/` and `var/runs/` instead of `/var/lib/void_furnace/`. The tick still calls real `gh` and real `claude` — there's no fixture mode. To test against a fake gh, override `VF_GH_BIN` to a test stub on PATH.

## Reading transcripts

After a local or substrate tick, the `runs/<run_id>/` directory has everything. Use:

```powershell
# Find the most recent run
Get-ChildItem var/runs | Sort-Object LastWriteTime -Descending | Select-Object -First 1

# Pretty-print meta.json
Get-Content var/runs/<run_id>/meta.json | ConvertFrom-Json | Format-List

# Tail the role's transcript
Get-Content var/runs/<run_id>/transcripts/coder.log -Wait
```

For substrate ticks, `wsl -d Ubuntu -- ls -la /var/lib/void_furnace/runs/` and tail via `journalctl -fu void_furnace.service` or by reading the files directly with `cat` (no secrets in transcripts).

## Worktree hygiene

See the workspace rule `dev/.claude/rules/worktree-hygiene.md` for the workspace-level rules. void_furnace-specific:

- `git worktree add` doesn't carry `.venv/`. Run `uv sync --extra ui` first thing in a new worktree.
- `git worktree remove` from Windows can fail "Permission denied" if a Python process holds open `.pyc` handles. Git's registry usually unregisters anyway; the directory persists on disk. Use `git worktree remove ... --force` to force.
- For surgical edits across worktrees, prefer `git -C <abs-path> ...` over `cd <path> && git ...` — the Bash tool's cwd is unreliable on Windows.

## Holdout principle (KDD-2)

The validator never sees coder-produced artifacts. Enforced by:

- `build_critic_prompt` function signature in `src/void_furnace/holdout.py`
- AST regression guard at `tests/test_holdout.py::test_signature_excludes_coder_artifacts`
- AST-walk guardrail on `mission_artifacts.analyze_iteration` (cannot read coder transcripts)

**Don't relax these.** If a new feature seems to need critic-prompt access to coder artifacts, the design is wrong. See [`holdout-principle.md`](holdout-principle.md) for the full rationale.

## Substrate testing rule

Per [`../../.claude/rules/substrate-testing.md`](../../.claude/rules/substrate-testing.md): unit tests + 4-pass code review are necessary but not sufficient. A phase ships only after the live WSL2 substrate has run it end-to-end. The canonical example is M1 in [`operator.md`](operator.md).

V1's sign-off surfaced 4 substrate-only bugs that 176 unit tests + 4-pass review had missed. The rule that came out of that experience is: **"All gates green + 4-pass PASS" is a necessary but not sufficient condition for declaring a phase shippable.**

## Code-quality rules

Workspace-wide rules at `dev/.claude/rules/code-quality.md`. The four implementation-time rules:

1. **Grep all downstream consumers** when changing a key/id/shape.
2. **One source of truth** for data-shape constants — no duplication.
3. **Audit wire shape** when storage representation changes.
4. **New components require integration tests** through the production caller, not just unit tests of the new module.

These rules came from real regressions across several projects (void_furnace among them); each was missed by extensive unit test suites and caught by smoke testing.

## Adding a workflow

The 5 workflow modules in `src/void_furnace/workflows/` follow a stable pattern:

1. Read input (issue body, PR diff, etc.) via `gh.py`.
2. Construct prompt by reading `prompts/<role>.md` + filling in input.
3. Call `subprocess_runner.run_role(role, prompt, cwd, timeout_s)`.
4. Parse the role's verdict from the subprocess output.
5. Mutate labels via `gh.py` + record transitions in `state.label_transitions`.
6. Post issue/PR comment with verdict summary.

Adding a workflow: clone the existing shape, add a picker case in `orchestrator.pick_work()`, add tests with fixtures from existing tests. Reviewers will gauntlet-check it.

## Adding a recovery case

The 6 cases in `src/void_furnace/recovery.py` follow a stable pattern: a `_caseN_*` function takes the same `(gh_module, state, target_repo, runs_dir)` arguments and returns the count of items it fixed. The module's `sweep()` runs all 6 cases in order.

Adding a case: read [`recovery-sweep.md`](recovery-sweep.md) for the existing six. Write the detection predicate + action + a test that demonstrates the bug and the fix. Wire into `sweep()`. Update the module docstring's enumerated list, [`recovery-sweep.md`](recovery-sweep.md), and the master_plan reference.

## Test patterns

Common fixtures in `tests/`:

- `tests/fixtures/fake_gh.py` — in-memory implementation of the `gh.py` surface. Use for workflow tests.
- `tests/fixtures/fake_claude.py` — captures the prompt passed to `subprocess_runner.run_role` and returns a canned verdict. Use for role-dispatch tests.
- `tests/fixtures/run_dir_fixtures.py` — pre-populated `runs/<run_id>/` directories for forensics + retro tests.
- `tests/fixtures/state_fixtures.py` — SQLite state with pre-seeded rows.

**Real subprocess pitfalls on Windows:** when a pytest test spawns `uv run <thing>`, kill the entire process tree via `taskkill /T /F /PID` — `proc.terminate()` only kills the `uv` parent, leaving orphan children that keep stderr pipes open and hang the test. See `tests/test_void_furnace_ui/test_app_smoke.py` for the canonical example.

## Phase A scoring internals

`src/void_furnace/mission_artifacts.py:analyze_iteration` is the post-PR analyzer that produces HI compliance PASS / FAIL / N/A per hard invariant. It reads:

- The target repo's `MISSION.md` (for HI labels)
- The merged factory PRs' bodies + diffs (for HI references)
- NEVER coder transcripts, planner notes, or PR descriptions (KDD-2 guard)

The 5 gates are evaluated by `compute_score` in `iterations.py`:

1. All seed issues closed
2. All merged PRs validator-approved
3. Zero `factory:needs-human` escalations
4. usd_signal within budget (currently always TRUE; budget is operator-time soft cap)
5. HI compliance ratio above threshold (operator-configurable)

The score CLI command (`void_furnace iteration score <id>`) runs both. Provisional = some HIs N/A or no merged PRs.

## Where to read source

For specific topics:

- Orchestrator tick loop: `src/void_furnace/orchestrator.py`
- 6-case recovery: `src/void_furnace/recovery.py`
- Holdout signature: `src/void_furnace/holdout.py` + `tests/test_holdout.py`
- Label SSOT: `src/void_furnace/labels.py` + `tests/test_labels.py`
- Streamlit UI: `src/void_furnace_ui/app.py` + `services/` + `pages/`
- CLI entry: `src/void_furnace/main.py`

## See also

- [`factory-architecture.md`](factory-architecture.md) — system overview.
- [`tick-lifecycle.md`](tick-lifecycle.md) — one tick in detail.
- [`testing.md`](testing.md) — quality-gate hierarchy.
- [`deploying.md`](deploying.md) — how to ship a factory change to the substrate.
