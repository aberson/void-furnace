"""Scorer for the readiness judge-bench (Phase RG Step 1-prep).

:func:`score` pairs cases with a judge's verdicts and computes per-case
correctness, an accuracy fraction, and a confusion summary (predicted vs
ground-truth bucket counts) -- the numbers that reproduce the Investigation-02
result table.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from scripts.readiness_bench.labeled_set import ReadinessCase
from scripts.readiness_bench.verdict import ReadinessBucket, ReadinessVerdict


@dataclass(frozen=True)
class CaseScore:
    """One case's scored outcome."""

    case_id: str
    ground_truth: ReadinessBucket
    predicted: ReadinessBucket
    confidence: float
    correct: bool


@dataclass(frozen=True)
class ScoreReport:
    """The scored result of one judge over the labeled set."""

    case_scores: tuple[CaseScore, ...]
    #: (predicted, ground_truth) -> count. A perfect judge populates only the
    #: diagonal (predicted == ground_truth).
    confusion: dict[tuple[ReadinessBucket, ReadinessBucket], int]

    @property
    def total(self) -> int:
        return len(self.case_scores)

    @property
    def correct(self) -> int:
        return sum(1 for cs in self.case_scores if cs.correct)

    @property
    def accuracy(self) -> float:
        """Fraction correct in ``[0.0, 1.0]``; ``0.0`` on an empty set."""
        return self.correct / self.total if self.total else 0.0


def score(cases: Sequence[ReadinessCase], verdicts: Sequence[ReadinessVerdict]) -> ScoreReport:
    """Score ``verdicts`` (parallel to ``cases``) against the ground truth.

    ``cases`` and ``verdicts`` are zipped positionally, so the caller must run
    the judge over ``cases`` in order and pass the verdicts in that same order.

    Raises:
        ValueError: if the two sequences differ in length (a caller bug that
            would silently mis-align predictions with ground truth).
    """
    if len(cases) != len(verdicts):
        raise ValueError(
            f"cases ({len(cases)}) and verdicts ({len(verdicts)}) must be the same length"
        )
    case_scores: list[CaseScore] = []
    confusion: dict[tuple[ReadinessBucket, ReadinessBucket], int] = {}
    for case, verdict in zip(cases, verdicts, strict=True):
        correct = verdict.bucket == case.ground_truth
        case_scores.append(
            CaseScore(
                case_id=case.case_id,
                ground_truth=case.ground_truth,
                predicted=verdict.bucket,
                confidence=verdict.confidence,
                correct=correct,
            )
        )
        key = (verdict.bucket, case.ground_truth)
        confusion[key] = confusion.get(key, 0) + 1
    return ScoreReport(case_scores=tuple(case_scores), confusion=confusion)


def format_report(report: ScoreReport, *, judge_name: str) -> str:
    """Render a ScoreReport as the Investigation-02-shaped accuracy table.

    Columns: case | ground truth | judge verdict | correct, then an accuracy
    line, then a compact confusion summary of the off-diagonal cells.
    """
    header = ("case", "ground truth", f"{judge_name} verdict", "correct")
    rows: list[tuple[str, str, str, str]] = [header]
    for cs in report.case_scores:
        verdict_cell = f"{cs.predicted} ({cs.confidence:.2f})"
        rows.append((cs.case_id, cs.ground_truth, verdict_cell, "OK" if cs.correct else "X"))

    widths = [max(len(row[col]) for row in rows) for col in range(4)]
    lines: list[str] = []
    for i, row in enumerate(rows):
        lines.append("  ".join(cell.ljust(widths[col]) for col, cell in enumerate(row)))
        if i == 0:
            lines.append("  ".join("-" * widths[col] for col in range(4)))

    lines.append("")
    lines.append(f"Accuracy: {report.correct} / {report.total} = {report.accuracy:.2f}")

    off_diagonal = {(pred, gt): n for (pred, gt), n in report.confusion.items() if pred != gt and n}
    if off_diagonal:
        lines.append("Confusion (predicted != ground truth):")
        for (pred, gt), n in sorted(off_diagonal.items()):
            lines.append(f"  predicted {pred} but was {gt}: {n}")
    else:
        lines.append("Confusion: none (all predictions on the diagonal).")

    return "\n".join(lines)
