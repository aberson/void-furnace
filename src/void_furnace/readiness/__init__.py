"""Readiness-gate classifier package (Phase RG Step 2).

The production home for the readiness verdict schema + the feasibility judge
that decides whether an issue is ready for the open coder. Promoted from the
research bench (``scripts/readiness_bench/``), which now imports from here so
there is ONE source of truth for the classifier rules and the bucket vocabulary.

Public surface:

- :data:`ReadinessBucket` / :class:`ReadinessVerdict` -- the verdict schema
  (:mod:`void_furnace.readiness.verdict`).
- :class:`ReadinessJudge` -- the pluggable judge protocol; the seam where a
  future LLM-backed judge swaps in (:mod:`void_furnace.readiness.judge`).
- :class:`DeterministicReadinessJudge` / :func:`deterministic_judge` -- the
  zero-model v1 classifier.

The deterministic judge makes ZERO model calls (no ``models.toml``, no OAuth),
so it is inherently v5-safe -- see :mod:`void_furnace.readiness.judge` for the
load-bearing non-goal.
"""

from __future__ import annotations

from void_furnace.readiness.judge import (
    DeterministicReadinessJudge,
    ReadinessJudge,
    deterministic_judge,
)
from void_furnace.readiness.verdict import (
    VALID_BUCKETS,
    ReadinessBucket,
    ReadinessVerdict,
)

__all__ = [
    "VALID_BUCKETS",
    "DeterministicReadinessJudge",
    "ReadinessBucket",
    "ReadinessJudge",
    "ReadinessVerdict",
    "deterministic_judge",
]
