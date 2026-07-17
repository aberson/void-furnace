"""Tests for void_furnace.autoresearch.feedback (Phase N Step N7).

Covers the reseed-from-rejected-mutations feedback module:

  1. Empty lineage -> [].
  2. Lineage with only PROMOTE / DEFER edges -> [].
  3. Single rejected edge + matching improvement record -> 1 dict.
  4. Multiple rejected edges -> sorted newest-first by ts.
  5. ``k`` cap honored: 12 rejected edges with k=10 -> 10.
  6. Rejected edge with missing improvement record -> skipped, logged.
  7. Rejected edge with malformed improvement record -> skipped, logged.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from void_furnace.autoresearch.feedback import recent_rejections
from void_furnace.autoresearch.improvement import Improvement


def _make_improvement(id_: str, *, title: str = "test improvement") -> Improvement:
    """Build a minimal Improvement instance for write-then-read fixtures."""
    return Improvement(
        id=id_,
        rank=1,
        title=title,
        type="prompt_edit",
        description="testing description",
        principle_ids=["KDD-2"],
        expected_impact="testing impact",
        concrete_change="testing change",
        files_touched=["harness/v2/prompts/critic.md"],
        proposer_model_id="anthropic_cli/claude-sonnet-4-6",
        autoresearch_iteration_id=1,
        ts="2026-05-30T00:00:00+00:00",
    )


def _seed_lineage(harness_root: Path, edges: list[dict[str, object]]) -> None:
    """Write a lineage.json containing the given edges, plus inferred nodes."""
    harness_root.mkdir(parents=True, exist_ok=True)
    # Build the node list from the edges' from/to fields.
    versions: set[str] = set()
    for edge in edges:
        frm = edge.get("from")
        to = edge.get("to")
        if isinstance(frm, str):
            versions.add(frm)
        if isinstance(to, str):
            versions.add(to)
    nodes = [{"version": v, "origin": "autoresearch"} for v in sorted(versions)]
    payload = {"nodes": nodes, "edges": edges}
    (harness_root / "lineage.json").write_text(
        json.dumps(payload, indent=2),
        encoding="utf-8",
    )


def _write_improvement(harness_root: Path, improvement: Improvement) -> str:
    """Write the improvement record to disk; return its project-root-relative path."""
    improvement.write_to(harness_root)
    return f"harness/improvements/{improvement.id}.md"


# --------------------------------------------------------------------- #
# 1. Empty lineage -> []
# --------------------------------------------------------------------- #


def test_returns_empty_when_lineage_missing(tmp_path: Path) -> None:
    """No lineage.json -> empty list (no error)."""
    harness_root = tmp_path / "harness"
    harness_root.mkdir()
    assert recent_rejections(harness_root=harness_root) == []


def test_returns_empty_when_lineage_has_no_edges(tmp_path: Path) -> None:
    """lineage.json with empty edges array -> empty list."""
    harness_root = tmp_path / "harness"
    _seed_lineage(harness_root, edges=[])
    assert recent_rejections(harness_root=harness_root) == []


# --------------------------------------------------------------------- #
# 2. Only PROMOTE / DEFER edges -> []
# --------------------------------------------------------------------- #


def test_skips_non_rejected_edges(tmp_path: Path) -> None:
    """Edges with outcome != rejected are ignored."""
    harness_root = tmp_path / "harness"
    edges = [
        {
            "from": "v1",
            "to": "v2",
            "harness_origin": "autoresearch",
            "improvement_title": "promoted candidate",
            "outcome": "promoted",
            "ts": "2026-05-30T10:00:00+00:00",
            "improvement_record_path": "harness/improvements/01HZTESTPROMOTE1.md",
        },
        {
            "from": "v2",
            "to": "v3",
            "harness_origin": "autoresearch",
            "improvement_title": "deferred candidate",
            "outcome": "deferred",
            "ts": "2026-05-30T11:00:00+00:00",
            "improvement_record_path": "harness/improvements/01HZTESTDEFER1.md",
        },
    ]
    _seed_lineage(harness_root, edges=edges)
    assert recent_rejections(harness_root=harness_root) == []


# --------------------------------------------------------------------- #
# 3. Single rejected edge with matching record
# --------------------------------------------------------------------- #


def test_returns_single_rejection(tmp_path: Path) -> None:
    """Edge rejected + improvement record on disk -> 1 dict with all fields."""
    harness_root = tmp_path / "harness"
    improvement = _make_improvement("01HZTESTREJECT1", title="rejected proposal A")
    record_path = _write_improvement(harness_root, improvement)
    edges = [
        {
            "from": "v1",
            "to": "v2",
            "harness_origin": "autoresearch",
            "improvement_title": improvement.title,
            "outcome": "rejected",
            "ts": "2026-05-30T12:00:00+00:00",
            "improvement_record_path": record_path,
            "rationale": "validation rejected: banlist hit on phrase 'coder transcript'",
        },
    ]
    _seed_lineage(harness_root, edges=edges)

    result = recent_rejections(harness_root=harness_root)
    assert len(result) == 1
    entry = result[0]
    assert entry["id"] == "01HZTESTREJECT1"
    assert entry["title"] == "rejected proposal A"
    assert entry["type"] == "prompt_edit"
    assert entry["outcome"] == "rejected"
    assert entry["ts"] == "2026-05-30T12:00:00+00:00"
    assert entry["rationale"].startswith("validation rejected")


def test_rationale_defaults_to_empty_when_edge_field_missing(tmp_path: Path) -> None:
    """Rejected edge with no rationale field -> dict has rationale=''."""
    harness_root = tmp_path / "harness"
    improvement = _make_improvement("01HZTESTNORATIONALE")
    record_path = _write_improvement(harness_root, improvement)
    edges = [
        {
            "from": "v1",
            "to": "v2",
            "harness_origin": "autoresearch",
            "improvement_title": improvement.title,
            "outcome": "rejected",
            "ts": "2026-05-30T13:00:00+00:00",
            "improvement_record_path": record_path,
        },
    ]
    _seed_lineage(harness_root, edges=edges)
    result = recent_rejections(harness_root=harness_root)
    assert len(result) == 1
    assert result[0]["rationale"] == ""


# --------------------------------------------------------------------- #
# 4. Multiple rejected edges -> newest-first
# --------------------------------------------------------------------- #


def test_returns_newest_first(tmp_path: Path) -> None:
    """Five rejected edges with different ts -> ordered newest -> oldest."""
    harness_root = tmp_path / "harness"
    # Write five improvement records.
    ids = [f"01HZTESTREJECT{i}" for i in range(1, 6)]
    timestamps = [
        "2026-05-30T10:00:00+00:00",
        "2026-05-30T11:00:00+00:00",
        "2026-05-30T09:00:00+00:00",
        "2026-05-30T13:00:00+00:00",
        "2026-05-30T12:00:00+00:00",
    ]
    edges: list[dict[str, object]] = []
    parent = "v1"
    for idx, (id_, ts) in enumerate(zip(ids, timestamps, strict=True)):
        improvement = _make_improvement(id_, title=f"proposal {idx}")
        record_path = _write_improvement(harness_root, improvement)
        child = f"v{2 + idx}"
        edges.append(
            {
                "from": parent,
                "to": child,
                "harness_origin": "autoresearch",
                "improvement_title": improvement.title,
                "outcome": "rejected",
                "ts": ts,
                "improvement_record_path": record_path,
                "rationale": f"reason for {id_}",
            }
        )
    _seed_lineage(harness_root, edges=edges)

    result = recent_rejections(harness_root=harness_root)
    assert len(result) == 5
    returned_ts = [e["ts"] for e in result]
    assert returned_ts == sorted(timestamps, reverse=True)


# --------------------------------------------------------------------- #
# 5. k cap
# --------------------------------------------------------------------- #


def test_k_cap_honored(tmp_path: Path) -> None:
    """Twelve rejected edges with k=10 -> only the 10 newest returned."""
    harness_root = tmp_path / "harness"
    edges: list[dict[str, object]] = []
    for i in range(12):
        improvement = _make_improvement(f"01HZTESTREJ{i:02d}", title=f"p{i}")
        record_path = _write_improvement(harness_root, improvement)
        edges.append(
            {
                "from": "v1",
                "to": f"v{2 + i}",
                "harness_origin": "autoresearch",
                "improvement_title": improvement.title,
                "outcome": "rejected",
                # Use the index as the hour so ts ordering is deterministic.
                "ts": f"2026-05-30T{i:02d}:00:00+00:00",
                "improvement_record_path": record_path,
                "rationale": f"reason {i}",
            }
        )
    _seed_lineage(harness_root, edges=edges)

    result = recent_rejections(harness_root=harness_root, k=10)
    assert len(result) == 10
    # Newest 10 ts values are hours 2..11; the cut-off drops hours 0 + 1.
    returned_ts = [e["ts"] for e in result]
    expected_ts = [f"2026-05-30T{h:02d}:00:00+00:00" for h in range(11, 1, -1)]
    assert returned_ts == expected_ts


def test_default_k_is_10(tmp_path: Path) -> None:
    """Default k value is 10 per plan §5.1."""
    harness_root = tmp_path / "harness"
    edges: list[dict[str, object]] = []
    for i in range(11):
        improvement = _make_improvement(f"01HZDEFAULTK{i:02d}", title=f"p{i}")
        record_path = _write_improvement(harness_root, improvement)
        edges.append(
            {
                "from": "v1",
                "to": f"v{2 + i}",
                "harness_origin": "autoresearch",
                "improvement_title": improvement.title,
                "outcome": "rejected",
                "ts": f"2026-05-30T{i:02d}:00:00+00:00",
                "improvement_record_path": record_path,
                "rationale": f"reason {i}",
            }
        )
    _seed_lineage(harness_root, edges=edges)
    # No k=... passed; default should cap at 10.
    result = recent_rejections(harness_root=harness_root)
    assert len(result) == 10


# --------------------------------------------------------------------- #
# 6. Missing improvement record -> skipped
# --------------------------------------------------------------------- #


def test_skips_rejected_edge_with_missing_record(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Rejected edge pointing at a missing record file is skipped + logged."""
    harness_root = tmp_path / "harness"
    # Edge 1 with a record on disk.
    good_improvement = _make_improvement("01HZTESTGOOD1", title="good record")
    good_path = _write_improvement(harness_root, good_improvement)
    edges = [
        {
            "from": "v1",
            "to": "v2",
            "harness_origin": "autoresearch",
            "improvement_title": good_improvement.title,
            "outcome": "rejected",
            "ts": "2026-05-30T13:00:00+00:00",
            "improvement_record_path": good_path,
            "rationale": "good reason",
        },
        # Edge 2 references a record that doesn't exist on disk.
        {
            "from": "v2",
            "to": "v3",
            "harness_origin": "autoresearch",
            "improvement_title": "ghost",
            "outcome": "rejected",
            "ts": "2026-05-30T12:00:00+00:00",
            "improvement_record_path": "harness/improvements/01HZTESTGHOST1.md",
            "rationale": "ghost reason",
        },
    ]
    _seed_lineage(harness_root, edges=edges)

    with caplog.at_level(logging.WARNING, logger="void_furnace.autoresearch.feedback"):
        result = recent_rejections(harness_root=harness_root)

    assert len(result) == 1
    assert result[0]["id"] == "01HZTESTGOOD1"
    # A WARNING was emitted naming the missing path.
    assert any("skip_malformed_record" in rec.message for rec in caplog.records)


