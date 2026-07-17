"""Readiness-gate judge-bench harness (Phase RG Step 1-prep).

**Research tooling, NOT shipped factory code.** This package benches candidate
feasibility judges for the readiness gate
(``documentation/readiness-gate-plan.md``) against the v5/coder-30b
ground-truth key from the readiness-gate investigation. It imports from
``void_furnace`` read-only (the llama-server + anthropic adapters, the
RoleAssignment / RoleResult types) and modifies nothing under
``src/void_furnace/``.

Four components:

- :mod:`~scripts.readiness_bench.labeled_set` -- the labeled-set builder
  (4 canonical archetypes + authored specs + state-DB escalation history).
- :mod:`~scripts.readiness_bench.verdict` -- the 4-bucket ``ReadinessVerdict``
  schema + lenient, fail-toward-safe parser.
- :mod:`~scripts.readiness_bench.judges` -- the three judge runners
  (deterministic / local-LLM / Claude), sharing one prompt.
- :mod:`~scripts.readiness_bench.scorer` -- accuracy + confusion scoring.

Run the offline deterministic bench:

    uv run python -m scripts.readiness_bench --judge deterministic

Importable as ``scripts.readiness_bench.<module>`` from tests (pytest adds the
repo root to ``sys.path`` via ``tests/conftest.py``).
"""

from __future__ import annotations

from scripts.readiness_bench.judges import (
    claude_judge,
    deterministic_judge,
    local_llm_judge,
)
from scripts.readiness_bench.labeled_set import (
    ReadinessCase,
    build_labeled_set,
    read_history_cases,
)
from scripts.readiness_bench.scorer import CaseScore, ScoreReport, format_report, score
from scripts.readiness_bench.verdict import (
    SAFE_DEFAULT_BUCKET,
    VALID_BUCKETS,
    ReadinessBucket,
    ReadinessVerdict,
    parse_readiness_verdict,
)

__all__ = [
    "SAFE_DEFAULT_BUCKET",
    "VALID_BUCKETS",
    "CaseScore",
    "ReadinessBucket",
    "ReadinessCase",
    "ReadinessVerdict",
    "ScoreReport",
    "build_labeled_set",
    "claude_judge",
    "deterministic_judge",
    "format_report",
    "local_llm_judge",
    "parse_readiness_verdict",
    "read_history_cases",
    "score",
]
