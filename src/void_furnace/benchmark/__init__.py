"""Benchmark runner module (Phase M Step M7).

Public surface:

- :func:`run` -- run a benchmark suite across a role x N models,
  scoring each response via M judges and returning a
  :class:`BenchmarkReport`.
- :class:`BenchmarkReport` -- frozen result bundle (header + per-row
  scores) consumed by :func:`render` / :func:`render_jsonl` and (in
  Phase N) by autoresearch.
- :class:`BenchmarkRow` -- one (prompt, model) cell of the matrix:
  the model's response, cost + latency, and the N-judge score.
- :class:`JudgeScores` / :class:`JudgeScore` -- judge-side dataclasses
  surfaced for callers that want to attach extra judges post-hoc.
- :func:`score` -- score one (prompt, response) pair across N judges.
- :data:`ANCHORS` / :class:`AnchorPair` -- frozen known-good / known-garbage
  calibration pairs per suite (Phase CV Step 9, G4); the permanent
  instrument-calibration layer asserting ``score(good) > score(garbage)``.
- :func:`render` / :func:`render_jsonl` -- markdown + JSONL output.

Tests inject deterministic stub model clients via the ``*_client_factory``
seams on :func:`run` and :func:`score`; production callers omit them and
get the real :func:`void_furnace.models.factory.get_client` factory.

No real LLM calls happen in CI -- the CI test suite always passes stubs.
"""

from __future__ import annotations

from void_furnace.benchmark.anchors import ANCHORS, AnchorPair
from void_furnace.benchmark.judge import JudgeScore, JudgeScores, score
from void_furnace.benchmark.report import render, render_jsonl
from void_furnace.benchmark.runner import BenchmarkReport, BenchmarkRow, run

__all__ = [
    "ANCHORS",
    "AnchorPair",
    "BenchmarkReport",
    "BenchmarkRow",
    "JudgeScore",
    "JudgeScores",
    "render",
    "render_jsonl",
    "run",
    "score",
]
