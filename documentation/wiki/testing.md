# Testing

The quality-gate hierarchy. Four gates run on every PR + master push. A separate tier model says how much substrate testing a phase needs before shipping.

## Local + CI gates

The same five commands run locally and in CI:

```powershell
uv sync --extra ui                 # one-time per worktree
uv run pytest -q
uv run mypy src
uv run ruff check .
uv run ruff format --check .
```

CI is `.github/workflows/ci.yml`; it runs the same `--extra ui`-installed venv. Local + CI parity is intentional — a green local run should mean a green CI.

### Baseline

As of plan-draft time: **684 passed, 1 skipped**. The 1 skip is `tests/test_deploy_check_only.py::test_deploy_check_only_runs_dry_run_and_exits_clean` (POSIX-only; needs bash + sudo + systemd).

Tests should never regress below this baseline without a corresponding plan step that documents the change. The `/build-step` skill compares before/after counts and flags regressions.

## What each gate catches

### pytest

Unit + integration tests under `tests/`. Coverage areas:

- Each workflow module (triage, coder, validator, auto-merge) has 5-15 tests covering happy path + edge cases.
- Recovery sweep has 1 test per case (6 tests) + 2 regression tests for bug #51.
- Holdout signature: 1 AST-walk test asserting the parameter set.
- Labels SSOT: 1 AST-walk test asserting no `"factory:..."` literals outside `labels.py`.
- UI services: 1 AST-walk test asserting no `import streamlit` under `services/`.
- UI smoke: 1 Streamlit subprocess test that polls 5 page routes for liveness.
- Iteration scoring: 4 tests covering the 5 gates + the HI analyzer.

### mypy

Strict mode on `src/` only (not `tests/`). The `pyproject.toml` settings are mypy-strict-equivalent. Catches:

- Missing type annotations on public functions.
- Implicit `Any` (banned).
- Optional/None handling errors.
- Generic-type misuse.

The `--extra ui` flag is needed for mypy to resolve `streamlit` + `streamlit_autorefresh` stubs. Without it, mypy reports ~14 import-not-found errors that are entirely environmental.

### ruff check

Lint. The rules are conservative — see `pyproject.toml:[tool.ruff]`. Catches:

- Unused imports / variables.
- Common bug-shaped antipatterns (E + B + F + UP rules).
- Style issues that ruff format doesn't fix.

### ruff format --check

Format check. Asserts every file is byte-identical to what `ruff format` would produce. Run `ruff format .` (without `--check`) to auto-fix.

## Substrate testing tiers

Per [`../../.claude/rules/substrate-testing.md`](../../.claude/rules/substrate-testing.md): unit tests + 4-pass code review are necessary but not sufficient for declaring a phase shippable. The sufficient condition is "ran end-to-end against the real substrate."

Three tiers:

### Tier 1 — substrate smoke

- `void_furnace doctor` exits 0.
- `install-systemd.sh` completes without error.
- One tick fires + writes a `runs/<run_id>/` directory.
- Optionally: one no-op tick + heartbeat shows up.

Wall-clock: ~30 minutes of operator attention. Required for any change to subprocess invocation, systemd units, deploy scripts, or auth flows. The operator's [`operator.md` § M1 — Gen-0 substrate UAT](operator.md) walks this end-to-end.

### Tier 2 — end-to-end iteration

- Reset target.
- Run a full iteration against fresh seed issues.
- All issues either close cleanly or escalate to `factory:needs-human` with operator-clear reasons.
- Iteration aggregate + score CLI commands return real (non-provisional) values.

Wall-clock: 1-8h depending on iteration complexity. Required for changes to the planner/coder/critic pipeline behavior. Captures iteration-time anomalies that Tier 1 doesn't see.

### Tier 3 — reproducibility

- Two consecutive iterations (Gen-N and Gen-N+1) both CLEAN.
- Both produce comparable artifact sets.
- No `factory:needs-human` escalations in either.

Wall-clock: multiple days. Required for the V1 sign-off gate. Phase 1.8 is the current effort to reach this for Gen-1 + Gen-2.

## The 4 substrate-only bugs (V1 lesson)

V1 sign-off shipped 176 unit tests + 4-pass code review (correctness, bugs, test quality, style) all green. Tier 1 substrate UAT immediately surfaced FOUR substrate-only bugs:

