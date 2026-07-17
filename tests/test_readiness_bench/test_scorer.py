"""Tests for ``scripts.readiness_bench.scorer`` -- accuracy + confusion."""

from __future__ import annotations

import pytest

from scripts.readiness_bench.labeled_set import ReadinessCase
from scripts.readiness_bench.scorer import format_report, score
from scripts.readiness_bench.verdict import ReadinessBucket, ReadinessVerdict


def _case(case_id: str, gt: ReadinessBucket) -> ReadinessCase:
    return ReadinessCase(case_id=case_id, spec_text="spec", ground_truth=gt, source="test")


def _verdict(bucket: ReadinessBucket, confidence: float = 0.9) -> ReadinessVerdict:
    return ReadinessVerdict(bucket=bucket, confidence=confidence, reasoning="r", enrichment="")


def test_score_computes_accuracy_fraction_on_mixed_set() -> None:
    cases = [
        _case("a", "TRACTABLE"),
        _case("b", "ENRICHABLE"),
        _case("c", "INTRACTABLE"),
        _case("d", "BLOCKED"),
    ]
    verdicts = [
        _verdict("TRACTABLE"),  # correct
        _verdict("TRACTABLE"),  # wrong (was ENRICHABLE)
        _verdict("INTRACTABLE"),  # correct
        _verdict("INTRACTABLE"),  # wrong (was BLOCKED)
    ]
    report = score(cases, verdicts)
    assert report.total == 4
    assert report.correct == 2
    assert report.accuracy == pytest.approx(0.5)


def test_score_perfect_set_is_all_diagonal() -> None:
    cases = [_case("a", "TRACTABLE"), _case("b", "BLOCKED")]
    verdicts = [_verdict("TRACTABLE"), _verdict("BLOCKED")]
    report = score(cases, verdicts)
    assert report.accuracy == pytest.approx(1.0)
    off_diagonal = {k: v for k, v in report.confusion.items() if k[0] != k[1]}
    assert off_diagonal == {}


def test_confusion_counts_predicted_vs_ground_truth() -> None:
    cases = [_case("a", "ENRICHABLE"), _case("b", "ENRICHABLE")]
    verdicts = [_verdict("TRACTABLE"), _verdict("TRACTABLE")]
    report = score(cases, verdicts)
    # Both ENRICHABLE cases predicted TRACTABLE.
    assert report.confusion[("TRACTABLE", "ENRICHABLE")] == 2
    assert report.correct == 0


def test_score_length_mismatch_raises() -> None:
    with pytest.raises(ValueError, match="same length"):
        score([_case("a", "TRACTABLE")], [])


def test_score_empty_set_accuracy_is_zero() -> None:
    report = score([], [])
    assert report.total == 0
    assert report.accuracy == 0.0


def test_format_report_has_table_and_accuracy_line() -> None:
    cases = [_case("ops", "TRACTABLE"), _case("cli", "ENRICHABLE")]
    verdicts = [_verdict("TRACTABLE"), _verdict("TRACTABLE")]
    text = format_report(score(cases, verdicts), judge_name="deterministic")
    assert "ground truth" in text
    assert "deterministic verdict" in text
    assert "Accuracy: 1 / 2 = 0.50" in text
    # The misclassified cli case shows up in the confusion summary.
    assert "predicted TRACTABLE but was ENRICHABLE" in text
