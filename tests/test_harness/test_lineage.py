"""Tests for void_furnace.harness.lineage (Phase M Step M5).

Lineage is the DAG of harness versions and edges. Phase N's
autoresearch will append edges with ``harness_origin="autoresearch"``;
Phase M ships ``manual`` + ``backfill``. The DAG must stay acyclic and
every edge must reference a known node -- this module enforces both.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from void_furnace.harness import lineage

_REPO_ROOT = Path(__file__).resolve().parents[2]

# Synthetic minimal lineage: the canonical v0 -> v1 starting DAG these
# mechanic tests assume (2 nodes, 1 edge). Deliberately NOT the shipped
# harness/lineage.json -- that file now carries a v2 node/edge (Phase OSS
# Step 7), and several tests below add their OWN v2 node + assert exactly
# one edge. Seeding from a synthetic DAG decouples the lineage-mechanic
# tests from shipped-lineage content drift.
_SYNTHETIC_LINEAGE_V0_V1 = {
    "nodes": [
        {"version": "v0", "origin": "backfill"},
        {"version": "v1", "origin": "manual"},
    ],
    "edges": [
        {
            "from": "v0",
            "to": "v1",
            "harness_origin": "manual",
            "improvement_title": "phase-m-multi-model-bootstrap",
            "outcome": "promoted",
            "ts": "2026-05-28T20:14:47+00:00",
        }
    ],
}


def _seed_lineage(tmp_path: Path) -> Path:
    """Write a synthetic v0 -> v1 lineage.json to ``tmp_path/harness/`` and
    return ``tmp_path/harness``.
    """
    harness_dir = tmp_path / "harness"
    harness_dir.mkdir()
    (harness_dir / "lineage.json").write_text(
        json.dumps(_SYNTHETIC_LINEAGE_V0_V1, indent=2), encoding="utf-8"
    )
    return harness_dir


# ---------------------------------------------------------------------
# read()
# ---------------------------------------------------------------------


def test_read_returns_v0_v1_nodes_and_initial_edge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness_dir = _seed_lineage(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    data = lineage.read()
    versions = {n["version"] for n in data["nodes"]}
    assert versions == {"v0", "v1"}
    assert len(data["edges"]) == 1
    edge = data["edges"][0]
    assert edge["from"] == "v0"
    assert edge["to"] == "v1"
    assert edge["harness_origin"] == "manual"
    assert edge["improvement_title"] == "phase-m-multi-model-bootstrap"
    assert edge["outcome"] == "promoted"


def test_shipped_lineage_is_valid() -> None:
    """The REAL shipped harness/lineage.json must be a valid DAG.

    The mechanic tests in this module seed a SYNTHETIC v0->v1 base (decoupled
    from shipped content), so nothing else validates the actual shipped file.
    This guards it directly: every edge references a known node, the DAG is
    acyclic (``_validate_dag`` raises otherwise), and the expected version
    nodes are present (incl. v2 added in Phase OSS Step 7).
    """
    shipped = _REPO_ROOT / "harness" / "lineage.json"
    data = lineage.read(shipped)
    nodes = data["nodes"]
    edges = data["edges"]
    versions = {n["version"] for n in nodes}
    assert {"v0", "v1", "v2"} <= versions
    for edge in edges:
        assert edge["from"] in versions, f"edge from-node not in nodes: {edge}"
        assert edge["to"] in versions, f"edge to-node not in nodes: {edge}"
    # Canonical integrity check (known-node + acyclic); raises on violation.
    lineage._validate_dag(nodes, edges)


def test_read_returns_empty_when_file_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness_dir = tmp_path / "harness"
    harness_dir.mkdir()
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    data = lineage.read()
    assert data == {"nodes": [], "edges": []}


def test_read_rejects_malformed_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness_dir = tmp_path / "harness"
    harness_dir.mkdir()
    (harness_dir / "lineage.json").write_text("{not-json", encoding="utf-8")
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    with pytest.raises(ValueError, match="malformed JSON"):
        lineage.read()


# ---------------------------------------------------------------------
# append_edge() -- atomic write, validation
# ---------------------------------------------------------------------


def test_append_edge_writes_to_disk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness_dir = _seed_lineage(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    # Add a v2 node first (atomically writing the node list back).
    data = lineage.read()
    data["nodes"].append({"version": "v2", "origin": "manual"})
    (harness_dir / "lineage.json").write_text(json.dumps(data, indent=2), encoding="utf-8")

    lineage.append_edge(
        from_v="v1",
        to_v="v2",
        harness_origin="manual",
        improvement_title="test-edge",
        outcome="promoted",
        ts="2026-05-28T20:00:00+00:00",
    )

    data = lineage.read()
    assert len(data["edges"]) == 2
    new_edge = data["edges"][-1]
    assert new_edge["from"] == "v1"
    assert new_edge["to"] == "v2"
    assert new_edge["ts"] == "2026-05-28T20:00:00+00:00"


def test_append_edge_rejects_cycle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """v0 -> v1 already exists; v1 -> v0 would close a cycle."""
    harness_dir = _seed_lineage(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    with pytest.raises(ValueError, match="cycle"):
        lineage.append_edge(
            from_v="v1",
            to_v="v0",
            harness_origin="manual",
            improvement_title="would-cycle",
            outcome="promoted",
        )
    # Disk unchanged: still one edge.
    data = lineage.read()
    assert len(data["edges"]) == 1


def test_append_edge_rejects_unknown_from_node(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness_dir = _seed_lineage(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    with pytest.raises(ValueError, match="unknown node"):
        lineage.append_edge(
            from_v="vGHOST",
            to_v="v1",
            harness_origin="manual",
            improvement_title="bad-from",
            outcome="promoted",
        )


def test_append_edge_rejects_unknown_to_node(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness_dir = _seed_lineage(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    with pytest.raises(ValueError, match="unknown node"):
        lineage.append_edge(
            from_v="v1",
            to_v="vGHOST",
            harness_origin="manual",
            improvement_title="bad-to",
            outcome="promoted",
        )


# ---------------------------------------------------------------------
# append_edge() -- Phase N N0 improvement_record_path kwarg
# ---------------------------------------------------------------------


def _seed_v2_node(harness_dir: Path) -> None:
    """Append a v2 node so the new-edge tests have a valid 'to'."""
    data = lineage.read()
    data["nodes"].append({"version": "v2", "origin": "manual"})
    (harness_dir / "lineage.json").write_text(json.dumps(data, indent=2), encoding="utf-8")


def test_append_edge_without_improvement_record_path_omits_field(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Default omits the field; pre-Phase-N edges stay shape-compatible."""
    harness_dir = _seed_lineage(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))
    _seed_v2_node(harness_dir)

    lineage.append_edge(
        from_v="v1",
        to_v="v2",
        harness_origin="manual",
        improvement_title="no-record",
        outcome="promoted",
        ts="2026-05-30T20:00:00+00:00",
    )

    data = lineage.read()
    new_edge = data["edges"][-1]
    # Field absent entirely (not stored as null).
    assert "improvement_record_path" not in new_edge
    # Tolerant read: callers using .get() see None.
    assert new_edge.get("improvement_record_path") is None


def test_append_edge_with_improvement_record_path_persists_field(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Phase N autoresearch path: a promoted Improvement's edge carries
    the markdown path so the lineage edge can resolve back to the
    rationale record.
    """
    harness_dir = _seed_lineage(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))
    _seed_v2_node(harness_dir)

    record_path = "harness/improvements/abc.md"
    lineage.append_edge(
        from_v="v1",
        to_v="v2",
        harness_origin="autoresearch",
        improvement_title="autoresearch-promoted",
        outcome="promoted",
        ts="2026-05-30T20:00:00+00:00",
        improvement_record_path=record_path,
    )

    data = lineage.read()
    new_edge = data["edges"][-1]
    assert new_edge["improvement_record_path"] == record_path
