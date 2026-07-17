"""Factory judges (Phase 3 "3c" home; first member: the needs-human
triage judge, Phase J).

A factory judge is a focused, holdout-safe, critic-class organ (Sonnet
4.6 via subscription OAuth) that classifies a factory-side artifact and
routes it. The needs-human triage judge classifies each
``factory:needs-human`` escalation into ``false_reject`` / ``mis_scope``
/ ``genuine`` and (in later Phase J steps) routes it.

Public surface (Phase J Step 0 ships the schema + lenient parser; Phase J
Step 2 adds the model-invocation classifier; sweep + CLI + routing arrive
in later steps):

- :class:`TriageVerdict` -- frozen dataclass capturing one classification.
- :data:`TriageBucket` -- the ``Literal`` bucket alias.
- :data:`VALID_BUCKETS` -- runtime tuple of valid bucket strings (single
  source of truth).
- :func:`parse_triage_verdict` -- lenient LLM-response parser that fails
  toward the human (safe-default ``genuine`` verdict) on bad input.
- :func:`classify` -- invokes Sonnet 4.6 to classify an
  :class:`~void_furnace.judges.context.EscalationContext` into a
  :class:`TriageVerdict` (Phase J Step 2).
- :class:`JudgeModelClient` -- DI-seam protocol for the model client.
"""

from __future__ import annotations

from void_furnace.judges.needs_human_triage import (
    VALID_BUCKETS,
    JudgeModelClient,
    TriageBucket,
    TriageVerdict,
    classify,
    parse_triage_verdict,
)

__all__ = [
    "VALID_BUCKETS",
    "JudgeModelClient",
    "TriageBucket",
    "TriageVerdict",
    "classify",
    "parse_triage_verdict",
]
