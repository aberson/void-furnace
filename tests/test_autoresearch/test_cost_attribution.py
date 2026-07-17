"""Tests for void_furnace.autoresearch.cost_attribution (Phase N Step N3)."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from void_furnace.autoresearch import cost_attribution as ca
from void_furnace.state import State


def test_start_returns_positive_int_and_persists_row(tmp_path: Path) -> None:
    """First start() returns a positive int and inserts an 'active' row."""
    with State(tmp_path / "state.db") as state:
        ar_id = ca.start(state)
        assert isinstance(ar_id, int)
        assert ar_id > 0
        row = state.conn.execute(
            "SELECT id, started_at, ended_at, status, total_usd "
            "FROM autoresearch_iteration WHERE id = ?",
            (ar_id,),
        ).fetchone()
        assert row is not None
        assert row["id"] == ar_id
        assert row["ended_at"] is None
        assert row["status"] == "active"
        assert row["total_usd"] == 0
        # started_at parses as an ISO 8601 timestamp.
        datetime.fromisoformat(row["started_at"])


def test_start_returns_monotonically_increasing_ids(tmp_path: Path) -> None:
    """Multiple start() calls yield strictly-increasing ids."""
    with State(tmp_path / "state.db") as state:
        a = ca.start(state)
        b = ca.start(state)
        c = ca.start(state)
        assert a < b < c


def test_end_finalizes_row(tmp_path: Path) -> None:
    """end() sets ended_at, status, and total_usd on the matching row."""
    with State(tmp_path / "state.db") as state:
        ar_id = ca.start(state)
        ca.end(state, ar_id, status="completed", total_usd=1.23)
        row = state.conn.execute(
            "SELECT ended_at, status, total_usd FROM autoresearch_iteration WHERE id = ?",
            (ar_id,),
        ).fetchone()
        assert row["ended_at"] is not None
        datetime.fromisoformat(row["ended_at"])
        assert row["status"] == "completed"
        assert row["total_usd"] == 1.23


def test_end_is_idempotent_overwrites_cleanly(tmp_path: Path) -> None:
    """Calling end() twice updates the row in place; no row duplication."""
    with State(tmp_path / "state.db") as state:
        ar_id = ca.start(state)
        ca.end(state, ar_id, status="completed", total_usd=1.0)
        # Second end() with different status / total_usd: overwrite wins.
        ca.end(state, ar_id, status="rejected", total_usd=2.5)
        row = state.conn.execute(
            "SELECT status, total_usd FROM autoresearch_iteration WHERE id = ?",
            (ar_id,),
        ).fetchone()
        assert row["status"] == "rejected"
        assert row["total_usd"] == 2.5
        # Still exactly one row for this id.
        count_row = state.conn.execute(
            "SELECT COUNT(*) AS c FROM autoresearch_iteration WHERE id = ?",
            (ar_id,),
        ).fetchone()
        assert count_row["c"] == 1


def test_end_unknown_id_raises_value_error(tmp_path: Path) -> None:
    """end() on an id that doesn't exist raises ValueError."""
    with State(tmp_path / "state.db") as state:
        with pytest.raises(ValueError, match="no such autoresearch_iteration"):
            ca.end(state, 99999, status="completed", total_usd=0.0)


def test_daily_spent_returns_zero_when_ledger_missing(tmp_path: Path) -> None:
    """Missing ledger file => 0.0, no exception."""
    with State(tmp_path / "state.db") as state:
        ledger = tmp_path / "does-not-exist.jsonl"
        assert ca.daily_spent(state, ledger) == 0.0


def test_daily_spent_returns_zero_when_no_autoresearch_rows(tmp_path: Path) -> None:
    """Ledger with only factory rows (no autoresearch_iteration_id) => 0.0."""
    ledger = tmp_path / "cost_ledger.jsonl"
    now = datetime.now(UTC).isoformat()
    rows = [
        {"ts": now, "role": "triage", "usd_signal": 0.5, "iteration_id": 1},
        {"ts": now, "role": "coder", "usd_signal": 1.0, "iteration_id": 1},
    ]
    ledger.write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n",
        encoding="utf-8",
    )
    with State(tmp_path / "state.db") as state:
        assert ca.daily_spent(state, ledger) == 0.0


