"""Inventory autoresearch proposals under ``harness/improvements/`` (Phase N Step N6).

The ``pages/4_Autoresearch.py`` page renders the output of this module.
The N0 :class:`~void_furnace.autoresearch.Improvement` proposer writes
``harness/improvements/<id>.md`` per candidate; the N5 Promotion Gate
appends a lineage edge that carries the disposition ``outcome``
(``promoted`` / ``rejected`` / ``deferred`` etc.) and the markdown
record path. Operators want an in-product view of "what's the queue of
proposals + what did the gate decide on each" without shelling onto
the substrate.

Pure-read: globs the improvements directory, parses each markdown
record via :meth:`Improvement.read_from`, and joins against
``harness/lineage.json`` edges (where ``improvement_record_path``
matches) to expose the disposition outcome. Null-tolerant: a malformed
record is skipped + logged, never propagated; a record without a
corresponding lineage edge yields ``outcome=None`` (still in proposal
queue / not yet run through the gate).

At v1 the lineage edge only carries ``outcome`` from the gate; per-run
metrics like benchmark_deltas / compare_results / total_cycle_cost are
NOT persisted on the edge today (see
:func:`void_furnace.autoresearch.promotion_gate._append_disposition_edge`).
The dataclass fields are reserved for them so a future gate that does
stamp those values on the edge can light up the UI without a schema
change here.

NOTE: this module MUST NOT import streamlit -- enforced by
``tests/test_void_furnace_ui/test_no_streamlit_in_services.py``.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path

from void_furnace.autoresearch.improvement import Improvement

logger = logging.getLogger(__name__)


# Default cap on rendered rows. The page passes the module default.
_DEFAULT_LIMIT = 50


@dataclass(frozen=True)
class AutoresearchProposal:
    """One autoresearch proposal discovered under ``harness/improvements/``.

    ``improvement`` is the full N0 :class:`Improvement` record (already
    deserialized from its markdown file). ``outcome`` is the gate
    disposition pulled from the matching lineage edge; ``None`` when no
    edge references this record's path (i.e. the gate hasn't seen it
    yet).

    ``benchmark_deltas`` / ``compare_results`` / ``total_cycle_cost``
    are reserved for a future lineage-edge schema that stamps them at
    promotion time. At v1 the gate does not write these fields onto the
    edge, so the inventory exposes them as ``None`` -- the page renders
    them as ``"—"``. Future-proofed so the page never needs a parser
    change to light them up.

    ``parent_version`` / ``candidate_version`` are pulled from the
    lineage edge's ``from`` / ``to`` fields when present; the page uses
    them to drive the ``git diff harness/<parent> harness/<candidate>``
    expander. Both ``None`` when no edge exists yet.
    """

    improvement: Improvement
    outcome: str | None
    benchmark_deltas: dict[str, float] | None
    compare_results: dict[str, str] | None
    total_cycle_cost: float | None
    parent_version: str | None
    candidate_version: str | None


def _read_lineage_edges(lineage_path: Path) -> list[dict[str, object]]:
    """Return the edges array from ``lineage.json``; ``[]`` on absence/error.

    Null-tolerant: missing file, malformed JSON, or unexpected top-level
    shape all degrade to ``[]`` (logged at WARNING) so the page never
    crashes on a corrupt lineage.
    """
    if not lineage_path.is_file():
        return []
    try:
        raw = lineage_path.read_text(encoding="utf-8")
    except OSError as exc:
        logger.warning(
            "autoresearch_inventory.lineage_read_failed",
            extra={"path": str(lineage_path), "error": str(exc)},
        )
        return []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        logger.warning(
            "autoresearch_inventory.lineage_json_invalid",
            extra={"path": str(lineage_path), "error": str(exc)},
        )
        return []
    if not isinstance(data, dict):
        return []
    edges = data.get("edges", [])
    if not isinstance(edges, list):
        return []
    out: list[dict[str, object]] = []
    for edge in edges:
        if isinstance(edge, dict):
            out.append(edge)
    return out


def _edge_for_record(
    edges: list[dict[str, object]], record_rel_path: str
) -> dict[str, object] | None:
    """Find the most-recent lineage edge whose ``improvement_record_path`` matches.

    Returns ``None`` when no edge references this record. When multiple
    edges share the path (the gate can append a deferred edge then a
    promoted one for the same improvement on a later cycle), the LAST
    edge wins -- lineage.json appends in chronological order so the
    tail is the most-recent disposition.
    """
    match: dict[str, object] | None = None
    for edge in edges:
        edge_path = edge.get("improvement_record_path")
        if isinstance(edge_path, str) and edge_path == record_rel_path:
            match = edge
    return match


def _build_proposal(
    improvement: Improvement,
    edge: dict[str, object] | None,
) -> AutoresearchProposal:
    """Assemble an :class:`AutoresearchProposal` from an Improvement + optional edge.

    Future-proofs the per-run-metrics fields: if a future lineage edge
    schema adds ``benchmark_deltas`` / ``compare_results`` /
    ``total_cycle_cost``, this picks them up automatically when they
    arrive as dicts/floats; today's edges have no such keys so all three
    fields stay ``None``.
    """
    if edge is None:
        return AutoresearchProposal(
            improvement=improvement,
            outcome=None,
            benchmark_deltas=None,
            compare_results=None,
            total_cycle_cost=None,
            parent_version=None,
            candidate_version=None,
        )

    raw_outcome = edge.get("outcome")
    outcome = raw_outcome if isinstance(raw_outcome, str) else None
    raw_from = edge.get("from")
    parent_version = raw_from if isinstance(raw_from, str) else None
    raw_to = edge.get("to")
    candidate_version = raw_to if isinstance(raw_to, str) else None

    raw_deltas = edge.get("benchmark_deltas")
    benchmark_deltas: dict[str, float] | None = None
    if isinstance(raw_deltas, dict):
        coerced: dict[str, float] = {}
        for k, v in raw_deltas.items():
            if isinstance(k, str) and isinstance(v, int | float) and not isinstance(v, bool):
                coerced[k] = float(v)
        if coerced:
            benchmark_deltas = coerced

    raw_compare = edge.get("compare_results")
    compare_results: dict[str, str] | None = None
    if isinstance(raw_compare, dict):
        coerced_str: dict[str, str] = {}
        for k, v in raw_compare.items():
            if isinstance(k, str) and isinstance(v, str):
                coerced_str[k] = v
        if coerced_str:
            compare_results = coerced_str

    raw_cost = edge.get("total_cycle_cost")
    total_cycle_cost: float | None = None
    if isinstance(raw_cost, int | float) and not isinstance(raw_cost, bool):
        total_cycle_cost = float(raw_cost)

    return AutoresearchProposal(
        improvement=improvement,
        outcome=outcome,
        benchmark_deltas=benchmark_deltas,
        compare_results=compare_results,
        total_cycle_cost=total_cycle_cost,
        parent_version=parent_version,
        candidate_version=candidate_version,
    )


def collect_proposals(
    harness_root: Path, limit: int = _DEFAULT_LIMIT
) -> tuple[AutoresearchProposal, ...]:
    """Return up to ``limit`` autoresearch proposals, newest-first.

    Args:
        harness_root: Absolute path to the ``harness/`` directory.
            ``improvements/`` and ``lineage.json`` live directly under
            it.
        limit: Max records to return. Defaults to ``50``.

    Returns:
        Tuple of :class:`AutoresearchProposal` sorted by the
        ``Improvement.ts`` field descending (newest first). Empty when
        ``harness_root/improvements/`` doesn't exist or holds no valid
        records.

    Malformed records (bad frontmatter, missing sections, IO error) are
    skipped + logged at WARNING. The page renders the surviving records;
    a single bad file never blocks the queue.
    """
    improvements_dir = harness_root / "improvements"
    if not improvements_dir.exists() or not improvements_dir.is_dir():
        return ()

    edges = _read_lineage_edges(harness_root / "lineage.json")

    proposals: list[AutoresearchProposal] = []
    for entry in sorted(improvements_dir.glob("*.md")):
        if not entry.is_file():
            continue
        try:
            improvement = Improvement.read_from(entry)
        except (ValueError, OSError) as exc:
            logger.warning(
                "autoresearch_inventory.read_failed",
                extra={"path": str(entry), "error": str(exc)},
            )
            continue
        # The lineage edge stores the record path as a repo-relative
        # POSIX string (``harness/improvements/<id>.md``) per
        # ``promotion_gate._append_disposition_edge``. Match on that
        # exact shape so a substrate with a different absolute root
        # still joins correctly.
        record_rel = f"harness/improvements/{improvement.id}.md"
        edge = _edge_for_record(edges, record_rel)
        proposals.append(_build_proposal(improvement, edge))

    # Sort newest-first by the Improvement.ts field. Empty / unparseable
    # ts sorts to the tail of the desc list (same convention as
    # benchmark_inventory.py for stat-failure rows).
    proposals.sort(key=lambda p: p.improvement.ts, reverse=True)
    return tuple(proposals[:limit])


def count_deferred(proposals: tuple[AutoresearchProposal, ...]) -> int:
    """Count proposals whose latest disposition is ``"deferred"``.

    Health page banner row consumes this. A proposal with no lineage
    edge yet is NOT deferred (it's awaiting gate review); only an
    explicit ``outcome == "deferred"`` edge counts.
    """
    return sum(1 for p in proposals if p.outcome == "deferred")
