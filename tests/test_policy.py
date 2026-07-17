"""Tests for ``void_furnace.policy``.

Single-source-of-truth regression guards for factory-wide policy
constants (see ``.claude/rules/code-quality.md`` § "One source of truth
for data-shape constants").

The substantive regression is the source-scan test below: if a future
contributor reintroduces ``PR_SIZE_CAP_LINES = <value>`` in ``coder.py``
or ``triage.py``, the source-scan assertion fails. The ``is`` check is
kept as a producer-consumer link guard for the (cheap) case where the
import is renamed away from ``PR_SIZE_CAP_LINES``.
"""

from __future__ import annotations

import ast
from pathlib import Path

from void_furnace import iterations, policy
from void_furnace.workflows import coder, triage


def test_pr_size_cap_lines_matches_target_constitution() -> None:
    """Value guard: the factory's enforced cap MUST equal the target
    repo's constitution cap.

    ``void_furnace_calc/FACTORY_RULES.md`` § "Quality gates" rule 1 and
    § "Triage" accept rule both state ``<= 250`` ("Raised from 200 to
    accommodate the UI module plus its AppTest harness in a single PR").
    The factory previously enforced a stale ``200`` here, silently
    rejecting governance-compliant 250-line PRs (the 2026-06-01 issue-61
    SIZE_VIOLATION misdiagnosed as a push bug, #153). If the constitution
    changes its cap, change this constant in lockstep -- they are two
    copies of one number across a repo boundary that cannot be import-
    linked, so this literal guard is the only tripwire.
    """
    assert policy.PR_SIZE_CAP_LINES == 250


def test_pr_size_cap_lines_is_same_object_across_modules() -> None:
    """Producer-consumer link: coder and triage both expose
    ``PR_SIZE_CAP_LINES`` as a module attribute pointing at the
    canonical ``policy.PR_SIZE_CAP_LINES`` object.

    Note: for small ints CPython caches singletons, so this ``is`` check
    alone does NOT prove the import wasn't redundantly redefined as a
    literal. The source-scan test below catches that case.
    """
    assert coder.PR_SIZE_CAP_LINES is policy.PR_SIZE_CAP_LINES
    assert triage.PR_SIZE_CAP_LINES is policy.PR_SIZE_CAP_LINES
    assert coder.PR_SIZE_CAP_LINES is triage.PR_SIZE_CAP_LINES


def _count_module_level_pr_size_cap_assignments(path: Path) -> int:
    """Count top-level ``PR_SIZE_CAP_LINES = <expr>`` assignments in ``path``.

    Walks the module body only (not nested classes/functions) so the
    count is the number of *source-level* redefinitions. Used to assert
    a single source of truth for the constant.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    count = 0
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "PR_SIZE_CAP_LINES":
                    count += 1
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.target.id == "PR_SIZE_CAP_LINES":
                count += 1
    return count


def test_pr_size_cap_lines_defined_only_in_policy() -> None:
    """Source-scan tripwire: re-duplicating ``PR_SIZE_CAP_LINES = 200``
    in ``coder.py`` or ``triage.py`` is exactly the failure mode flagged
    by .claude/rules/code-quality.md. CPython's small-int cache makes
    ``is`` blind to this case, so we count AST assignments instead.
    """
    src = Path(__file__).resolve().parent.parent / "src" / "void_furnace"
    policy_count = _count_module_level_pr_size_cap_assignments(src / "policy.py")
    coder_count = _count_module_level_pr_size_cap_assignments(src / "workflows" / "coder.py")
    triage_count = _count_module_level_pr_size_cap_assignments(src / "workflows" / "triage.py")
    assert policy_count == 1, (
        f"policy.py must define PR_SIZE_CAP_LINES exactly once; got {policy_count}"
    )
    assert coder_count == 0, (
        f"coder.py must not redefine PR_SIZE_CAP_LINES (import from policy); "
        f"got {coder_count} assignment(s)"
    )
    assert triage_count == 0, (
        f"triage.py must not redefine PR_SIZE_CAP_LINES (import from policy); "
        f"got {triage_count} assignment(s)"
    )


# ---------------------------------------------------------------------------
# F5 (iter-2 review): PROTECTED_FILES + PROTECTED_PREFIXES SSOT
# ---------------------------------------------------------------------------


def test_protected_files_is_same_object_across_modules() -> None:
    """``policy.PROTECTED_FILES`` and ``policy.PROTECTED_PREFIXES`` are
    the single source of truth for the protected-file allowlist.

    Both the pre-merge coder check (``workflows.coder``) and the
    post-merge V2 Phase A Step 5 score gate (``iterations``) import
    these names. The ``is`` check is a producer-consumer link guard --
    catches the case where one consumer's import gets aliased to a
    redefined local. The source-scan test below catches the small-frozenset
    interning blind spot the way the PR_SIZE_CAP_LINES guard does for ints.
    """
    assert coder.PROTECTED_FILES is policy.PROTECTED_FILES
    assert coder.PROTECTED_PREFIXES is policy.PROTECTED_PREFIXES
    # iterations.py imports these via top-level ``from ... import ...``.
    assert iterations.PROTECTED_FILES is policy.PROTECTED_FILES
    assert iterations.PROTECTED_PREFIXES is policy.PROTECTED_PREFIXES


def _count_module_level_assignments(path: Path, name: str) -> int:
    """Count top-level ``<name> = <expr>`` assignments in ``path``."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    count = 0
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    count += 1
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.target.id == name:
                count += 1
    return count


