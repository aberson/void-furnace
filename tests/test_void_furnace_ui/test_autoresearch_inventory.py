"""Unit tests for ``services.autoresearch_inventory`` (Phase N Step N6).

Coverage:

* Empty ``harness/improvements/`` -> empty tuple.
* Missing ``improvements/`` entirely -> empty tuple.
* One valid record -> one :class:`AutoresearchProposal` with
  ``outcome=None`` (no lineage edge yet).
* Three records sorted newest-first by ``ts``.
* Malformed record (bad frontmatter / missing section) -> skipped +
  logged, healthy records still returned.
* Record + matching lineage edge -> proposal.outcome = edge outcome,
  parent_version / candidate_version populated.
* Multiple edges for same record -> LAST edge wins.
* Future-proof: lineage edge with benchmark_deltas / compare_results /
  total_cycle_cost -> coerced onto the proposal.
* ``count_deferred`` only counts explicit ``"deferred"`` outcomes.
* ``limit`` argument caps results.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from void_furnace.autoresearch.improvement import Improvement
from void_furnace_ui.services.autoresearch_inventory import (
    AutoresearchProposal,
    collect_proposals,
    count_deferred,
)


def _make_improvement(
    *,
    id_: str,
    ts: str,
    title: str = "Test proposal",
    files_touched: list[str] | None = None,
) -> Improvement:
    """Synthesize a valid Improvement record with the given id + ts."""
    return Improvement(
        id=id_,
        rank=1,
        title=title,
        type="prompt_edit",
        description="Test rationale body.",
        principle_ids=["P1"],
        expected_impact="A measurable improvement.",
        concrete_change="Edit the prompt as described.",
        files_touched=files_touched or ["harness/v1/prompts/coder.md"],
        proposer_model_id="anthropic_cli/claude-sonnet-4-6",
        autoresearch_iteration_id=1,
        ts=ts,
    )


def _seed_improvement(harness_root: Path, improvement: Improvement) -> Path:
    """Write the improvement markdown under ``harness_root/improvements/``."""
    return improvement.write_to(harness_root)


def _seed_lineage(
    harness_root: Path,
    edges: list[dict[str, object]],
    *,
    nodes: list[dict[str, object]] | None = None,
) -> Path:
    """Write a ``harness_root/lineage.json`` with the given edges."""
    lineage_path = harness_root / "lineage.json"
    payload = {
        "nodes": nodes if nodes is not None else [],
        "edges": edges,
    }
    lineage_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return lineage_path


def test_missing_improvements_dir_returns_empty(tmp_path: Path) -> None:
    """``harness/`` without an ``improvements/`` subdir -> empty tuple."""
    harness = tmp_path / "harness"
    harness.mkdir()
    assert collect_proposals(harness) == ()


def test_empty_improvements_dir_returns_empty(tmp_path: Path) -> None:
    """``harness/improvements/`` exists but is empty -> empty tuple."""
    harness = tmp_path / "harness"
    (harness / "improvements").mkdir(parents=True)
    assert collect_proposals(harness) == ()


def test_one_record_returns_one_proposal_with_no_outcome(tmp_path: Path) -> None:
    """A valid record with no matching lineage edge -> outcome=None."""
    harness = tmp_path / "harness"
    improvement = _make_improvement(id_="01ABC", ts="2026-05-30T10:00:00+00:00")
    _seed_improvement(harness, improvement)

    proposals = collect_proposals(harness)

    assert len(proposals) == 1
    proposal = proposals[0]
    assert isinstance(proposal, AutoresearchProposal)
    assert proposal.improvement.id == "01ABC"
    assert proposal.outcome is None
    assert proposal.benchmark_deltas is None
    assert proposal.compare_results is None
    assert proposal.total_cycle_cost is None
    assert proposal.parent_version is None
    assert proposal.candidate_version is None


def test_three_records_sorted_newest_first(tmp_path: Path) -> None:
    """Records returned sorted by Improvement.ts descending."""
    harness = tmp_path / "harness"
    _seed_improvement(
        harness, _make_improvement(id_="01A", ts="2026-05-28T10:00:00+00:00", title="Oldest")
    )
    _seed_improvement(
        harness, _make_improvement(id_="01B", ts="2026-05-30T10:00:00+00:00", title="Newest")
    )
    _seed_improvement(
        harness, _make_improvement(id_="01C", ts="2026-05-29T10:00:00+00:00", title="Middle")
    )

    proposals = collect_proposals(harness)
    assert len(proposals) == 3
    assert proposals[0].improvement.title == "Newest"
    assert proposals[1].improvement.title == "Middle"
    assert proposals[2].improvement.title == "Oldest"


def test_malformed_record_skipped_and_logged(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A truncated / unparseable .md is skipped; valid records still return."""
    harness = tmp_path / "harness"
    improvements_dir = harness / "improvements"
    improvements_dir.mkdir(parents=True)
    # Healthy record.
    _seed_improvement(
        harness, _make_improvement(id_="01A", ts="2026-05-30T10:00:00+00:00", title="OK")
    )
    # Malformed: missing closing frontmatter delimiter + missing H1.
    (improvements_dir / "01BAD.md").write_text(
        "---\nid: 01BAD\ntype: prompt_edit\n", encoding="utf-8"
    )

    with caplog.at_level(logging.WARNING):
        proposals = collect_proposals(harness)

    assert len(proposals) == 1
    assert proposals[0].improvement.id == "01A"
    # Verify the skip got logged.
    assert any("autoresearch_inventory.read_failed" in r.message for r in caplog.records)


