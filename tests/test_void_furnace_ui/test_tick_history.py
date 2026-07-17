"""Tests for ``void_furnace_ui.services.tick_history`` (Phase F F4).

``recent_decisions(ticks_path, k)`` returns the last K rows of
``ticks.jsonl`` newest-first, null-tolerant. The load-bearing concern
for F5 is that the record exposes ``action`` (the transition EDGE TAG)
in addition to ``decision`` -- the F0 schema correction carried forward.

The fixture rows are shaped from the verified producer
``orchestrator._emit_tick_row`` + the existing tick-row fixtures in
``tests/test_void_furnace_ui/test_state_graph.py`` /
``tests/test_void_furnace_ui/test_flow_state.py``, since the live
substrate ``ticks.jsonl`` (``/var/lib/void_furnace/telemetry/``) is not
reachable from this Windows build host.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from void_furnace_ui.services.tick_history import (
    TickDecision,
    format_tick_line,
    recent_decisions,
)

# ---------------------------------------------------------------------------
# Tick fixtures (shaped from orchestrator._emit_tick_row).
#
# Transition rows: action in {triage, implement, validate, fix-pr,
# auto-merge}, decision == "dispatched". Idle rows: action in
# {noop, paused}, decision in the recognized idle set.
# ---------------------------------------------------------------------------


def _transition_row(action: str, issue_number: int, ts: str) -> dict[str, Any]:
    """A dispatched-transition tick row (decision == 'dispatched')."""
    return {
        "ts": ts,
        "action": action,
        "decision": "dispatched",
        "duration_ms": 1234,
        "issue_number": issue_number,
        "run_id": "01KSXE88B085AY8MY70SM85KF5",
        "iteration_id": 5,
        "harness_version_id": "v1",
    }


def _idle_row(action: str, decision: str, ts: str) -> dict[str, Any]:
    """An idle/global tick row (no issue dispatched, no edge)."""
    return {
        "ts": ts,
        "action": action,
        "decision": decision,
        "duration_ms": 7,
        "harness_version_id": "v1",
    }


def _ordered_rows() -> list[dict[str, Any]]:
    """A chronological run of rows -- ts strictly increases with index.

    Mixes transitions and idle ticks the way a real factory tick stream
    does; ``ts`` ascends so "last line written" == "newest tick".
    """
    return [
        _transition_row("triage", 101, "2026-05-30T12:00:00+00:00"),
        _idle_row("noop", "no-eligible-issues", "2026-05-30T12:01:00+00:00"),
        _transition_row("implement", 102, "2026-05-30T12:02:00+00:00"),
        _idle_row("paused", "factory-paused-label", "2026-05-30T12:03:00+00:00"),
        _transition_row("validate", 103, "2026-05-30T12:04:00+00:00"),
        _transition_row("fix-pr", 104, "2026-05-30T12:05:00+00:00"),
        _transition_row("auto-merge", 105, "2026-05-30T12:06:00+00:00"),
    ]


def _write_ticks(tmp_path: Path, rows: list[dict[str, Any]]) -> Path:
    """Write ``rows`` as a JSONL file matching the append-only producer."""
    path = tmp_path / "ticks.jsonl"
    path.write_text(
        "".join(json.dumps(row) + "\n" for row in rows),
        encoding="utf-8",
    )
    return path


# ---------------------------------------------------------------------------
# Ordering.
# ---------------------------------------------------------------------------


def test_returns_rows_newest_first(tmp_path: Path) -> None:
    """Index 0 is the LAST line written; order is reverse-file (newest-first)."""
    rows = _ordered_rows()
    path = _write_ticks(tmp_path, rows)

    out = recent_decisions(path, k=len(rows))

    assert len(out) == len(rows)
    # The first returned record is the last row written (auto-merge @ 12:06).
    assert out[0].ts == rows[-1]["ts"]
    assert out[0].action == "auto-merge"
    # The last returned record is the first row written (triage @ 12:00).
    assert out[-1].ts == rows[0]["ts"]
    assert out[-1].action == "triage"
    # Strictly descending timestamps -> proves the reverse, not file order.
    timestamps = [d.ts for d in out]
    assert timestamps == sorted(timestamps, reverse=True)


# ---------------------------------------------------------------------------
# K cap.
# ---------------------------------------------------------------------------


def test_k_smaller_than_rows_returns_most_recent_k(tmp_path: Path) -> None:
    """k < N returns exactly the most recent k rows, newest-first."""
    rows = _ordered_rows()  # 7 rows
    path = _write_ticks(tmp_path, rows)

    out = recent_decisions(path, k=3)

    assert len(out) == 3
    # The 3 most-recent ticks were auto-merge (105), fix-pr (104), validate (103).
    assert [d.action for d in out] == ["auto-merge", "fix-pr", "validate"]
    assert [d.issue_number for d in out] == [105, 104, 103]


def test_k_larger_than_rows_returns_all(tmp_path: Path) -> None:
    """k > N returns all N rows (no padding, no error)."""
    rows = _ordered_rows()  # 7 rows
    path = _write_ticks(tmp_path, rows)

    out = recent_decisions(path, k=100)

    assert len(out) == len(rows)


def test_k_zero_returns_empty(tmp_path: Path) -> None:
    """k == 0 returns ()."""
    path = _write_ticks(tmp_path, _ordered_rows())
    assert recent_decisions(path, k=0) == ()


def test_k_negative_returns_empty(tmp_path: Path) -> None:
    """A negative k returns () (no slice surprises)."""
    path = _write_ticks(tmp_path, _ordered_rows())
    assert recent_decisions(path, k=-5) == ()


# ---------------------------------------------------------------------------
# action exposed (the load-bearing F5 assertion).
# ---------------------------------------------------------------------------


def test_transition_row_exposes_action_as_edge_tag(tmp_path: Path) -> None:
    """A transition's ``.action`` is the edge tag; ``.decision`` is 'dispatched'.

    This is the F0-correction regression: the EDGE-relevant field is
    ``action`` (e.g. ``"validate"``), NOT ``decision`` (always
    ``"dispatched"`` for a transition). F5 keys edges off ``action``, so
    losing it would silently break edge highlighting.
    """
    rows = [_transition_row("validate", 103, "2026-05-30T12:00:00+00:00")]
    path = _write_ticks(tmp_path, rows)

    (rec,) = recent_decisions(path, k=1)

    assert rec.action == "validate"
    assert rec.decision == "dispatched"
    # The edge tag lives on action, never on decision.
    assert rec.decision != rec.action
    assert rec.issue_number == 103
    assert rec.iteration_id == 5


def test_idle_row_action_and_decision(tmp_path: Path) -> None:
    """An idle tick keeps its ``action`` (noop/paused) and idle ``decision``."""
    rows = [_idle_row("noop", "no-eligible-issues", "2026-05-30T12:00:00+00:00")]
    path = _write_ticks(tmp_path, rows)

    (rec,) = recent_decisions(path, k=1)

    assert rec.action == "noop"
    assert rec.decision == "no-eligible-issues"
    # Idle ticks carry no issue / iteration.
    assert rec.issue_number is None
    assert rec.iteration_id is None


# ---------------------------------------------------------------------------
# Malformed-line / non-dict skip.
# ---------------------------------------------------------------------------


def test_malformed_and_non_dict_lines_are_skipped(tmp_path: Path) -> None:
    """Garbage and non-dict JSON lines are skipped; surrounding rows parse."""
    path = tmp_path / "ticks.jsonl"
    good_a = _transition_row("triage", 201, "2026-05-30T12:00:00+00:00")
    good_b = _transition_row("validate", 202, "2026-05-30T12:09:00+00:00")
    path.write_text(
        json.dumps(good_a)
        + "\n"
        + "this is not json at all\n"
        + "[1, 2, 3]\n"  # valid JSON, but a list (non-dict) -> skipped
        + "  \n"  # blank line -> skipped
        + json.dumps(good_b)
        + "\n",
        encoding="utf-8",
    )

    out = recent_decisions(path, k=10)

    # Only the two good rows survive; newest-first.
    assert [d.issue_number for d in out] == [202, 201]
    assert [d.action for d in out] == ["validate", "triage"]


def test_row_missing_mandatory_fields_coerces_to_empty(tmp_path: Path) -> None:
    """A dict row missing ts/action/decision is kept with those coerced to ''.

    Mirrors ``flow_state._read_last_ticks``: a present-but-malformed row is
    coerced rather than dropped, so a partial producer write still shows up
    (with empty strings) instead of vanishing.
    """
    path = tmp_path / "ticks.jsonl"
    # Row with NON-string action and missing ts/decision; issue_number a string.
    bad_shape = {"action": 123, "issue_number": "nope"}
    path.write_text(json.dumps(bad_shape) + "\n", encoding="utf-8")

    (rec,) = recent_decisions(path, k=1)

    assert rec.ts == ""
    assert rec.action == ""
    assert rec.decision == ""
    assert rec.issue_number is None  # "nope" is not an int
    assert rec.iteration_id is None


# ---------------------------------------------------------------------------
# Missing / empty file.
# ---------------------------------------------------------------------------


def test_missing_file_returns_empty(tmp_path: Path) -> None:
    """A path that does not exist returns ()."""
    missing = tmp_path / "does-not-exist.jsonl"
    assert not missing.exists()
    assert recent_decisions(missing, k=5) == ()


# ---------------------------------------------------------------------------
# format_tick_line -- Flow journal-watcher line formatting.
# ---------------------------------------------------------------------------


def _tick(action: str, decision: str, issue: int | None = None, ts: str = "") -> TickDecision:
    return TickDecision(
        ts=ts, action=action, decision=decision, issue_number=issue, iteration_id=None
    )


def test_format_tick_line_transition() -> None:
    """A dispatched tick renders as a wall-clock time + 'dispatch <action> #issue'."""
    line = format_tick_line(_tick("implement", "dispatched", 61, "2026-06-01T18:34:27+00:00"))
    assert line == "18:34:27  dispatch implement #61"


def test_format_tick_line_idle_uses_decision_reason() -> None:
    """An idle tick renders the decision reason, not the noop action."""
    line = format_tick_line(_tick("noop", "no-eligible-issues", None, "2026-06-01T18:35:00+00:00"))
    assert line == "18:35:00  idle: no-eligible-issues"


def test_format_tick_line_non_iso_ts_passthrough() -> None:
    """A non-ISO / empty ts is passed through (no slice) without crashing."""
    assert format_tick_line(_tick("triage", "dispatched", 7, "")).startswith("  dispatch triage #7")
    assert "dispatch triage #5" in format_tick_line(_tick("triage", "dispatched", 5, "weird-ts"))


def test_empty_file_returns_empty(tmp_path: Path) -> None:
    """An existing but empty file returns ()."""
    path = tmp_path / "ticks.jsonl"
    path.write_text("", encoding="utf-8")
    assert recent_decisions(path, k=5) == ()


def test_whitespace_only_file_returns_empty(tmp_path: Path) -> None:
    """A file of only blank lines returns ()."""
    path = tmp_path / "ticks.jsonl"
    path.write_text("\n  \n\n", encoding="utf-8")
    assert recent_decisions(path, k=5) == ()


# ---------------------------------------------------------------------------
# is_transition property.
# ---------------------------------------------------------------------------


def test_is_transition_true_for_dispatched() -> None:
    """``is_transition`` is True iff ``decision == 'dispatched'``."""
    rec = TickDecision(
        ts="2026-05-30T12:00:00+00:00",
        action="validate",
        decision="dispatched",
        issue_number=103,
        iteration_id=5,
    )
    assert rec.is_transition is True


def test_is_transition_false_for_idle_decision() -> None:
    """An idle decision is not a transition."""
    rec = TickDecision(
        ts="2026-05-30T12:00:00+00:00",
        action="noop",
        decision="no-eligible-issues",
        issue_number=None,
        iteration_id=None,
    )
    assert rec.is_transition is False
