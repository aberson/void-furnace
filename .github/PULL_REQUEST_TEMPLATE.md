<!--
Thanks for the PR. Please fill out the sections below. The plan reference and
code-quality checklist are load-bearing — see CONTRIBUTING.md.
-->

## Change description

<!-- What does this PR do? Free text. Keep it tight; the plan reference below
carries the deeper context. -->

## Plan reference

<!-- Link to the relevant plan at documentation/plans/<name>.md, or write
"N/A for one-offs" for trivial fixes (typos, version bumps, doc nudges). -->

## Code-quality discipline checklist

Reference: `dev/.claude/rules/code-quality.md` (four implementation-time rules
learned from real regressions; each was missed by extensive unit-test suites).

- [ ] Grepped all downstream consumers if changing a key/id/shape
- [ ] Single source of truth for data-shape constants (no duplication)
- [ ] Audited wire shape if storage representation changed
- [ ] New components have integration tests through the production caller

If a box does not apply, mark it `[N/A]` and say why in one line.

## Substrate testing tier reached

Pick one (see `.claude/rules/substrate-testing.md` for the rationale):

- [ ] Unit — pytest only. Pure-Python change, no subprocess surface touched.
- [ ] Tier 1 substrate smoke — `doctor` + `install-systemd.sh` + watched one
      tick on the live WSL2 substrate.
- [ ] Tier 2 end-to-end — full iteration against a real target repo.

## Holdout invariant

- [ ] No changes to validator prompt construction surface (KDD-2). Reference
      test: `tests/test_holdout.py::test_signature_excludes_coder_artifacts`.

If this PR touches `src/void_furnace/holdout.py`, the critic prompt, or the
protected-files allowlist, explain why in the change description and link the
plan step authorising it.

## Plan step / issue

<!-- e.g. Closes #123, or Refs #45 (Phase G1). -->