1. `deploy.sh` git-auth gap — plain `git pull` against the private-repo URL hangs in non-interactive context. Tests mocked git operations.
2. `subprocess_runner` returned the raw `--output-format json` envelope; workflow verdict-parsers regex-scanned the envelope, found `VERDICT:` preceded by JSON `"result":"` (not start-of-line), regex never matched. Test stubs returned plain text directly, never the actual envelope shape.
3. claude `-p` default permission-mode prompts before Write/Edit/Bash; non-interactive context auto-rejects; coder writes silently fail; claude returns its plan as prose. No test exercised the real claude CLI.
4. `Type=oneshot` + systemd 255 + WSL2 6.6 killed the tick at 14-17s with no log. `systemd-analyze verify` was clean.

All four bugs live in the seam between the Python factory and its environment. Unit tests mocked the seam; code review read the code but didn't run it.

The rule: **"All gates green + 4-pass PASS" is a necessary but not sufficient condition for declaring a phase shippable.**

## AST-guarded invariants

Three structural invariants the test suite asserts via AST walk:

### 1. Holdout signature

[`tests/test_holdout.py::test_signature_excludes_coder_artifacts`](../../tests/test_holdout.py) walks `src/void_furnace/holdout.py:build_critic_prompt`'s argument list and asserts it matches a known allowlist. Adding a coder-artifact parameter would trip the test.

This is the load-bearing safety property (KDD-2). See [`holdout-principle.md`](holdout-principle.md).

### 2. Labels SSOT

[`tests/test_labels.py`](../../tests/test_labels.py) walks every `.py` file under `src/void_furnace/` and asserts no string literal starting with `"factory:"` appears outside `labels.py`. The walk skips docstrings via a per-file id-set.

This prevents the 9 `factory:*` labels from being inlined anywhere — `labels.py` is the only place they're allowed to appear as string literals.

### 3. UI services boundary

`tests/test_no_streamlit_in_services.py` walks `src/void_furnace_ui/services/*.py` and asserts no `import streamlit` / `from streamlit ...` statement. The services layer must stay pure-Python; only the `pages/` layer is allowed to import streamlit.

This enforces the layering: services can be unit-tested without spawning Streamlit; pages drive the UI but contain no business logic.

## Test fixtures

Common fixtures in `tests/fixtures/`:

- `fake_gh.py` — in-memory `gh` surface. Used by workflow tests.
- `fake_claude.py` — captures the prompt passed to `subprocess_runner.run_role` and returns a canned verdict. Used by role-dispatch tests.
- `run_dir_fixtures.py` — pre-populated `runs/<run_id>/` directories.
- `state_fixtures.py` — SQLite state with pre-seeded rows.

**Real subprocess pitfall on Windows:** when a pytest test spawns `uv run <thing>`, kill the entire process tree via `taskkill /T /F /PID`. `proc.terminate()` only kills the `uv` parent, leaving orphan children that keep stderr pipes open and hang the test. See `tests/test_void_furnace_ui/test_app_smoke.py` for the canonical example.

## When to add a test vs trim one

Add a test when:

- A new behavior is being added (the test asserts the new behavior).
- A bug is being fixed (the test demonstrates the bug, then the fix passes it).
- A regression is plausible (especially around AST guards, label SSOT, holdout signature).

Trim a test when:

- It tests an implementation detail that has since changed.
- It tests behavior another test already covers more directly.
- It mocks the seam under test (mock-the-thing-being-tested antipattern).
- It would become tautological if the implementation changed in any direction.

The `/build-step` `--reviewers code` flow includes a dedicated "Test Quality" reviewer whose default bias is trimming.

## See also

- [`developer.md`](developer.md) for setup + running tests locally.
- [`../../.claude/rules/substrate-testing.md`](../../.claude/rules/substrate-testing.md) for the substrate-tier rule.
- The workspace rule `dev/.claude/rules/code-quality.md` for the 4 implementation-time rules (grep-downstream, single-source, wire-shape, integration-test).
- [`operator.md`](operator.md) for the M1 Tier 1 UAT runbook.
- [`holdout-principle.md`](holdout-principle.md) for the load-bearing AST guard.
