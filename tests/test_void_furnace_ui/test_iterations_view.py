"""Behavior tests for ``iterations_view`` service.

Plants real State() + IterationsLedger fixture data, then drives the
service against the resulting state.db. Mirrors the pattern in
``test_flow_state.py``: real SQLite + JSONL, no mocks; the read-only
service is exercised end-to-end against the writable seed path.

Covers:
- empty / missing DB -> empty tuple / None
- multiple iterations -> DESC ordering by iteration_id
- no iteration_score row -> ``score_status == "PROVISIONAL"``
- iteration_score with ``gates_passed=0`` -> ``"INVALID"``
- iteration_score with ``provisional=1`` -> ``"PROVISIONAL"``
- iteration_score with ``provisional=0`` + ``gates_passed=1`` -> ``"FINAL"``
- missing aggregates row -> detail has ``aggregates is None``
- JSON-malformed score fields -> coerce to None
- holdout import discipline (KDD-2): the service does not transitively
  pull ``holdout`` or ``critic`` modules.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

from void_furnace.iterations import IterationAggregates, IterationsLedger
from void_furnace.state import State
from void_furnace_ui.services.iterations_view import (
    IterationDetail,
    IterationRow,
    get_iteration_detail,
    list_iterations,
)


def _seed_iterations(state: State, ledger: IterationsLedger, *, count: int) -> list[int]:
    """Start `count` iterations and end them; return their ids in order."""
    ids: list[int] = []
    for i in range(count):
        ids.append(
            state.iteration_start(
                seed_issues=[100 + i],
                notes=f"iter {i}",
                factory_version=f"v{i}abcdef0123456789",
                target_version=f"t{i}fedcba9876543210",
                governance_sha=f"g{i}{'0' * 39}",
                parent_iteration_id=ids[-1] if ids else None,
            )
        )
        ledger.record_start(
            iteration_id=ids[-1],
            seed_issues=[100 + i],
            factory_version=f"v{i}abcdef0123456789",
            target_version=f"t{i}fedcba9876543210",
            governance_sha=f"g{i}{'0' * 39}",
            notes=f"iter {i}",
        )
    return ids


def test_list_iterations_empty_when_no_db(tmp_path: Path) -> None:
    db_path = tmp_path / "missing.db"
    assert list_iterations(db_path) == ()


def test_get_iteration_detail_none_when_no_db(tmp_path: Path) -> None:
    db_path = tmp_path / "missing.db"
    assert get_iteration_detail(db_path, 1) is None


def test_list_iterations_empty_when_no_rows(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    with State(db_path):
        pass  # creates schema only
    assert list_iterations(db_path) == ()


def test_list_iterations_sorted_desc(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    ledger_path = tmp_path / "iterations.jsonl"
    with State(db_path) as state:
        ledger = IterationsLedger(ledger_path, state)
        ids = _seed_iterations(state, ledger, count=3)

    rows = list_iterations(db_path)
    assert isinstance(rows, tuple)
    assert tuple(r.iteration_id for r in rows) == tuple(reversed(ids))
    for row in rows:
        assert isinstance(row, IterationRow)
        # `record_start` seeds an aggregates row of zeros + timestamp.
        assert row.issues_processed == 0
        assert row.total_usd_signal == 0.0
        # No score row yet -> PROVISIONAL.
        assert row.score_status == "PROVISIONAL"


def test_list_iterations_version_columns(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    ledger_path = tmp_path / "iterations.jsonl"
    with State(db_path) as state:
        ledger = IterationsLedger(ledger_path, state)
        ids = _seed_iterations(state, ledger, count=2)

    rows = list_iterations(db_path)
    by_id = {r.iteration_id: r for r in rows}
    assert by_id[ids[0]].factory_version == "v0abcdef0123456789"
    assert by_id[ids[0]].target_version == "t0fedcba9876543210"
    assert by_id[ids[0]].governance_sha == "g0" + "0" * 39
    assert by_id[ids[0]].parent_iteration_id is None
    assert by_id[ids[1]].parent_iteration_id == ids[0]


def test_list_iterations_limit_caps_results(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    ledger_path = tmp_path / "iterations.jsonl"
    with State(db_path) as state:
        ledger = IterationsLedger(ledger_path, state)
        _seed_iterations(state, ledger, count=5)

    rows = list_iterations(db_path, limit=2)
    assert len(rows) == 2


def test_list_iterations_limit_zero_returns_empty(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    ledger_path = tmp_path / "iterations.jsonl"
    with State(db_path) as state:
        ledger = IterationsLedger(ledger_path, state)
        _seed_iterations(state, ledger, count=1)

    assert list_iterations(db_path, limit=0) == ()


def _insert_score_row(
    db_path: Path,
    *,
    iteration_id: int,
    provisional: int,
    gates_passed: int,
    hi_breakdown: str = "[]",
    gate_failures: str = "[]",
    diagnostics: str = "[]",
    notes: str | None = None,
    hi_compliance_ratio: float | None = None,
) -> None:
    """Write one ``iteration_score`` row via a one-off RW connection."""
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "INSERT OR REPLACE INTO iteration_score "
            "(iteration_id, computed_at, provisional, gates_passed, "
            " gate_failures, hi_compliance_ratio, hi_breakdown, diagnostics, notes) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                iteration_id,
                "2026-05-20T00:00:00+00:00",
                provisional,
                gates_passed,
                gate_failures,
                hi_compliance_ratio,
                hi_breakdown,
                diagnostics,
                notes,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def test_score_status_invalid_when_gates_failed(tmp_path: Path) -> None:
    """``provisional=0`` + ``gates_passed=0`` -> INVALID.

    Phase A Step 3 iter-2 F3 flipped precedence so a ``provisional=1``
    row no longer reads INVALID even when gates failed (the
    ``test_score_status_provisional_wins_over_failing_gates`` test
    below covers that case). This test now asserts the
    sealed-but-failed shape that the operator should see as INVALID.
    """
    db_path = tmp_path / "state.db"
    ledger_path = tmp_path / "iterations.jsonl"
    with State(db_path) as state:
        ledger = IterationsLedger(ledger_path, state)
        ids = _seed_iterations(state, ledger, count=1)

    _insert_score_row(
        db_path,
        iteration_id=ids[0],
        provisional=0,
        gates_passed=0,
    )

    rows = list_iterations(db_path)
    assert rows[0].score_status == "INVALID"


def test_score_status_provisional_wins_over_failing_gates(tmp_path: Path) -> None:
    """``provisional=1`` + ``gates_passed=0`` -> PROVISIONAL.

    Phase A Step 3 iter-2 F3: plan §7 wording labels the provisional
    flag as the dominant signal. An iteration that the scorer flagged
    provisional but whose gates failed is shown as PROVISIONAL (not
    INVALID) so the operator isn't misled into thinking the scorer
    sealed an invalid verdict.
    """
    db_path = tmp_path / "state.db"
    ledger_path = tmp_path / "iterations.jsonl"
    with State(db_path) as state:
        ledger = IterationsLedger(ledger_path, state)
        ids = _seed_iterations(state, ledger, count=1)

    _insert_score_row(
        db_path,
        iteration_id=ids[0],
        provisional=1,
        gates_passed=0,
    )

    rows = list_iterations(db_path)
    assert rows[0].score_status == "PROVISIONAL"


def test_score_status_partial_corruption_does_not_become_final() -> None:
    """``provisional=NULL`` + ``gates_passed=1`` MUST NOT promote to FINAL.

    Phase A Step 3 iter-2 F4: a hand-edited DB row missing the
    provisional flag but with gates passing is treated as PROVISIONAL,
    not FINAL. FINAL requires BOTH columns to be definitively set
    (provisional=0 AND gates_passed=1).

    The ``iteration_score`` schema declares both columns ``NOT NULL``;
    this case only reaches the helper through a SQLite LEFT JOIN
    against a row that was never written (one column populated by a
    hand-edit, the other absent) or against a schema that was relaxed
    by a future migration. Exercise the pure helper directly rather
    than fabricate a NULL-constraint-violating row.
    """
    from void_furnace_ui.services.iterations_view import _score_status_from_pair

    assert _score_status_from_pair(None, 1) == "PROVISIONAL"


def test_score_status_partial_corruption_provisional_zero_gates_null() -> None:
    """``provisional=0`` + ``gates_passed=NULL`` -> PROVISIONAL (not FINAL).

    Same F4 spirit: FINAL requires BOTH columns explicitly set. The
    partial-write case stays on the cautious side of the verdict.
    """
    from void_furnace_ui.services.iterations_view import _score_status_from_pair

    assert _score_status_from_pair(0, None) == "PROVISIONAL"


def test_score_status_provisional_when_provisional_flag_set(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    ledger_path = tmp_path / "iterations.jsonl"
    with State(db_path) as state:
        ledger = IterationsLedger(ledger_path, state)
        ids = _seed_iterations(state, ledger, count=1)

    _insert_score_row(
        db_path,
        iteration_id=ids[0],
        provisional=1,
        gates_passed=1,
    )

    rows = list_iterations(db_path)
    assert rows[0].score_status == "PROVISIONAL"


def test_score_status_final_when_non_provisional_pass(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    ledger_path = tmp_path / "iterations.jsonl"
    with State(db_path) as state:
        ledger = IterationsLedger(ledger_path, state)
        ids = _seed_iterations(state, ledger, count=1)

    _insert_score_row(
        db_path,
        iteration_id=ids[0],
        provisional=0,
        gates_passed=1,
    )

    rows = list_iterations(db_path)
    assert rows[0].score_status == "FINAL"


def test_get_iteration_detail_returns_dataclass(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    ledger_path = tmp_path / "iterations.jsonl"
    with State(db_path) as state:
        ledger = IterationsLedger(ledger_path, state)
        ids = _seed_iterations(state, ledger, count=1)

    detail = get_iteration_detail(db_path, ids[0])
    assert isinstance(detail, IterationDetail)
    assert detail.iteration_id == ids[0]
    assert detail.factory_version == "v0abcdef0123456789"
    assert detail.governance_sha is not None and detail.governance_sha.startswith("g0")
    assert detail.aggregates is not None
    assert detail.aggregates["iteration_id"] == ids[0]
    assert detail.aggregates["total_usd_signal"] == 0.0
    # No score row planted -> score is None.
    assert detail.score is None


def test_get_iteration_detail_includes_parsed_score(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    ledger_path = tmp_path / "iterations.jsonl"
    with State(db_path) as state:
        ledger = IterationsLedger(ledger_path, state)
        ids = _seed_iterations(state, ledger, count=1)

    _insert_score_row(
        db_path,
        iteration_id=ids[0],
        provisional=0,
        gates_passed=1,
        hi_breakdown='[{"hi": "HI-1", "ok": true}]',
        gate_failures="[]",
        diagnostics='[{"warning": "noisy validator"}]',
        notes="happy path",
        hi_compliance_ratio=0.85,
    )

    detail = get_iteration_detail(db_path, ids[0])
    assert detail is not None
    assert detail.score is not None
    assert detail.score.provisional is False
    assert detail.score.gates_passed is True
    assert detail.score.hi_compliance_ratio == 0.85
    assert detail.score.hi_breakdown == [{"hi": "HI-1", "ok": True}]
    assert detail.score.diagnostics == [{"warning": "noisy validator"}]
    assert detail.score.gate_failures == []
    assert detail.score.notes == "happy path"


def test_get_iteration_detail_tolerates_malformed_json(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    ledger_path = tmp_path / "iterations.jsonl"
    with State(db_path) as state:
        ledger = IterationsLedger(ledger_path, state)
        ids = _seed_iterations(state, ledger, count=1)

    _insert_score_row(
        db_path,
        iteration_id=ids[0],
        provisional=1,
        gates_passed=1,
        hi_breakdown="not json {",
        gate_failures='"a string is not a list or dict"',
        diagnostics="42",
    )

    detail = get_iteration_detail(db_path, ids[0])
    assert detail is not None
    assert detail.score is not None
    # All three malformed-or-non-collection blobs coerce to None.
    assert detail.score.hi_breakdown is None
    assert detail.score.gate_failures is None
    assert detail.score.diagnostics is None


def test_get_iteration_detail_returns_none_for_missing_id(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    ledger_path = tmp_path / "iterations.jsonl"
    with State(db_path) as state:
        ledger = IterationsLedger(ledger_path, state)
        _seed_iterations(state, ledger, count=1)

    assert get_iteration_detail(db_path, 9999) is None


def test_get_iteration_detail_handles_missing_aggregates(tmp_path: Path) -> None:
    """Iteration row exists but aggregates row missing -> detail.aggregates is None."""
    db_path = tmp_path / "state.db"
    with State(db_path) as state:
        # Use raw iteration_start so we skip the ledger's record_start
        # (which seeds the aggregates row).
        iter_id = state.iteration_start(
            seed_issues=[1],
            notes=None,
            factory_version=None,
            target_version=None,
            governance_sha=None,
            parent_iteration_id=None,
        )

    detail = get_iteration_detail(db_path, iter_id)
    assert detail is not None
    assert detail.aggregates is None
    assert detail.score is None


def test_list_iterations_handles_aggregates_with_real_values(tmp_path: Path) -> None:
    """record_end writes non-zero aggregates -> the summary row reflects them."""
    db_path = tmp_path / "state.db"
    ledger_path = tmp_path / "iterations.jsonl"
    with State(db_path) as state:
        ledger = IterationsLedger(ledger_path, state)
        iter_id = state.iteration_start(
            seed_issues=[7],
            notes=None,
            factory_version="abc1234",
            target_version="def5678",
            governance_sha="g" * 40,
            parent_iteration_id=None,
        )
        ledger.record_start(
            iteration_id=iter_id,
            seed_issues=[7],
            factory_version="abc1234",
            target_version="def5678",
            governance_sha="g" * 40,
            notes=None,
        )
        state.iteration_end(iter_id, notes="done")
        ledger.record_end(
            iteration_id=iter_id,
            aggregates=IterationAggregates(
                iteration_id=iter_id,
                computed_at="2026-05-20T00:00:00+00:00",
                issues_processed=3,
                prs_merged=2,
                total_usd_signal=0.42,
                total_input_tokens=1234,
                wall_clock_s=600.0,
            ),
            notes=None,
        )

    rows = list_iterations(db_path)
    assert len(rows) == 1
    head = rows[0]
    assert head.issues_processed == 3
    assert head.prs_merged == 2
    assert head.total_usd_signal == 0.42
    assert head.total_input_tokens == 1234
    assert head.wall_clock_s == 600.0
    assert head.ended_at is not None


def test_list_iterations_tolerates_corrupt_db(tmp_path: Path) -> None:
    """Non-sqlite file at db_path -> empty tuple, no exception."""
    db_path = tmp_path / "state.db"
    db_path.write_bytes(b"this is not sqlite \x00\x01\x02")
    assert list_iterations(db_path) == ()
    assert get_iteration_detail(db_path, 1) is None


def test_service_does_not_import_holdout() -> None:
    """KDD-2 holdout principle: the iterations_view module MUST NOT
    transitively import ``holdout`` or ``critic`` prompt material.

    Runs a clean Python subprocess to import only the service module
    and report which ``void_furnace.*`` modules ended up loaded. An
    in-process check via ``sys.modules`` would be unreliable because
    sibling tests in this suite import workflows that legitimately
    pull in ``holdout`` (e.g. ``validator.py``); the subprocess
    isolates the dependency closure to ``iterations_view`` alone.
    """
    import subprocess

    script = (
        "import sys, json\n"
        "import void_furnace_ui.services.iterations_view  # noqa: F401\n"
        "print(json.dumps(sorted(k for k in sys.modules if k.startswith('void_furnace'))))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        shell=False,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, (
        f"isolated import failed (exit {proc.returncode}):\n"
        f"--- stdout ---\n{proc.stdout}\n--- stderr ---\n{proc.stderr}"
    )
    import json as _json

    loaded_modules = set(_json.loads(proc.stdout.strip()))
    forbidden = {"void_furnace.holdout", "void_furnace.critic"}
    leaks = forbidden & loaded_modules
    assert not leaks, (
        f"iterations_view transitively imports forbidden modules: {leaks}. "
        "Holdout / critic material must not reach the UI."
    )


def test_iteration_row_and_detail_are_frozen() -> None:
    """The two new dataclasses must be ``frozen=True`` (tripwire-style).

    The repo's UI-dataclasses-frozen sweep in test_flow_state lists
    every UI dataclass by name; this test adds a focused mirror so a
    later refactor that moves the sweep around doesn't lose coverage
    of the new types.
    """
    from void_furnace_ui.services.iterations_view import IterationScore

    for cls in (IterationRow, IterationDetail, IterationScore):
        params = getattr(cls, "__dataclass_params__", None)
        assert params is not None, f"{cls.__name__} is not a dataclass"
        assert params.frozen is True, f"{cls.__name__} must be frozen=True"
