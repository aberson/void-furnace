# Appendix A — Constitution templates

> Master plan: [`../master_plan.md`](../master_plan.md)

Every target repo the factory builds against is governed by a **three-doc constitution**:

- `MISSION.md` — what to build (product scope + hard invariants).
- `FACTORY_RULES.md` — triage policy + the quality gates a PR must clear.
- `CLAUDE.md` — code style + the gate commands the validator runs verbatim.

The factory treats all three as **read-only** and auto-rejects any PR that would modify them.

The templates below are **generic illustrations of the shape** each doc takes — replace the
`<bracketed>` placeholders with your product's specifics. They are intentionally NOT the
governance of any particular target: each project authors its own, and the `void_furnace_calc`
target keeps its real constitution docs in its own (private) repo rather than reproducing them
here.

## `MISSION.md` (target repo)

```markdown
# <Product name> — Mission

## What this is
<One or two sentences: what the product is, and that it is the product this factory builds.>

## Hard invariants
- INV-1: <a precise, individually testable property the product must always hold>.
- INV-2: <the error-handling contract — e.g. invalid input raises a structured error, never a
  silent wrong answer>.
- INV-3: <an interface contract (UI / CLI / API) every build must preserve>.
- <number each invariant; keep them few, precise, and each testable on its own>.

## Out of scope (v1)
- <features deliberately excluded, so the factory rejects scope-creep issues at triage>
```

## `FACTORY_RULES.md` (target repo)

```markdown
# Factory Rules

## Triage
- Accept: issues derivable from MISSION.md and within the PR-size cap.
- Reject: issues that contradict a Hard Invariant.
- Needs-clarification: issues ambiguous on testable behavior.
- Reject-bias: when in doubt, reject with a clarifying question rather than guess.

## Quality gates (all must pass for approval)
1. PR size within the line cap (additions + deletions).
2. Dependency install succeeds.
3. Test suite exits 0.
4. Lint exits 0.
5. Format check exits 0.
6. Type check exits 0.
7. <any project-specific smoke check> exits 0.
8. CI green on the PR head SHA.
9. No protected files modified.
10. Critic verdict = PASS.

## Protected files
The factory must never modify these — PRs touching them are auto-rejected:
- `MISSION.md`, `FACTORY_RULES.md`, `CLAUDE.md`
- `.github/**`
- <any smoke-test script>
- the dependency block of the build config (dependency additions must escalate to a human)

## Limits
- Fix attempts per issue before escalating to a human: <small N>.
- Maximum PR open time before auto-close: <duration>.
```

## `CLAUDE.md` (target repo)

```markdown
# Code style + gates

## Gate commands
The validator runs these verbatim, in order, in a fresh worktree. List one command per numbered
line under this heading — the validator parses the list directly from it:
1. `<install dependencies>`
2. `<run the test suite>`
3. `<run the linter>`
4. `<run the format check>`
5. `<run the type checker>`
6. `<run the smoke check>`

## Style
- <language + version; type-hint policy>.
- <the formatter / linter config the project follows>.
- One implementation, multiple consumers — never duplicate core logic across entry points.
- <test conventions>.
```