def test_skips_rejected_edge_with_no_record_path(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Rejected edge missing the improvement_record_path field is skipped."""
    harness_root = tmp_path / "harness"
    edges = [
        {
            "from": "v1",
            "to": "v2",
            "harness_origin": "autoresearch",
            "improvement_title": "no path",
            "outcome": "rejected",
            "ts": "2026-05-30T12:00:00+00:00",
            # No improvement_record_path field at all.
            "rationale": "no path reason",
        },
    ]
    _seed_lineage(harness_root, edges=edges)
    with caplog.at_level(logging.WARNING, logger="void_furnace.autoresearch.feedback"):
        result = recent_rejections(harness_root=harness_root)
    assert result == []
    assert any("skip_no_record_path" in rec.message for rec in caplog.records)


# --------------------------------------------------------------------- #
# 7. Malformed record -> skipped
# --------------------------------------------------------------------- #


def test_skips_malformed_improvement_record(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Rejected edge referencing a corrupt record file is skipped + logged."""
    harness_root = tmp_path / "harness"
    # Write a corrupt record file at the referenced path.
    improvements_dir = harness_root / "improvements"
    improvements_dir.mkdir(parents=True, exist_ok=True)
    corrupt_path = improvements_dir / "01HZTESTCORRUPT1.md"
    corrupt_path.write_text("this file has no frontmatter delimiter\n", encoding="utf-8")

    edges = [
        {
            "from": "v1",
            "to": "v2",
            "harness_origin": "autoresearch",
            "improvement_title": "corrupt",
            "outcome": "rejected",
            "ts": "2026-05-30T12:00:00+00:00",
            "improvement_record_path": "harness/improvements/01HZTESTCORRUPT1.md",
            "rationale": "corrupt reason",
        },
    ]
    _seed_lineage(harness_root, edges=edges)

    with caplog.at_level(logging.WARNING, logger="void_furnace.autoresearch.feedback"):
        result = recent_rejections(harness_root=harness_root)
    assert result == []
    assert any("skip_malformed_record" in rec.message for rec in caplog.records)


# --------------------------------------------------------------------- #
# Default harness_root resolution honors VF_HARNESS_DIR
# --------------------------------------------------------------------- #


def test_default_harness_root_honors_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When harness_root is None, uses harness_loader.harness_root()."""
    harness_root = tmp_path / "harness"
    improvement = _make_improvement("01HZENVTEST1")
    record_path = _write_improvement(harness_root, improvement)
    edges = [
        {
            "from": "v1",
            "to": "v2",
            "harness_origin": "autoresearch",
            "improvement_title": improvement.title,
            "outcome": "rejected",
            "ts": "2026-05-30T12:00:00+00:00",
            "improvement_record_path": record_path,
            "rationale": "env test",
        },
    ]
    _seed_lineage(harness_root, edges=edges)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_root))
    result = recent_rejections()  # no harness_root kwarg
    assert len(result) == 1
    assert result[0]["id"] == "01HZENVTEST1"


# ===================================================================== #
# Phase J Step 5: false-reject backlog reader + trigger-reason formatter
# ===================================================================== #

import shutil  # noqa: E402

from void_furnace.autoresearch.feedback import (  # noqa: E402
    false_reject_trigger_reason,
    recent_false_rejects,
)
from void_furnace.judges import false_reject_backlog  # noqa: E402

_REPO_ROOT = Path(__file__).resolve().parents[2]
_HARNESS_V1 = _REPO_ROOT / "harness" / "v1"


def _write_false_reject(
    harness_root: Path,
    *,
    issue_number: int,
    reasoning: str,
    ts: str,
    proposed_action: str = "loosen the offending gate",
    head_sha: str = "abc123",
    confidence: float = 0.9,
) -> Path:
    """Write one finding to harness_root/false_rejects via the J5 writer."""
    return false_reject_backlog.write_finding(
        harness_root / "false_rejects",
        issue_number=issue_number,
        head_sha=head_sha,
        confidence=confidence,
        reasoning=reasoning,
        proposed_action=proposed_action,
        ts=ts,
    )


# --------------------------------------------------------------------- #
# recent_false_rejects
# --------------------------------------------------------------------- #


def test_recent_false_rejects_returns_written_findings(tmp_path: Path) -> None:
    harness_root = tmp_path / "harness"
    _write_false_reject(
        harness_root,
        issue_number=82,
        reasoning="validator demanded a cross-seed artifact this seed does not own",
        ts="2026-06-01T00:00:00+00:00",
    )
    result = recent_false_rejects(harness_root=harness_root)
    assert len(result) == 1
    entry = result[0]
    assert entry["issue_number"] == 82
    assert entry["confidence"] == 0.9
    assert "cross-seed artifact" in entry["reasoning"]
    assert entry["proposed_action"] == "loosen the offending gate"
    assert entry["head_sha"] == "abc123"
    assert entry["recorded_at"] == "2026-06-01T00:00:00+00:00"
    assert "id" in entry


def test_recent_false_rejects_newest_first_and_k(tmp_path: Path) -> None:
    harness_root = tmp_path / "harness"
    for i in range(3):
        _write_false_reject(
            harness_root,
            issue_number=100 + i,
            reasoning=f"reason {i}",
            ts=f"2026-06-0{i + 1}T00:00:00+00:00",
        )
    result = recent_false_rejects(harness_root=harness_root)
    # ULID DESC == newest-first == reverse write order; last written = issue 102.
    assert [e["issue_number"] for e in result] == [102, 101, 100]

    top1 = recent_false_rejects(harness_root=harness_root, k=1)
    assert len(top1) == 1
    assert top1[0]["issue_number"] == 102


def test_recent_false_rejects_missing_dir_returns_empty(tmp_path: Path) -> None:
    harness_root = tmp_path / "harness"
    harness_root.mkdir()
    assert recent_false_rejects(harness_root=harness_root) == []


def test_recent_false_rejects_honors_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness_root = tmp_path / "harness"
    _write_false_reject(
        harness_root,
        issue_number=42,
        reasoning="env-resolved finding",
        ts="2026-06-01T00:00:00+00:00",
    )
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_root))
    result = recent_false_rejects()  # no harness_root kwarg
    assert len(result) == 1
    assert result[0]["issue_number"] == 42


# --------------------------------------------------------------------- #
# false_reject_trigger_reason
# --------------------------------------------------------------------- #


def test_trigger_reason_empty_when_no_findings(tmp_path: Path) -> None:
    harness_root = tmp_path / "harness"
    harness_root.mkdir()
    assert false_reject_trigger_reason(harness_root=harness_root) == ""


def test_trigger_reason_non_empty_with_findings(tmp_path: Path) -> None:
    harness_root = tmp_path / "harness"
    _write_false_reject(
        harness_root,
        issue_number=82,
        reasoning="validator false-rejected a compliant 188-line PR",
        ts="2026-06-01T00:00:00+00:00",
    )
    reason = false_reject_trigger_reason(harness_root=harness_root)
    assert reason != ""
    # Names the issue + carries the reasoning snippet.
    assert "#82" in reason
    assert "validator false-rejected a compliant 188-line PR" in reason


def test_trigger_reason_holdout_only_validator_text(tmp_path: Path) -> None:
    """The trigger-reason string carries only validator-/spec-derived text --
    no coder internals -- since it is built from the finding's reasoning +
    issue number only.
    """
    harness_root = tmp_path / "harness"
    _write_false_reject(
        harness_root,
        issue_number=9,
        reasoning="the spec-required test passed but the critic still rejected",
        proposed_action="rebalance the critic verdict default",
        ts="2026-06-01T00:00:00+00:00",
    )
    reason = false_reject_trigger_reason(harness_root=harness_root).lower()
    for banned in ("transcript", "run_dir", "run-dir", "coder_stdout", "role_stdout"):
        assert banned not in reason


# --------------------------------------------------------------------- #
# PROPOSER-FEED (the Done-when): trigger reason is a consumable
# operator_trigger_reason for proposer.propose
# --------------------------------------------------------------------- #


def _seed_proposer_harness(tmp_path: Path) -> Path:
    """Clone harness/v1 + CURRENT + a minimal lineage so propose() runs.

    Mirrors tests/test_autoresearch/test_proposer.py::_seed_harness.
    """
    harness_root = tmp_path / "harness"
    harness_root.mkdir(parents=True, exist_ok=True)
    shutil.copytree(_HARNESS_V1, harness_root / "v1")
    (harness_root / "CURRENT").write_text("v1\n", encoding="utf-8")
    (harness_root / "lineage.json").write_text(
        json.dumps(
            {"nodes": [{"version": "v1", "origin": "manual"}], "edges": []},
            indent=2,
        ),
        encoding="utf-8",
    )
    return harness_root


def _valid_critic_content() -> str:
    """Minimal critic prompt that passes validation.py's slot + banlist gates."""
    return (
        "# Critic\n\n"
        "You are evaluating a proposed PR. You will be given:\n\n"
        "Issue body:\n\n{issue_body}\n\n"
        "Diff:\n\n{diff}\n\n"
        "Reply with VERDICT: ACCEPT or REJECT and a one-line reason.\n"
    )


def _fixture_llm_response() -> str:
    """A proposer-parseable LLM response (mirrors test_proposer.py fixture)."""
    patch = {"harness/vM/prompts/critic.md": _valid_critic_content()}
    return json.dumps(
        {
            "improvement": {
                "title": "Tighten critic prompt with explicit verdict line",
                "target": "harness",
                "type": "prompt_edit",
                "description": "Reduce ambiguous critic verdicts on close calls.",
                "principle_ids": ["KDD-2"],
                "expected_impact": "Critic returns parseable verdicts more often.",
                "concrete_change": "Rewrite critic.md with an explicit VERDICT line.",
                "files_touched": list(patch.keys()),
                "rank": 1,
            },
            "patch": patch,
        }
    )


def test_trigger_reason_is_consumable_by_proposer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DONE-WHEN: false_reject_trigger_reason(...) is a valid
    operator_trigger_reason input to proposer.propose -- the feed is
    consumable by the proposer's EXISTING input (no proposer.py change).

    Stubs the model client (no real Sonnet call), mirroring
    test_proposer.py's _StubClient.
    """
    from void_furnace.autoresearch.proposer import propose
    from void_furnace.state import State

    harness_root = _seed_proposer_harness(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_root))

    # Write a false-reject finding so the trigger reason is non-empty.
    _write_false_reject(
        harness_root,
        issue_number=82,
        reasoning="validator false-rejected a compliant PR on a spurious missing-artifact check",
        ts="2026-06-01T00:00:00+00:00",
    )
    trigger_reason = false_reject_trigger_reason(harness_root=harness_root)
    assert trigger_reason != ""

    class _StubClient:
        def __init__(self) -> None:
            self.last_prompt: str | None = None

        def call(self, prompt: str) -> str:
            self.last_prompt = prompt
            return _fixture_llm_response()

    stub = _StubClient()

    with State(tmp_path / "state.db") as state:
        improvement = propose(
            state,
            operator_trigger_reason=trigger_reason,
            autoresearch_iteration_id=1,
            harness_root=harness_root,
            model_client_factory=lambda: stub,
            recent_rejections=[],
        )

    # The propose call ran end-to-end consuming the trigger reason.
    assert improvement.title == "Tighten critic prompt with explicit verdict line"
    # The trigger reason was surfaced verbatim into the prompt.
    assert stub.last_prompt is not None
    assert "#82" in stub.last_prompt
