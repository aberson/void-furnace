"""Tests for the production readiness classifier (Phase RG Step 2).

Covers :func:`void_furnace.readiness.deterministic_judge` and the
:class:`~void_furnace.readiness.DeterministicReadinessJudge` /
:class:`~void_furnace.readiness.ReadinessJudge` seam. The canonical archetypes
are loaded from the REAL calc seed files via the bench's
``scripts.readiness_bench.labeled_set`` (imported here in the TEST only, to
reuse the same 4 ground-truth specs -- production does not depend on the bench).
"""

from __future__ import annotations

from scripts.readiness_bench.labeled_set import canonical_cases
from void_furnace.readiness import (
    DeterministicReadinessJudge,
    ReadinessBucket,
    ReadinessJudge,
    ReadinessVerdict,
    deterministic_judge,
)

# The expected ground-truth mapping for the 4 canonical archetypes. This is the
# scoring key the whole readiness gate is calibrated against.
_EXPECTED: dict[str, ReadinessBucket] = {
    "ops": "TRACTABLE",
    "cli": "ENRICHABLE",
    "ui": "INTRACTABLE",
    "identity": "BLOCKED",
}


# --------------------------------------------------------------------- #
# 4/4 on the canonical archetypes (real seed specs).
# --------------------------------------------------------------------- #


def test_deterministic_judge_scores_four_of_four_on_canonical_key() -> None:
    cases = canonical_cases()
    assert len(cases) == 4
    for case in cases:
        verdict = deterministic_judge(case.spec_text)
        assert verdict.bucket == case.ground_truth, (
            f"{case.case_id}: got {verdict.bucket}, expected {case.ground_truth}"
        )


def test_canonical_ground_truth_matches_expected_map() -> None:
    # Guards that the archetypes actually cover all four buckets (ops->TRACTABLE,
    # cli->ENRICHABLE, ui->INTRACTABLE, identity->BLOCKED) -- a real spec whose
    # ground truth silently changed would otherwise pass the loop above.
    by_id = {c.case_id: c.ground_truth for c in canonical_cases()}
    assert by_id == _EXPECTED


def test_judge_class_scores_four_of_four_on_canonical_key() -> None:
    judge = DeterministicReadinessJudge()
    for case in canonical_cases():
        verdict = judge.classify(case.spec_text)
        assert verdict.bucket == case.ground_truth, (
            f"{case.case_id}: got {verdict.bucket}, expected {case.ground_truth}"
        )


def test_class_and_function_agree() -> None:
    judge = DeterministicReadinessJudge()
    for case in canonical_cases():
        assert judge.classify(case.spec_text) == deterministic_judge(case.spec_text)


# --------------------------------------------------------------------- #
# Load-bearing rule order + enrichment payload.
# --------------------------------------------------------------------- #


def test_streamlit_checked_before_dependency_rule() -> None:
    # The ``ui`` archetype BOTH builds Streamlit AND declares a dependency on
    # ops. The rule order (Streamlit before dependency) must resolve it to
    # INTRACTABLE, not BLOCKED -- the bench's correctness depends on this order.
    spec = "Add a Streamlit surface at ui.py. Depends on Issue 1 (ops) merged first."
    assert deterministic_judge(spec).bucket == "INTRACTABLE"


def test_enrichable_carries_strict_mypy_annotation_enrichment() -> None:
    verdict = deterministic_judge("Add an argparse CLI dispatcher. Depends on Issue 1 (ops).")
    assert verdict.bucket == "ENRICHABLE"
    assert "annotat" in verdict.enrichment.lower()
    assert "mypy" in verdict.enrichment.lower()


# --------------------------------------------------------------------- #
# fail-toward-admit: a novel spec matching no reject/enrich rule -> TRACTABLE.
# --------------------------------------------------------------------- #


def test_fail_toward_admit_novel_spec_is_tractable() -> None:
    # A spec that trips NO reject rule (no Streamlit, no dependency) and NO
    # enrich rule (it already states annotations via the `->` clause) must be
    # admitted, never falsely rejected. This is the production-critical safety
    # direction: a novel-but-feasible issue reaches the coder.
    spec = "Add a pure helper `def clamp(x: int, lo: int, hi: int) -> int:` with tests."
    assert deterministic_judge(spec).bucket == "TRACTABLE"


def test_fail_toward_admit_non_strict_target_is_tractable() -> None:
    # With strict_mypy_target=False the annotation-gap rule does not fire, so a
    # bare novel spec still admits (TRACTABLE) rather than escalating.
    verdict = deterministic_judge("Add a helper function foo.", strict_mypy_target=False)
    assert verdict.bucket == "TRACTABLE"


def test_matched_rule_confidence_is_full() -> None:
    # Every deterministic verdict is a matched rule -> confidence 1.0.
    for spec in ("Build a Streamlit page.", "Add foo. Depends on ui, unmerged.", "Add foo."):
        assert deterministic_judge(spec).confidence == 1.0


# --------------------------------------------------------------------- #
# The ReadinessJudge protocol seam.
# --------------------------------------------------------------------- #


def test_deterministic_judge_satisfies_readiness_judge_protocol() -> None:
    judge = DeterministicReadinessJudge()
    # Structural / runtime-checkable protocol membership.
    assert isinstance(judge, ReadinessJudge)
    # And it duck-types: classify() returns a ReadinessVerdict.
    result = judge.classify("Add a pure helper `def foo() -> None:`.")
    assert isinstance(result, ReadinessVerdict)


def test_judge_used_through_protocol_type() -> None:
    # Bind the concrete judge to the protocol type and use it that way -- the
    # gate would hold a ``ReadinessJudge``, not a concrete class, so a stronger
    # judge can swap in without re-plumbing.
    judge: ReadinessJudge = DeterministicReadinessJudge()
    assert judge.classify("Build a Streamlit app.").bucket == "INTRACTABLE"


def test_non_strict_target_configured_on_the_judge() -> None:
    strict = DeterministicReadinessJudge()
    lenient = DeterministicReadinessJudge(strict_mypy_target=False)
    bare = "Add a helper function foo."
    assert strict.classify(bare).bucket == "ENRICHABLE"
    assert lenient.classify(bare).bucket == "TRACTABLE"


def test_bench_delegates_to_production_one_source_of_truth() -> None:
    """One-source-of-truth guard (drift regression).

    The research bench's deterministic path must BE the production classifier
    (the same function object), not a re-inlined copy. Assert identity (``is``,
    not ``==``) so a future re-duplication of the rule body into the bench fails
    CI -- per ``dev/.claude/rules/code-quality.md`` (one source of truth for
    data-shape constants / logic; regression tests assert ``is``).
    """
    import scripts.readiness_bench.judges as bench_judges

    assert bench_judges._classify_spec is deterministic_judge
