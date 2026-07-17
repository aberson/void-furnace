"""Tests for scripts/m6-backfill-iterations.py.

The script is a one-shot operator command run after M6 deploys:
stamps any iteration row with NULL ``harness_version_id`` to ``"v0"``.
Tests verify:

  - 2 NULL rows -> 2 updates on first run
  - re-running -> 0 updates (idempotent)
  - --dry-run reports the count but writes nothing
"""

from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path

import pytest

from void_furnace.state import State

# Resolve the script path once -- the file isn't a real package so we
# can't `from scripts import ...` portably.
_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _REPO_ROOT / "scripts" / "m6-backfill-iterations.py"


def _seed_two_null_rows(db_path: Path) -> None:
    """Create two iteration rows then NULL out their harness_version_id.

    This mirrors what the substrate state.db looks like pre-M6: the
    Phase A V2 migration added the column, but the existing
    iterations 1+2 were inserted before iteration_start started
    populating it.
    """
    with State(db_path) as state:
        state.iteration_start([1], "pre-M5 iter A")
        state.iteration_start([2], "pre-M5 iter B")
        state.conn.execute("UPDATE iteration SET harness_version_id = NULL")


def _load_script_main() -> object:
    """Load the script's `main` function by file path.

    The script is dash-named (``m6-backfill-iterations.py``), not a
    valid Python module name, so we use importlib to load it directly.
    """
    spec = importlib.util.spec_from_file_location("m6_backfill_iterations", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.main  # type: ignore[no-any-return]


def _harness_versions(db_path: Path) -> list[str | None]:
    """Read the harness_version_id of every iteration row, in id order."""
    with State(db_path) as state:
        cur = state.conn.execute(
            "SELECT harness_version_id FROM iteration ORDER BY iteration_id ASC"
        )
        return [row[0] for row in cur.fetchall()]


# ---------------------------------------------------------------------
# in-process: importlib-load + call main()
# ---------------------------------------------------------------------


def test_backfill_updates_two_null_rows(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db = tmp_path / "state.db"
    _seed_two_null_rows(db)
    assert _harness_versions(db) == [None, None]

    main = _load_script_main()
    rc = main(["--db", str(db)])  # type: ignore[operator]
    assert rc == 0
    assert _harness_versions(db) == ["v0", "v0"]
    out = capsys.readouterr().out
    assert "updated 2 iteration row(s)" in out


def test_backfill_is_idempotent(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db = tmp_path / "state.db"
    _seed_two_null_rows(db)

    main = _load_script_main()
    rc1 = main(["--db", str(db)])  # type: ignore[operator]
    assert rc1 == 0
    capsys.readouterr()  # drain

    # Re-run -> 0 rows match the IS NULL predicate.
    rc2 = main(["--db", str(db)])  # type: ignore[operator]
    assert rc2 == 0
    out = capsys.readouterr().out
    assert "no rows to update" in out


def test_backfill_dry_run_reports_but_does_not_write(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "state.db"
    _seed_two_null_rows(db)

    main = _load_script_main()
    rc = main(["--db", str(db), "--dry-run"])  # type: ignore[operator]
    assert rc == 0
    out = capsys.readouterr().out
    assert "[dry-run]" in out
    assert "would update 2 iteration row(s)" in out
    # The DB must NOT have been updated.
    assert _harness_versions(db) == [None, None]


def test_backfill_skips_rows_already_populated(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A row whose harness_version_id is already 'v1' (because it was
    inserted post-M5) MUST NOT be flipped back to 'v0'."""
    db = tmp_path / "state.db"
    with State(db) as state:
        # Row 1: pre-M5 (NULL); Row 2: post-M5 (already 'v1').
        state.iteration_start([1], "pre-M5")
        state.conn.execute("UPDATE iteration SET harness_version_id = NULL")
        state.iteration_start([2], "post-M5", harness_version_id="v1")

    main = _load_script_main()
    rc = main(["--db", str(db)])  # type: ignore[operator]
    assert rc == 0
    versions = _harness_versions(db)
    assert versions == ["v0", "v1"], "row 1 should be flipped to 'v0', row 2 must remain 'v1'"


# ---------------------------------------------------------------------
# D-3 (iter-2 trim): test_backfill_subprocess_invocation deleted.
# importlib-based tests already exec the script's real main() in-process;
# the subprocess variant added wall-clock without coverage delta (and
# brought Windows-path-quoting risk via sys.executable + str(_SCRIPT)).
# ---------------------------------------------------------------------


# ---------------------------------------------------------------------
# M-6: pre-M5 DB schema migration coverage
#
# The script implicitly relies on M5's additive migration: ``State(db)``
# init triggers ``_migrate_iteration_columns``, which ALTERs the
# ``iteration`` table to add ``harness_version_id`` if missing. This is
# load-bearing on the operator's first deploy (the substrate state.db
# pre-dates M5 and won't have the column). Test it explicitly so a
# future regression in State init doesn't silently break the backfill
# script's first run.
# ---------------------------------------------------------------------


def _seed_pre_m5_db_with_null_iteration(db_path: Path) -> None:
    """Build a DB that mirrors the pre-M5 substrate schema.

    Creates the ``iteration`` table WITHOUT the ``harness_version_id``
    column, inserts one row, and never touches the other tables. The
    backfill script's ``State(db)`` init must add the column via the
    additive ALTER before the SELECT/UPDATE runs.
    """
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        # Pre-M5 shape: includes the V2 Phase A columns but lacks
        # harness_version_id. Order matches state.py's _SCHEMA up to
        # where Phase M added the new column at the tail.
        conn.execute(
            """
            CREATE TABLE iteration (
                iteration_id INTEGER PRIMARY KEY AUTOINCREMENT,
                started_at TEXT NOT NULL,
                ended_at TEXT,
                seed_issues TEXT NOT NULL,
                notes TEXT,
                factory_version TEXT,
                target_version TEXT,
                governance_sha TEXT,
                parent_iteration_id INTEGER REFERENCES iteration(iteration_id)
            )
            """
        )
        conn.execute(
            "INSERT INTO iteration (started_at, seed_issues, notes) VALUES (?, ?, ?)",
            ("2026-05-01T00:00:00+00:00", "[1]", "pre-M5 iter"),
        )
    finally:
        conn.close()


def test_backfill_on_pre_m5_db_adds_column_first(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Backfill against a DB whose `iteration` table lacks
    `harness_version_id` must succeed: State() init ALTERs the column
    in, then the UPDATE stamps the existing row with 'v0'.

    M-6 (iter-2): this load-bearing behavior was uncovered. Without
    it, the operator's first post-M6 deploy would either raise
    "no such column" or silently no-op depending on State init order.
    """
    db = tmp_path / "state.db"
    _seed_pre_m5_db_with_null_iteration(db)

    # Pre-condition: column does NOT exist before the script runs.
    conn = sqlite3.connect(str(db), isolation_level=None)
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(iteration)")}
    finally:
        conn.close()
    assert "harness_version_id" not in cols, "test fixture must start without the column"

    main = _load_script_main()
    rc = main(["--db", str(db)])  # type: ignore[operator]
    assert rc == 0

    # Post-condition: column now exists AND the pre-existing row is
    # stamped 'v0'.
    conn = sqlite3.connect(str(db), isolation_level=None)
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(iteration)")}
        rows = list(
            conn.execute(
                "SELECT iteration_id, harness_version_id FROM iteration ORDER BY iteration_id"
            )
        )
    finally:
        conn.close()
    assert "harness_version_id" in cols, "M5 migration did not add the column"
    assert rows == [(1, "v0")]

    out = capsys.readouterr().out
    assert "updated 1 iteration row(s)" in out


# ---------------------------------------------------------------------
# M-4: explicit --db typo guard (file does not exist on disk)
# ---------------------------------------------------------------------


def test_backfill_explicit_db_path_missing_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A typoed --db path MUST NOT silently create an empty DB.

    The previous incident (workspace memory:
    feedback_substrate_db_query_path) is: SQLite ``connect(path)``
    auto-creates the file when missing; combined with the script's
    "no rows to update" exit-0 path, an operator typo surfaces as a
    false success against a brand-new empty DB. The script now refuses
    explicit --db values that don't already exist.
    """
    bogus = tmp_path / "definitely-not-here" / "state.db"
    assert not bogus.exists()

    main = _load_script_main()
    rc = main(["--db", str(bogus)])  # type: ignore[operator]
    assert rc == 2
    err = capsys.readouterr().err
    assert "--db path does not exist" in err
    assert str(bogus) in err
    # And we did NOT create the file as a side-effect.
    assert not bogus.exists()