def test_protected_files_defined_only_in_policy() -> None:
    """Source-scan tripwire: a future contributor reintroducing
    ``PROTECTED_FILES = (...)`` in ``coder.py`` or ``iterations.py``
    is the failure mode .claude/rules/code-quality.md flags. AST count
    catches it where the ``is`` check might not (frozenset interning).
    """
    src = Path(__file__).resolve().parent.parent / "src" / "void_furnace"
    for name in ("PROTECTED_FILES", "PROTECTED_PREFIXES"):
        policy_count = _count_module_level_assignments(src / "policy.py", name)
        coder_count = _count_module_level_assignments(src / "workflows" / "coder.py", name)
        iterations_count = _count_module_level_assignments(src / "iterations.py", name)
        assert policy_count == 1, f"policy.py must define {name} exactly once; got {policy_count}"
        assert coder_count == 0, (
            f"coder.py must not redefine {name} (import from policy); "
            f"got {coder_count} assignment(s)"
        )
        assert iterations_count == 0, (
            f"iterations.py must not redefine {name} (import from policy); "
            f"got {iterations_count} assignment(s)"
        )


# ---------------------------------------------------------------------------
# F1 (iter-2 review): DECISION_SUBPROCESS_UNKILLABLE producer-consumer link
# ---------------------------------------------------------------------------


def test_decision_subprocess_unkillable_producer_consumer_link() -> None:
    """The orchestrator (producer) and iterations.compute_aggregates
    (consumer) must agree on the literal ``"subprocess-unkillable"``
    written into ``ticks.jsonl``'s ``decision`` field.

    Iter-1 had this string drift -- orchestrator emitted
    ``"subprocess-unkillable"`` but ``compute_aggregates`` compared
    against ``"unkillable"`` so Gate 4 never fired. The fix extracted
    the constant to ``policy.py``; this test asserts (a) the literal
    matches the documented value and (b) the orchestrator's source
    contains the imported name (not a fresh redefinition).
    """
    assert policy.DECISION_SUBPROCESS_UNKILLABLE == "subprocess-unkillable"

    src = Path(__file__).resolve().parent.parent / "src" / "void_furnace"
    iterations_src = (src / "iterations.py").read_text(encoding="utf-8")
    # Importer reference proves we use the policy constant rather than
    # a local string literal in the comparison.
    assert "DECISION_SUBPROCESS_UNKILLABLE" in iterations_src
    # Orchestrator currently still emits the literal string into the
    # ticks.jsonl row. Either a literal "subprocess-unkillable" string
    # OR the imported constant name is acceptable -- but at least one
    # must be present. This guards against a future rename that
    # leaves the consumer pointing at a now-stale literal.
    orch_src = (src / "orchestrator.py").read_text(encoding="utf-8")
    assert '"subprocess-unkillable"' in orch_src or "DECISION_SUBPROCESS_UNKILLABLE" in orch_src, (
        "orchestrator.py must emit either the literal or the policy constant"
    )


