"""CLI for the readiness judge-bench (Phase RG Step 1-prep).

    uv run python -m scripts.readiness_bench [--judge deterministic|local|claude]
        [--model <id>] [--db <path>] [--no-authored]

Builds the labeled set, runs the chosen judge over it, and prints the
Investigation-02-shaped accuracy table (case | ground truth | judge verdict |
correct) plus the accuracy line and a confusion summary.

Only ``--judge deterministic`` runs fully offline. ``--judge local`` and
``--judge claude`` are for the substrate operator step -- with no llama-server
/ no OAuth here they fail toward safe per case (all INTRACTABLE) and simply
score poorly rather than crashing, which is the intended behavior for a dry
run on the build host.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable

from scripts.readiness_bench.judges import (
    DEFAULT_CLAUDE_MODEL,
    DEFAULT_LOCAL_MODEL,
    claude_judge,
    deterministic_judge,
    local_llm_judge,
)
from scripts.readiness_bench.labeled_set import ReadinessCase, build_labeled_set
from scripts.readiness_bench.scorer import format_report, score
from scripts.readiness_bench.verdict import ReadinessVerdict

_JUDGE_CHOICES = ("deterministic", "local", "claude")


def _build_judge(args: argparse.Namespace) -> Callable[[ReadinessCase], ReadinessVerdict]:
    """Bind the selected judge into a ``case -> verdict`` callable."""
    if args.judge == "deterministic":
        return deterministic_judge
    if args.judge == "local":
        model = args.model or DEFAULT_LOCAL_MODEL
        return lambda case: local_llm_judge(case, model_id=model)
    model = args.model or DEFAULT_CLAUDE_MODEL
    return lambda case: claude_judge(case, model_id=model)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="readiness_bench",
        description="Bench candidate readiness feasibility judges (Phase RG Step 1-prep).",
    )
    p.add_argument(
        "--judge",
        choices=_JUDGE_CHOICES,
        default="deterministic",
        help="Which judge to run (default: deterministic -- the only fully-offline path).",
    )
    p.add_argument(
        "--model",
        default=None,
        help="Model id for the local/claude judges (default: the judge's built-in default).",
    )
    p.add_argument(
        "--db",
        default=None,
        help="State-DB path for history-derived cases (default: $VF_STATE_DB or the "
        "production path; absent here -> no history cases).",
    )
    p.add_argument(
        "--no-authored",
        action="store_true",
        help="Exclude the authored specs; bench the canonical (+ history) cases only.",
    )
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point. Returns 0 (the bench always completes; judges that

    cannot reach their model fail toward safe per case rather than error).
    """
    args = _parse_args(argv)
    cases = build_labeled_set(db_path=args.db, include_authored=not args.no_authored)
    judge = _build_judge(args)
    verdicts = [judge(case) for case in cases]
    report = score(cases, verdicts)
    print(f"Readiness judge-bench -- judge={args.judge}, cases={len(cases)}")
    print(format_report(report, judge_name=args.judge))
    return 0


if __name__ == "__main__":  # pragma: no cover -- guard only; main() covered by test_main
    raise SystemExit(main())
