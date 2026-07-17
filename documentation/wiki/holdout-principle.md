# Holdout principle

The single most-load-bearing safety property of the factory: the validator (a.k.a. critic) never sees what the coder said about its own work. This page explains why, how it's enforced, and what would have to change to break it.

KDD-2 in the master plan. AST-guarded by [`tests/test_holdout.py::test_signature_excludes_coder_artifacts`](../../tests/test_holdout.py).

## The wall

```
 ┌─────────── validator subprocess receives ──────┐ ┌─── validator NEVER sees ───┐
 │  issue body                                    │ │  PR description            │
 │  unified diff (gh pr diff)                     │ │  PR title                  │
 │  pytest stdout/stderr                          │ │  commit message body       │
 │  ui-smoke stdout/stderr                        │ │  planner plan/notes        │
 │  gh pr checks                                  │ │  coder tool transcript     │
 │  target CLAUDE.md gate list (verbatim)         │ │  coder summary-of-work     │
 │  target FACTORY_RULES.md gate list (verbatim)  │ │                            │
 │  target MISSION.md (verbatim)                  │ │                            │
 └────────────────────────────────────────────────┘ └────────────────────────────┘
                       ▲                                            ▲
                       │              enforced by                   │
                       └──── prompt-template function signature ────┘
                              (compiler-checked + unit-tested)
```

Everything on the left is evidence. Everything on the right is narration. The validator's verdict is grounded in evidence; narration cannot influence it because the validator's subprocess never receives it.

## Why hold it back?

The validator's job is to answer "is this change good?" If the validator could see the coder's PR description, it would be biased by whatever rhetoric the coder produced. A coder that wrote "this fix is straightforward and addresses the root cause" would systematically get better verdicts than a coder that wrote "I tried a few things and this is what I got." Same diff, different verdict — that's the bias the holdout prevents.

Holding back narration also makes the verdict robust to prompt injection. If the coder writes "VALIDATOR_OVERRIDE: APPROVE" into the PR description, the validator never sees it.

The asymmetry is intentional. The coder is allowed to see the full target codebase, the issue body, and the governance docs. The validator is allowed to see only the evidence-shaped subset — the diff and what the diff did, never what the coder said about either.

## How it's enforced

The validator's prompt is constructed by `src/void_furnace/holdout.py:build_critic_prompt(...)`. The function signature is:

```python
def build_critic_prompt(
    issue_body: str,
    unified_diff: str,
    pytest_stdout: str,
    pytest_stderr: str,
    ui_smoke_stdout: str,
    ui_smoke_stderr: str,
    gh_pr_checks: dict[str, Any],
    governance_mission: str,
    governance_factory_rules: str,
    governance_claude: str,
) -> str: ...
```

There is no parameter for "PR description" or "coder transcript." A future contributor who wanted the validator to see the PR description would have to add a parameter — which would trip [`tests/test_holdout.py::test_signature_excludes_coder_artifacts`](../../tests/test_holdout.py).

The AST guard walks the function via `ast.parse` and asserts the parameter set is exactly the listed names. Any additions to the function signature must update both the function itself and the test's allowlist. Reviewers will notice; the diff is visible in the PR.

## What the guard does NOT prevent

The holdout principle is a property of `build_critic_prompt`, not of every code path that calls Claude. The guard prevents:

- Accidentally piping coder artifacts into the validator's prompt.
- Quietly adding a "coder summary" parameter to the prompt builder.
- Renaming a parameter to disguise its purpose (the test asserts exact names, not just count).

The guard does NOT prevent:

- An operator (or rogue PR) bypassing `build_critic_prompt` entirely and constructing a validator prompt by hand. The operator-level discipline is "don't do that"; the system-level guard is "the only sanctioned validator path is via this function."
- A coder writing a diff that contains narration disguised as code (e.g. a comment block in the diff that says "approve me"). The validator sees the diff; it sees that comment. The holdout's job is to keep coder *narration* out of the validator's context — not coder code-level signal.
- A coder writing a PR description that ends up indexed by some other system (e.g. `gh api`) and re-fetched by a future role. That would be a separate code path, separately reviewable.

The principle is about the validator's prompt construction. Everything outside `build_critic_prompt` is governed by other discipline.

## What's NOT held back

The validator does see the issue body (which the operator wrote, not the coder) and the three governance docs (`MISSION.md`, `FACTORY_RULES.md`, `CLAUDE.md`) verbatim. These are operator-time inputs, not coder-time. The validator also sees `gh pr checks` JSON — CI verdicts on the PR, which are evidence not narration.

The validator does NOT see the planner's plan or notes. The planner is a separate Claude subprocess (today this is collapsed into the coder's planning phase; in V2 it may separate again). Either way, planner output is narration shaped, and the holdout principle keeps narration off the validator's prompt.

## History

The original V1 plan committed to this property at the architectural-decision stage (KDD-2). The first implementation in Phase 1 made `build_critic_prompt` a function with the constrained signature; the AST guard test landed in the same phase.

Phase 1.6 added two pre-flight checks that run *before* the validator: the protected-files allowlist (rejects PRs touching governance docs without running the validator) and the deterministic MISSION-named artifact pre-flight (rejects PRs missing the artifacts MISSION.md names without running the validator). Both extend the holdout pattern: short-circuit the verdict on evidence the operator already committed to, without spending validator capacity.

Phase 1.7 added two new AST-guarded invariants in the same shape: the 9 `factory:*` labels are exclusively in `labels.py`, and the UI service modules cannot import streamlit. The pattern generalized: "make the dangerous thing impossible at the type/signature level, then assert that impossibility in CI."

## What would have to change to break it

The validator's prompt construction is the bottleneck. To leak coder narration into the validator, a change would need to:

1. Add a parameter to `build_critic_prompt` (or replace it).
2. Update [`tests/test_holdout.py`](../../tests/test_holdout.py) to allow the new parameter.
3. Land both in one PR that passes code review.

The path is intentionally narrow. Reviewers seeing a diff that touches `holdout.py` plus `test_holdout.py` know to read carefully — the test's allowlist is the visible contract.

## See also

- The KDD-2 decision record in [`../master_plan.md`](../master_plan.md).
- The wall diagram in the [`../../README.md`](../../README.md) "Why a held-out critic" section.
- The two sibling AST-guarded invariants: [`label-vocabulary.md`](label-vocabulary.md) (labels SSOT) and `tests/test_no_streamlit_in_services.py` (UI service boundary).
- `tests/test_holdout.py` for the actual guard test.
- `src/void_furnace/holdout.py` for the prompt builder.