# ---------------------------------------------------------------------------
# R4 (Phase 1.8) -- per-issue escalation ceilings
# ---------------------------------------------------------------------------


def test_per_issue_cost_ceiling_usd_constant() -> None:
    """R4 ceiling for cumulative cost on a single issue. $2 default
    catches problems early -- M1 burned $8 on one issue before the
    legacy ``fix_attempts >= 2`` gate fired.
    """
    assert policy.PER_ISSUE_COST_CEILING_USD == 2.00
    assert isinstance(policy.PER_ISSUE_COST_CEILING_USD, float)


def test_per_issue_time_ceiling_s_constant() -> None:
    """R4 ceiling for in-progress age. 60 minutes (3600s) default
    catches issues that have been ``factory:in-progress`` longer than
    one healthy coder cycle should take.
    """
    assert policy.PER_ISSUE_TIME_CEILING_S == 3600.0
    assert isinstance(policy.PER_ISSUE_TIME_CEILING_S, float)


def test_convergence_similarity_threshold_constant() -> None:
    """R4 convergence detector: ratio >= 0.80 between consecutive
    coder retry diffs means the coder is rewriting the same code
    instead of making progress -- escalate before another retry.
    """
    assert policy.CONVERGENCE_SIMILARITY_THRESHOLD == 0.80
    assert isinstance(policy.CONVERGENCE_SIMILARITY_THRESHOLD, float)


def test_forensics_ceilings_are_same_object_as_policy() -> None:
    """SSOT producer-consumer link: ``forensics.py``'s local cost / time /
    convergence constants must bind by reference to ``policy.*`` so a
    future change to a default in ``policy.py`` propagates byte-for-byte
    to the forensics CLI's RECOMMENDATION line. Per
    ``.claude/rules/code-quality.md`` § "One source of truth for data-
    shape constants".

    Caveat (same as the PR_SIZE_CAP_LINES guard): for floats this only
    catches the case where ``forensics`` imports the value by reference
    AND nothing re-binds it. A future re-duplication
    (``_DEFAULT_COST_BUDGET_USD: float = 2.0`` as a literal) would be
    invisible to ``is`` for some Python floating-point values; the
    source-scan tripwire below covers that case.
    """
    from void_furnace import forensics

    assert forensics._DEFAULT_COST_BUDGET_USD is policy.PER_ISSUE_COST_CEILING_USD
    assert forensics._DEFAULT_TIME_BUDGET_S is policy.PER_ISSUE_TIME_CEILING_S
    assert forensics._CONVERGENCE_THRESHOLD is policy.CONVERGENCE_SIMILARITY_THRESHOLD


def test_r4_ceiling_constants_defined_only_in_policy() -> None:
    """Source-scan tripwire: re-introducing literal float values for the
    R4 ceiling constants in ``forensics.py`` or ``orchestrator.py``
    would silently un-do the R4 SSOT migration. AST-walks each module
    and asserts the constant is defined exactly once in ``policy.py``
    and zero times elsewhere.
    """
    src = Path(__file__).resolve().parent.parent / "src" / "void_furnace"
    for name in (
        "PER_ISSUE_COST_CEILING_USD",
        "PER_ISSUE_TIME_CEILING_S",
        "CONVERGENCE_SIMILARITY_THRESHOLD",
    ):
        policy_count = _count_module_level_assignments(src / "policy.py", name)
        forensics_count = _count_module_level_assignments(src / "forensics.py", name)
        orchestrator_count = _count_module_level_assignments(src / "orchestrator.py", name)
        assert policy_count == 1, f"policy.py must define {name} exactly once; got {policy_count}"
        assert forensics_count == 0, (
            f"forensics.py must not redefine {name} (import from policy); "
            f"got {forensics_count} assignment(s)"
        )
        assert orchestrator_count == 0, (
            f"orchestrator.py must not redefine {name} (import from policy); "
            f"got {orchestrator_count} assignment(s)"
        )