def test_record_with_matching_edge_carries_outcome(tmp_path: Path) -> None:
    """A lineage edge referencing the record path stamps proposal.outcome."""
    harness = tmp_path / "harness"
    improvement = _make_improvement(id_="01EDGE", ts="2026-05-30T10:00:00+00:00")
    _seed_improvement(harness, improvement)
    _seed_lineage(
        harness,
        edges=[
            {
                "from": "v1",
                "to": "v2",
                "harness_origin": "autoresearch",
                "improvement_title": improvement.title,
                "outcome": "promoted",
                "ts": "2026-05-30T11:00:00+00:00",
                "improvement_record_path": "harness/improvements/01EDGE.md",
            }
        ],
    )

    proposals = collect_proposals(harness)
    assert len(proposals) == 1
    proposal = proposals[0]
    assert proposal.outcome == "promoted"
    assert proposal.parent_version == "v1"
    assert proposal.candidate_version == "v2"


def test_record_without_edge_has_outcome_none(tmp_path: Path) -> None:
    """Lineage.json exists with edges but none reference this record."""
    harness = tmp_path / "harness"
    improvement = _make_improvement(id_="01NOEDGE", ts="2026-05-30T10:00:00+00:00")
    _seed_improvement(harness, improvement)
    _seed_lineage(
        harness,
        edges=[
            {
                "from": "v0",
                "to": "v1",
                "harness_origin": "manual",
                "improvement_title": "unrelated",
                "outcome": "promoted",
                "ts": "2026-05-29T10:00:00+00:00",
            }
        ],
    )

    proposals = collect_proposals(harness)
    assert len(proposals) == 1
    assert proposals[0].outcome is None
    assert proposals[0].parent_version is None
    assert proposals[0].candidate_version is None


def test_multiple_edges_for_record_last_wins(tmp_path: Path) -> None:
    """When two edges share a record path, the LAST wins (chronological)."""
    harness = tmp_path / "harness"
    improvement = _make_improvement(id_="01MULTI", ts="2026-05-30T10:00:00+00:00")
    _seed_improvement(harness, improvement)
    _seed_lineage(
        harness,
        edges=[
            {
                "from": "v1",
                "to": "v2",
                "harness_origin": "autoresearch",
                "improvement_title": improvement.title,
                "outcome": "deferred",
                "ts": "2026-05-30T11:00:00+00:00",
                "improvement_record_path": "harness/improvements/01MULTI.md",
            },
            {
                "from": "v1",
                "to": "v3",
                "harness_origin": "autoresearch",
                "improvement_title": improvement.title,
                "outcome": "promoted",
                "ts": "2026-05-30T12:00:00+00:00",
                "improvement_record_path": "harness/improvements/01MULTI.md",
            },
        ],
    )

    proposals = collect_proposals(harness)
    assert len(proposals) == 1
    assert proposals[0].outcome == "promoted"
    assert proposals[0].candidate_version == "v3"