def test_daily_spent_sums_autoresearch_rows(tmp_path: Path) -> None:
    """Sum is over autoresearch rows within the 24h window."""
    ledger = tmp_path / "cost_ledger.jsonl"
    now = datetime.now(UTC).isoformat()
    rows = [
        {"ts": now, "role": "proposer", "usd_signal": 0.25, "autoresearch_iteration_id": 1},
        {"ts": now, "role": "proposer", "usd_signal": 0.75, "autoresearch_iteration_id": 1},
        {"ts": now, "role": "proposer", "usd_signal": 1.5, "autoresearch_iteration_id": 2},
    ]
    ledger.write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n",
        encoding="utf-8",
    )
    with State(tmp_path / "state.db") as state:
        assert ca.daily_spent(state, ledger) == pytest.approx(2.5)


def test_daily_spent_ignores_rows_older_than_24h(tmp_path: Path) -> None:
    """Rows with ts older than (now - 24h) are excluded from the sum."""
    ledger = tmp_path / "cost_ledger.jsonl"
    now = datetime.now(UTC)
    fresh = now.isoformat()
    stale = (now - timedelta(hours=25)).isoformat()
    rows = [
        {"ts": fresh, "role": "proposer", "usd_signal": 0.3, "autoresearch_iteration_id": 1},
        {"ts": stale, "role": "proposer", "usd_signal": 99.0, "autoresearch_iteration_id": 1},
    ]
    ledger.write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n",
        encoding="utf-8",
    )
    with State(tmp_path / "state.db") as state:
        # Only the fresh row counts.
        assert ca.daily_spent(state, ledger) == pytest.approx(0.3)


def test_daily_spent_ignores_factory_rows_without_autoresearch_id(tmp_path: Path) -> None:
    """Rows missing autoresearch_iteration_id (factory rows) are absent, not zero."""
    ledger = tmp_path / "cost_ledger.jsonl"
    now = datetime.now(UTC).isoformat()
    rows = [
        {"ts": now, "role": "triage", "usd_signal": 5.0, "iteration_id": 1},
        {"ts": now, "role": "proposer", "usd_signal": 0.5, "autoresearch_iteration_id": 1},
    ]
    ledger.write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n",
        encoding="utf-8",
    )
    with State(tmp_path / "state.db") as state:
        # Only the autoresearch row contributes.
        assert ca.daily_spent(state, ledger) == pytest.approx(0.5)


def test_daily_spent_tolerates_malformed_jsonl_lines(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Malformed JSON lines are skipped (and logged), good rows still sum."""
    caplog.set_level(logging.WARNING, logger="void_furnace.autoresearch.cost_attribution")
    ledger = tmp_path / "cost_ledger.jsonl"
    now = datetime.now(UTC).isoformat()
    good = json.dumps(
        {"ts": now, "role": "proposer", "usd_signal": 0.1, "autoresearch_iteration_id": 1}
    )
    ledger.write_text(
        good + "\n" + "{not-json,broken\n" + good + "\n",
        encoding="utf-8",
    )
    with State(tmp_path / "state.db") as state:
        assert ca.daily_spent(state, ledger) == pytest.approx(0.2)
    assert any(
        "malformed_line" in rec.getMessage() or rec.name.endswith("cost_attribution")
        for rec in caplog.records
    )


def test_daily_spent_mixed_presence_absence(tmp_path: Path) -> None:
    """3 autoresearch rows + 5 factory rows: sum only the 3 autoresearch usd_signals."""
    ledger = tmp_path / "cost_ledger.jsonl"
    now = datetime.now(UTC).isoformat()
    rows: list[dict[str, object]] = [
        # 3 autoresearch rows.
        {"ts": now, "role": "proposer", "usd_signal": 0.10, "autoresearch_iteration_id": 1},
        {"ts": now, "role": "proposer", "usd_signal": 0.20, "autoresearch_iteration_id": 1},
        {"ts": now, "role": "proposer", "usd_signal": 0.30, "autoresearch_iteration_id": 2},
        # 5 factory rows -- no autoresearch_iteration_id.
        {"ts": now, "role": "triage", "usd_signal": 10.0, "iteration_id": 1},
        {"ts": now, "role": "coder", "usd_signal": 20.0, "iteration_id": 1},
        {"ts": now, "role": "validator", "usd_signal": 30.0, "iteration_id": 1},
        {"ts": now, "role": "triage", "usd_signal": 40.0, "iteration_id": 2},
        {"ts": now, "role": "coder", "usd_signal": 50.0, "iteration_id": 2},
    ]
    ledger.write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n",
        encoding="utf-8",
    )
    with State(tmp_path / "state.db") as state:
        assert ca.daily_spent(state, ledger) == pytest.approx(0.60)
