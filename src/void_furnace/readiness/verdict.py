"""Readiness verdict schema: the four buckets + the verdict dataclass.

Production home for the readiness-gate types (Phase RG Step 2). These were
promoted out of the research bench (``scripts/readiness_bench/verdict.py``),
which now imports them from here instead of defining its own copies -- there is
exactly ONE source of truth for the bucket vocabulary and the verdict shape.

This is the 4-bucket analogue of the 3-bucket needs-human triage verdict
(:mod:`void_furnace.judges.needs_human_triage`), and follows the same
single-source-``Literal``-plus-``get_args``-tuple idiom.

The four readiness buckets (single source of truth: :data:`ReadinessBucket`):

- ``TRACTABLE``   -- the open coder (coder-30b) can complete this issue as
  specified; admit it to the coder.
- ``ENRICHABLE``  -- a fixable spec gap (e.g. a strict-mypy annotation clause
  the coder can't infer); enrich the spec, then admit.
- ``INTRACTABLE`` -- outside the coder's reliable envelope even well-specified
  (e.g. a Streamlit surface); escalate to a human.
- ``BLOCKED``     -- depends on unmerged / not-yet-tractable work; escalate.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, get_args

# Single source of truth for the four valid buckets. The classifier, the judge
# protocol, the bench parser/scorer, and the tests all reference this -- do NOT
# duplicate the literal list. The runtime tuple is derived from the Literal
# alias with ``get_args`` so a future bucket added to one is added to both (the
# triage-judge idiom).
ReadinessBucket = Literal["TRACTABLE", "ENRICHABLE", "INTRACTABLE", "BLOCKED"]

#: Runtime tuple of valid bucket strings, derived from the Literal alias so
#: there is exactly ONE place that lists the bucket names.
VALID_BUCKETS: tuple[ReadinessBucket, ...] = get_args(ReadinessBucket)


@dataclass(frozen=True)
class ReadinessVerdict:
    """A readiness verdict: which bucket, how confident, why, and any enrichment.

    Attributes:
        bucket: One of :data:`VALID_BUCKETS`.
        confidence: Float in ``[0.0, 1.0]``. The deterministic classifier
            emits ``1.0`` for a matched rule; an LLM-backed judge (a future
            :class:`~void_furnace.readiness.judge.ReadinessJudge`) would emit a
            calibrated value.
        reasoning: A one-sentence rationale for the bucket.
        enrichment: The exact spec addition to make when ``ENRICHABLE`` (e.g.
            the strict-mypy full-annotation requirement); ``""`` otherwise.
    """

    bucket: ReadinessBucket
    confidence: float
    reasoning: str
    enrichment: str