def test_future_metrics_on_edge_surface_on_proposal(tmp_path: Path) -> None:
    """Future lineage-edge schema with metrics -> coerced onto AutoresearchProposal."""
    harness = tmp_path / "harness"
    improvement = _make_improvement(id_="01FUTURE", ts="2026-05-30T10:00:00+00:00")
    _seed_improvement(harness, improvement)
    _seed_lineage(
        harness,
        edges=[
            {
                "from": "v1",
                "to": "v2",
                "harness_origin": "autoresearch",
                "improvement_title": improvement.title,
                "outcome": "promoted",
                "ts": "2026-05-30T11:00:00+00:00",
                "improvement_record_path": "harness/improvements/01FUTURE.md",
                "benchmark_deltas": {"coder": 0.5, "critic": -0.1},
                "compare_results": {"seed-1": "v2", "seed-2": "v1"},
                "total_cycle_cost": 0.42,
            }
        ],
    )

    proposals = collect_proposals(harness)
    assert len(proposals) == 1
    proposal = proposals[0]
    assert proposal.benchmark_deltas == {"coder": 0.5, "critic": -0.1}
    assert proposal.compare_results == {"seed-1": "v2", "seed-2": "v1"}
    assert proposal.total_cycle_cost == pytest.approx(0.42)


def test_count_deferred_only_counts_deferred(tmp_path: Path) -> None:
    """``count_deferred`` counts proposals whose outcome is exactly 'deferred'."""
    harness = tmp_path / "harness"
    # Three records: deferred, promoted, no-edge (pending).
    a = _make_improvement(id_="01DEF", ts="2026-05-30T10:00:00+00:00")
    b = _make_improvement(id_="01PROM", ts="2026-05-30T10:00:00+00:00")
    c = _make_improvement(id_="01PEND", ts="2026-05-30T10:00:00+00:00")
    _seed_improvement(harness, a)
    _seed_improvement(harness, b)
    _seed_improvement(harness, c)
    _seed_lineage(
        harness,
        edges=[
            {
                "from": "v1",
                "to": "v2",
                "harness_origin": "autoresearch",
                "improvement_title": a.title,
                "outcome": "deferred",
                "ts": "2026-05-30T11:00:00+00:00",
                "improvement_record_path": "harness/improvements/01DEF.md",
            },
            {
                "from": "v1",
                "to": "v3",
                "harness_origin": "autoresearch",
                "improvement_title": b.title,
                "outcome": "promoted",
                "ts": "2026-05-30T11:30:00+00:00",
                "improvement_record_path": "harness/improvements/01PROM.md",
            },
        ],
    )

    proposals = collect_proposals(harness)
    assert len(proposals) == 3
    assert count_deferred(proposals) == 1


def test_limit_caps_results(tmp_path: Path) -> None:
    """``limit`` caps the result tuple; newest survives."""
    harness = tmp_path / "harness"
    for i in range(5):
        _seed_improvement(
            harness,
            _make_improvement(
                id_=f"01ID{i}",
                ts=f"2026-05-{20 + i:02d}T00:00:00+00:00",
            ),
        )

    capped = collect_proposals(harness, limit=2)
    assert len(capped) == 2
    # Newest first means i=4 (2026-05-24) first, then i=3.
    assert capped[0].improvement.id == "01ID4"
    assert capped[1].improvement.id == "01ID3"


def test_malformed_lineage_json_degrades_to_empty_outcomes(tmp_path: Path) -> None:
    """A garbage lineage.json doesn't crash; records render with outcome=None."""
    harness = tmp_path / "harness"
    _seed_improvement(
        harness,
        _make_improvement(id_="01GLB", ts="2026-05-30T10:00:00+00:00"),
    )
    (harness / "lineage.json").write_text("{not valid json", encoding="utf-8")

    proposals = collect_proposals(harness)
    assert len(proposals) == 1
    assert proposals[0].outcome is None


def test_non_markdown_files_ignored(tmp_path: Path) -> None:
    """A stray ``.txt`` under improvements/ is not parsed as a record."""
    harness = tmp_path / "harness"
    improvements_dir = harness / "improvements"
    improvements_dir.mkdir(parents=True)
    (improvements_dir / "notes.txt").write_text("hi", encoding="utf-8")

    proposals = collect_proposals(harness)
    assert proposals == ()
