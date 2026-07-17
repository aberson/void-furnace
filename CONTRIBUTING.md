# Contributing to void_furnace

Solo maintainer; PRs welcome but expect slow review. The plan pipeline is the
load-bearing artifact, not the issue tracker.

If you are landing here because you want to use the factory against your own
target repo: read `README.md` and `documentation/master_plan.md` first. The
factory is opinionated — it has a `MISSION.md`/`FACTORY_RULES.md`/`CLAUDE.md`
three-doc constitution it expects of any target repo, and a holdout principle
the critic depends on. Most "contributions" really want to be forks.

## How this project actually moves

Work flows through a sequence of skills (slash commands in Claude Code), in
this order:

```
/plan-init   or   /plan-feature        produce documentation/plans/<name>.md
        |
        v
/plan-review                           gap-check the plan
        |
        v
/plan-wrap                             clean-context check; plan must be
                                       self-contained before repo-sync
        |
        v
/repo-init   or   /repo-sync           mint GitHub issues from plan steps
        |
        v
/build-phase   or   /build-step        execute steps autonomously
        |
        v
/repo-update                           commit, update docs, push
```

The canonical work surface is `documentation/plans/`. Each plan in there
defines the build steps; each build step becomes one GitHub issue;
`/build-phase` walks the plan and dispatches `/build-step` per row. If a
proposed change cannot be expressed as a plan step (or a small set of them),
it almost certainly belongs in an existing plan instead of a new one — open
an issue and ask.

## If you want to contribute

1. **File an issue first.** Use one of:
   - `.github/ISSUE_TEMPLATE/factory-bug.yml` — misbehavior in the factory
     pipeline.
   - `.github/ISSUE_TEMPLATE/docs-gap.yml` — documentation gap or error.
2. **Discuss in the issue before opening a PR.** Cold PRs against a solo
   project rarely land; alignment on what to build is the expensive step.
3. **For non-trivial proposals**, expect the work to flow through a plan
   document at `documentation/plans/` before any code lands. `/plan-feature`
   is the right starting point for anything bigger than a one-line typo fix.

## PR requirements

Before submitting a PR, all of these must be green locally:

```
uv run pytest -q
uv run mypy src
uv run ruff check .
uv run ruff format --check .
```

The factory's CI workflow runs the same gates on every PR. Tests must pass;
mypy must be clean on `src/`; ruff (both lint and format) must be clean on
the whole tree. The Python version is pinned to 3.12 — match that locally.

## Code-quality rules

The workspace ships four hard-earned implementation rules at
`dev/.claude/rules/code-quality.md`. Read them before opening any PR that
changes a data shape, schema, key/id format, or wires a new component into
production:

- **Grep all downstream consumers** when changing a key/id shape.
- **One source of truth** for data-shape constants — no duplication.
- **Audit wire shape** when storage representation changes.
- **New components require an integration test** through the production
  caller (not just unit tests of the new module in isolation).

The PR template's "code-quality discipline" checklist makes you affirm these
explicitly when relevant.

## What NOT to PR

- **Changes to the target repo's governance docs** (`MISSION.md`,
  `FACTORY_RULES.md`, `CLAUDE.md` in `void_furnace_calc/`). Those are
  operator-controlled by design — see `FACTORY_RULES.md` for why. A PR that
  alters governance from outside the operator's local checkout will be
  closed.
- **Changes that relax the holdout principle.** The critic never sees coder
  artifacts. This is enforced by `tests/test_holdout.py::test_signature_excludes_coder_artifacts`
  and by the protected-files allowlist. If you have a reason to relax it,
  open an issue and convince the maintainer first — don't ship a PR.
- **Changes to the protected-files allowlist** without a plan step approving
  the change. The allowlist guards `MISSION.md`/`FACTORY_RULES.md`/`CLAUDE.md`,
  CI workflows, `ui-smoke.sh`, and `pyproject.toml` deps in the target repo.
- **New dependencies** without justification in the PR body. Each dep is a
  long-term maintenance cost; the bar is "we couldn't do this without it,"
  not "this would be nice."

## Substrate testing tier

For changes that touch the Python factory <-> claude CLI <-> git <-> gh CLI
<-> systemd seam, declare which substrate testing tier you reached in your
PR description:

- **Unit** — pytest only. Adequate for pure-Python changes with no subprocess
  surface.
- **Tier 1 substrate smoke** — `doctor` + `install-systemd.sh` + watched one
  tick on the live WSL2 substrate. Required for any change to subprocess
  invocation, systemd units, deploy scripts, or auth flows.
- **Tier 2 end-to-end** — full iteration against a real target repo. Required
  for changes to the planner/coder/critic pipeline behaviour.

See `.claude/rules/substrate-testing.md` for the rationale (four substrate-only
bugs survived 176 unit tests + 4-pass code review during V1 sign-off).

## Reporting security issues

Do not open a public issue for security reports. See `SECURITY.md`.
