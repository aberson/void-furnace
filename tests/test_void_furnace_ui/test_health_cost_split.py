"""Tests for the Health cost source-split helper (Phase M-late ML2 #121).

Targets :func:`void_furnace_ui.services.cost_split.cost_split_by_source`
-- the pure helper backing the Health page's production-vs-benchmark
split widget (plan §6 D5). Discriminator is ``cost_ledger.jsonl``'s
``iteration_id`` field.

These are unit tests against the service, NOT the rendered Streamlit
widget. The page-level integration test for the rendered metrics
lives in the Health AppTest harness (and is covered indirectly by
``test_health_pause_resume.py`` exercising the same ``main()`` path).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from void_furnace_ui.services.cost_split import cost_split_by_source


def _write_ledger(path: Path, rows: list[dict[str, Any]]) -> None:
    """Write ``rows`` as one JSON object per line."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(r) for r in rows) + ("\n" if rows else ""),
        encoding="utf-8",
    )


# ----------------------------------------------------------------------
# Tests
# ----------------------------------------------------------------------


def test_returns_zeros_when_ledger_absent(tmp_path: Path) -> None:
    """No ledger file -> ``(0.0, 0.0)`` (graceful degrade on fresh deploy)."""
    ledger_path = tmp_path / "cost_ledger.jsonl"  # not written
    production, benchmark = cost_split_by_source(ledger_path)
    assert production == 0.0
    assert benchmark == 0.0


def test_returns_zeros_for_empty_ledger(tmp_path: Path) -> None:
    """Empty ledger -> ``(0.0, 0.0)``."""
    ledger_path = tmp_path / "cost_ledger.jsonl"
    ledger_path.write_text("", encoding="utf-8")
    production, benchmark = cost_split_by_source(ledger_path)
    assert production == 0.0
    assert benchmark == 0.0


def test_sums_production_rows_with_iteration_id(tmp_path: Path) -> None:
    """Rows with non-null int ``iteration_id`` sum to production."""
    ledger_path = tmp_path / "cost_ledger.jsonl"
    _write_ledger(
        ledger_path,
        [
            {"usd_signal": 0.10, "iteration_id": 4},
            {"usd_signal": 0.25, "iteration_id": 4},
            {"usd_signal": 0.05, "iteration_id": 5},
        ],
    )
    production, benchmark = cost_split_by_source(ledger_path)
    assert production == pytest.approx(0.40)
    assert benchmark == 0.0


def test_sums_benchmark_rows_without_iteration_id(tmp_path: Path) -> None:
    """Rows without ``iteration_id`` (None / missing) sum to benchmark."""
    ledger_path = tmp_path / "cost_ledger.jsonl"
    _write_ledger(
        ledger_path,
        [
            {"usd_signal": 0.20, "iteration_id": None},
            {"usd_signal": 0.30},  # field missing entirely
        ],
    )
    production, benchmark = cost_split_by_source(ledger_path)
    assert production == 0.0
    assert benchmark == pytest.approx(0.50)


def test_splits_mixed_rows(tmp_path: Path) -> None:
    """Mixed production + benchmark rows split into the two buckets."""
    ledger_path = tmp_path / "cost_ledger.jsonl"
    _write_ledger(
        ledger_path,
        [
            {"usd_signal": 0.10, "iteration_id": 4},
            {"usd_signal": 0.20, "iteration_id": None},
            {"usd_signal": 0.30, "iteration_id": 5},
            {"usd_signal": 0.05},  # benchmark
        ],
    )
    production, benchmark = cost_split_by_source(ledger_path)
    assert production == pytest.approx(0.40)
    assert benchmark == pytest.approx(0.25)


def test_skips_malformed_rows(tmp_path: Path) -> None:
    """Non-JSON lines, non-dict rows, non-numeric usd_signal -> skipped."""
    ledger_path = tmp_path / "cost_ledger.jsonl"
    ledger_path.write_text(
        "\n".join(
            [
                "not json at all",
                json.dumps([1, 2, 3]),  # list, not dict
                json.dumps({"usd_signal": "ten dollars", "iteration_id": 4}),  # str signal
                json.dumps({"usd_signal": 0.10, "iteration_id": 4}),  # valid prod
                json.dumps({"usd_signal": 0.20}),  # valid bench
                "",  # blank
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    production, benchmark = cost_split_by_source(ledger_path)
    assert production == pytest.approx(0.10)
    assert benchmark == pytest.approx(0.20)


def test_rejects_boolean_iteration_id(tmp_path: Path) -> None:
    """``iteration_id=True`` is a JSON bool, NOT an int -- treat as benchmark.

    Mirrors the defensive check in ``_live_usd_signal_for_iteration``:
    ``isinstance(True, int)`` is True in Python; we explicitly reject
    bools to keep ``iteration_id=True`` from sweeping into the
    production bucket.
    """
    ledger_path = tmp_path / "cost_ledger.jsonl"
    _write_ledger(
        ledger_path,
        [
            {"usd_signal": 0.10, "iteration_id": True},
            {"usd_signal": 0.05, "iteration_id": 4},
        ],
    )
    production, benchmark = cost_split_by_source(ledger_path)
    assert production == pytest.approx(0.05)
    assert benchmark == pytest.approx(0.10)


def test_rejects_boolean_usd_signal(tmp_path: Path) -> None:
    """``usd_signal=True`` is a JSON bool -- skipped, not treated as 1.0."""
    ledger_path = tmp_path / "cost_ledger.jsonl"
    _write_ledger(
        ledger_path,
        [
            {"usd_signal": True, "iteration_id": 4},  # bad row, skipped
            {"usd_signal": 0.10, "iteration_id": 4},
        ],
    )
    production, benchmark = cost_split_by_source(ledger_path)
    assert production == pytest.approx(0.10)
    assert benchmark == 0.0
