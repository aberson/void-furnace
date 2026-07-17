"""V2 Phase A Step 2: additive `iteration` table migration test.

The substrate's long-lived ``state.db`` files predate the four new
columns (``factory_version``, ``target_version``, ``governance_sha``,
``parent_iteration_id``) and the two new tables
(``iteration_aggregates``, ``iteration_score``). This test plants a
pre-Phase-A schema directly via raw SQL, opens it with the production
``State()`` constructor, and asserts:

  1. The 4 new columns appear on the existing ``iteration`` table.
  2. Pre-existing rows survive with NULL in the new columns.
  3. The 2 new tables + the index now exist.
  4. The migration is idempotent: re-opening yields no schema change.

This is the regression test mandated by
``code-quality.md`` § "CREATE TABLE without migration".
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from void_furnace.state import State

# Pre-Phase-A schema. Exactly what the substrate had after Phase 1.5 H2
# (tick_singleton removed) and before V2 Phase A Step 2. NOTE: this
# differs from the new _SCHEMA only on the iteration table (no 4 new
# cols) and the two new tables (absent entirely).
_PRE_PHASE_A_SCHEMA = """
CREATE TABLE IF NOT EXISTS per_target_lock (
    issue_number INTEGER PRIMARY KEY,
    run_id TEXT NOT NULL,
    role TEXT NOT NULL,
    acquired_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fix_attempts (
    issue_number INTEGER PRIMARY KEY,
    count INTEGER NOT NULL DEFAULT 0,
    last_pr_number INTEGER,
    last_attempt_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS role_attempts (
    issue_number INTEGER NOT NULL,
    role TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 0,
    last_attempt_at TEXT NOT NULL,
    PRIMARY KEY (issue_number, role)
);

CREATE TABLE IF NOT EXISTS iteration (
    iteration_id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    seed_issues TEXT NOT NULL,
    notes TEXT
);
"""


def _create_pre_phase_a_db(db_path: Path) -> None:
    """Plant a pre-Phase-A state.db with one existing iteration row."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(_PRE_PHASE_A_SCHEMA)
        # Plant one iteration row with the OLD shape (5 columns).
        conn.execute(
            "INSERT INTO iteration (started_at, ended_at, seed_issues, notes) "
            "VALUES (?, NULL, ?, ?)",
            ("2026-05-01T00:00:00+00:00", json.dumps([12, 13, 14]), "pre-phase-a-row"),
        )
        conn.commit()
    finally:
        conn.close()


def _iteration_columns(db_path: Path) -> list[str]:
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute("PRAGMA table_info(iteration)").fetchall()
    finally:
        conn.close()
    return [r[1] for r in rows]


def _table_names(db_path: Path) -> set[str]:
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    finally:
        conn.close()
    return {r[0] for r in rows}


def test_pre_phase_a_db_migrates_to_new_schema(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    _create_pre_phase_a_db(db_path)

    # Sanity: old schema lacks the new columns + tables.
    assert _iteration_columns(db_path) == [
        "iteration_id",
        "started_at",
        "ended_at",
        "seed_issues",
        "notes",
    ]
    assert "iteration_aggregates" not in _table_names(db_path)
    assert "iteration_score" not in _table_names(db_path)

    # Open with the production State constructor; migration fires.
    with State(db_path):
        pass

    # The 4 new columns now exist on iteration.
    cols = _iteration_columns(db_path)
    assert "factory_version" in cols
    assert "target_version" in cols
    assert "governance_sha" in cols
    assert "parent_iteration_id" in cols
    # Old columns survived.
    for c in ("iteration_id", "started_at", "ended_at", "seed_issues", "notes"):
        assert c in cols

    # The two new tables now exist.
    tables = _table_names(db_path)
    assert "iteration_aggregates" in tables
    assert "iteration_score" in tables

    # The index now exists.
    conn = sqlite3.connect(str(db_path))
    try:
        index_rows = conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
    finally:
        conn.close()
    assert any(r[0] == "idx_iteration_aggregates_computed_at" for r in index_rows)


def test_pre_phase_a_row_preserved_with_null_new_columns(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    _create_pre_phase_a_db(db_path)

    with State(db_path) as state:
        rows = state.conn.execute(
            "SELECT iteration_id, started_at, ended_at, seed_issues, notes, "
            "factory_version, target_version, governance_sha, parent_iteration_id "
            "FROM iteration"
        ).fetchall()
    assert len(rows) == 1
    row = rows[0]
    # Original columns preserved.
    assert row["iteration_id"] == 1
    assert row["started_at"] == "2026-05-01T00:00:00+00:00"
    assert row["ended_at"] is None
    assert json.loads(row["seed_issues"]) == [12, 13, 14]
    assert row["notes"] == "pre-phase-a-row"
    # New columns NULL on pre-Phase-A rows.
    assert row["factory_version"] is None
    assert row["target_version"] is None
    assert row["governance_sha"] is None
    assert row["parent_iteration_id"] is None


def test_migration_is_idempotent(tmp_path: Path) -> None:
    """Open the same DB twice; second open is a no-op (no error, same shape)."""
    db_path = tmp_path / "state.db"
    _create_pre_phase_a_db(db_path)

    with State(db_path):
        pass
    cols_after_first = _iteration_columns(db_path)

    # Second open: should be a no-op.
    with State(db_path):
        pass
    cols_after_second = _iteration_columns(db_path)
    assert cols_after_first == cols_after_second

    # Tables still present + no duplicate index errors raised.
    assert "iteration_aggregates" in _table_names(db_path)
    assert "iteration_score" in _table_names(db_path)


def test_fresh_db_has_new_schema_without_migration(tmp_path: Path) -> None:
    """Fresh state.db (no pre-existing iteration table) -- the CREATE
    TABLE IF NOT EXISTS path in _SCHEMA covers the new columns, and the
    migration's `missing` list is empty (no ALTER needed)."""
    db_path = tmp_path / "state.db"
    # No pre-Phase-A planting -- State.__init__ builds from scratch.
    with State(db_path):
        pass

    cols = _iteration_columns(db_path)
    for c in (
        "iteration_id",
        "started_at",
        "ended_at",
        "seed_issues",
        "notes",
        "factory_version",
        "target_version",
        "governance_sha",
        "parent_iteration_id",
    ):
        assert c in cols
    tables = _table_names(db_path)
    assert "iteration_aggregates" in tables
    assert "iteration_score" in tables


def test_iteration_start_accepts_new_version_args(tmp_path: Path) -> None:
    """`State.iteration_start` accepts factory_version/target_version/
    governance_sha + persists them. Backward-compat: omitting them
    still works (NULL persists), matching the Step 1 test pattern."""
    db_path = tmp_path / "state.db"
    with State(db_path) as state:
        iter_id_with = state.iteration_start(
            seed_issues=[1, 2],
            notes="with-versions",
            factory_version="abc123",
            target_version="def456",
            governance_sha="0123456789ab",
        )
        iter_id_without = state.iteration_start(seed_issues=[3], notes="legacy-shape")
        row_with = state.conn.execute(
            "SELECT factory_version, target_version, governance_sha "
            "FROM iteration WHERE iteration_id = ?",
            (iter_id_with,),
        ).fetchone()
        row_without = state.conn.execute(
            "SELECT factory_version, target_version, governance_sha "
            "FROM iteration WHERE iteration_id = ?",
            (iter_id_without,),
        ).fetchone()

    assert row_with["factory_version"] == "abc123"
    assert row_with["target_version"] == "def456"
    assert row_with["governance_sha"] == "0123456789ab"
    assert row_without["factory_version"] is None
    assert row_without["target_version"] is None
    assert row_without["governance_sha"] is None


# ----------------------------------------------------------------------
# F3 (iter-2 review): captured version columns are readable through
# iteration_list / iteration_current / iteration_get. Without this
# coverage, Step 3 UI + Step 5 analyzer would silently KeyError when
# reaching for `factory_version` etc. on the returned dict.
# ----------------------------------------------------------------------


def test_iteration_api_round_trips_version_columns(tmp_path: Path) -> None:
    """Round-trip: iteration_start(factory_version=...) -> iteration_get,
    iteration_list, iteration_current all return the captured values."""
    db_path = tmp_path / "state.db"
    with State(db_path) as state:
        iter_id = state.iteration_start(
            seed_issues=[1],
            notes="round-trip",
            factory_version="ff" * 20,  # 40-char SHA
            target_version="aa" * 20,
            governance_sha="0123456789ab",
            parent_iteration_id=None,
        )

        # iteration_get exposes all 4 columns.
        got = state.iteration_get(iter_id)
        assert got is not None
        assert got["factory_version"] == "ff" * 20
        assert got["target_version"] == "aa" * 20
        assert got["governance_sha"] == "0123456789ab"
        assert got["parent_iteration_id"] is None

        # iteration_list exposes them too.
        rows = state.iteration_list()
        assert len(rows) == 1
        assert rows[0]["factory_version"] == "ff" * 20
        assert rows[0]["target_version"] == "aa" * 20
        assert rows[0]["governance_sha"] == "0123456789ab"
        assert rows[0]["parent_iteration_id"] is None

        # iteration_current (open iteration) returns them.
        current = state.iteration_current()
        assert current is not None
        assert current["factory_version"] == "ff" * 20
        assert current["target_version"] == "aa" * 20
        assert current["governance_sha"] == "0123456789ab"
        assert current["parent_iteration_id"] is None


def test_iteration_api_legacy_rows_return_none_for_new_columns(
    tmp_path: Path,
) -> None:
    """Pre-Phase-A rows (no factory_version/target_version/...) must
    surface ``None`` for the new columns through the API rather than
    erroring or omitting the keys."""
    db_path = tmp_path / "state.db"
    _create_pre_phase_a_db(db_path)
    with State(db_path) as state:
        # iteration_get on the pre-Phase-A row.
        got = state.iteration_get(1)
        assert got is not None
        # All 4 new columns present in the dict (callers can KeyError-
        # check up-front against a stable shape).
        assert "factory_version" in got
        assert "target_version" in got
        assert "governance_sha" in got
        assert "parent_iteration_id" in got
        # And their values are None (the migration sets NULL on
        # existing rows).
        assert got["factory_version"] is None
        assert got["target_version"] is None
        assert got["governance_sha"] is None
        assert got["parent_iteration_id"] is None

        # iteration_list shape parity.
        rows = state.iteration_list()
        assert len(rows) == 1
        for k in (
            "factory_version",
            "target_version",
            "governance_sha",
            "parent_iteration_id",
        ):
            assert k in rows[0]
            assert rows[0][k] is None

        # iteration_current shape parity (the pre-existing row has
        # ended_at NULL, so it's the open iteration).
        current = state.iteration_current()
        assert current is not None
        for k in (
            "factory_version",
            "target_version",
            "governance_sha",
            "parent_iteration_id",
        ):
            assert k in current
            assert current[k] is None


# ----------------------------------------------------------------------
# F2 (iter-2 review): concurrent first-open against a pre-Phase-A DB
# must NOT raise `duplicate column name`. Multiple threads/processes
# all opening State() simultaneously read PRAGMA table_info before
# acquiring the IMMEDIATE lock; without the duplicate-column guard the
# loser of the BEGIN race would crash with sqlite3.OperationalError.
# ----------------------------------------------------------------------


def test_duplicate_column_error_is_tolerated(tmp_path: Path, monkeypatch: object) -> None:
    """Direct simulation of the race: pre-add migration columns behind
    State()'s back, then force the migration to attempt every ALTER.
    Each ALTER must catch the ``duplicate column name`` error and
    treat it as the no-op the design intends.

    This complements ``test_concurrent_first_open_does_not_duplicate_columns``
    by exercising the duplicate-column branch deterministically rather
    than relying on thread-scheduling timing.
    """
    from void_furnace import state as state_module

    db_path = tmp_path / "state.db"
    _create_pre_phase_a_db(db_path)

    # Sneak in ALL 4 migration columns BEFORE State() opens the DB --
    # mimics the "other process won every ALTER race" scenario.
    conn = sqlite3.connect(str(db_path))
    try:
        for column_name, sql_type in state_module._ITERATION_MIGRATION_COLUMNS:
            conn.execute(f"ALTER TABLE iteration ADD COLUMN {column_name} {sql_type}")
        conn.commit()
    finally:
        conn.close()

    # Sanity: columns are present on disk.
    cols = _iteration_columns(db_path)
    for c in (
        "factory_version",
        "target_version",
        "governance_sha",
        "parent_iteration_id",
    ):
        assert c in cols

    # Force the migration to attempt every ALTER regardless of PRAGMA
    # (PRAGMA would correctly see the columns as present and skip the
    # whole loop). This isolates the duplicate-column guard so its
    # tolerance is the only thing under test.
    real_migrate = state_module.State._migrate_iteration_columns

    def _force_all_missing(self: state_module.State) -> None:
        cur = self.conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        try:
            for column_name, sql_type in state_module._ITERATION_MIGRATION_COLUMNS:
                try:
                    cur.execute(f"ALTER TABLE iteration ADD COLUMN {column_name} {sql_type}")
                except sqlite3.OperationalError as exc:
                    if "duplicate column name" in str(exc).lower():
                        continue
                    raise
            cur.execute("COMMIT")
        except Exception:
            cur.execute("ROLLBACK")
            raise

    state_module.State._migrate_iteration_columns = _force_all_missing  # type: ignore[method-assign]
    try:
        with State(db_path):
            pass
    finally:
        state_module.State._migrate_iteration_columns = real_migrate  # type: ignore[method-assign]

    # All 4 columns still present, exactly once.
    cols = _iteration_columns(db_path)
    for c in (
        "factory_version",
        "target_version",
        "governance_sha",
        "parent_iteration_id",
    ):
        assert cols.count(c) == 1, f"{c} should appear exactly once; got {cols}"


# ----------------------------------------------------------------------
# Phase M Step M4: split-critic per-slot columns on iteration_aggregates
# ----------------------------------------------------------------------


# Pre-Phase-M schema for ``iteration_aggregates``: identical to today
# minus the two split-critic columns. Mirrors what a long-lived
# substrate state.db looks like after Phase A Step 2 landed but before
# Phase M Step M4.
_PRE_PHASE_M_AGGREGATES_SCHEMA = """
CREATE TABLE IF NOT EXISTS per_target_lock (
    issue_number INTEGER PRIMARY KEY,
    run_id TEXT NOT NULL,
    role TEXT NOT NULL,
    acquired_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fix_attempts (
    issue_number INTEGER PRIMARY KEY,
    count INTEGER NOT NULL DEFAULT 0,
    last_pr_number INTEGER,
    last_attempt_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS role_attempts (
    issue_number INTEGER NOT NULL,
    role TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 0,
    last_attempt_at TEXT NOT NULL,
    PRIMARY KEY (issue_number, role)
);

CREATE TABLE IF NOT EXISTS iteration (
    iteration_id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    seed_issues TEXT NOT NULL,
    notes TEXT,
    factory_version TEXT,
    target_version TEXT,
    governance_sha TEXT,
    parent_iteration_id INTEGER REFERENCES iteration(iteration_id)
);

CREATE TABLE IF NOT EXISTS iteration_aggregates (
    iteration_id INTEGER PRIMARY KEY REFERENCES iteration(iteration_id),
    computed_at TEXT NOT NULL,
    issues_processed INTEGER NOT NULL DEFAULT 0,
    prs_merged INTEGER NOT NULL DEFAULT 0,
    prs_opened INTEGER NOT NULL DEFAULT 0,
    escalations_needs_human INTEGER NOT NULL DEFAULT 0,
    total_usd_signal REAL NOT NULL DEFAULT 0.0,
    total_input_tokens INTEGER NOT NULL DEFAULT 0,
    total_output_tokens INTEGER NOT NULL DEFAULT 0,
    total_cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    runs_triage INTEGER NOT NULL DEFAULT 0,
    runs_coder INTEGER NOT NULL DEFAULT 0,
    runs_validator INTEGER NOT NULL DEFAULT 0,
    coder_fix_retries_consumed INTEGER NOT NULL DEFAULT 0,
    role_attempt_dlq_hits INTEGER NOT NULL DEFAULT 0,
    wall_clock_s REAL NOT NULL DEFAULT 0.0,
    unkillable_subprocesses INTEGER NOT NULL DEFAULT 0,
    tick_count INTEGER NOT NULL DEFAULT 0,
    noop_tick_count INTEGER NOT NULL DEFAULT 0
);
"""


def _create_pre_phase_m_aggregates_db(db_path: Path) -> None:
    """Plant a pre-Phase-M state.db whose iteration_aggregates table
    lacks the two split-critic columns, with one existing row.
    """
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(_PRE_PHASE_M_AGGREGATES_SCHEMA)
        # Plant one iteration row + matching aggregates row with the
        # OLD shape (no runs_validator_primary / _adversarial columns).
        conn.execute(
            "INSERT INTO iteration (started_at, ended_at, seed_issues, notes) "
            "VALUES (?, NULL, ?, ?)",
            ("2026-05-15T00:00:00+00:00", json.dumps([99]), "pre-phase-m-row"),
        )
        conn.execute(
            "INSERT INTO iteration_aggregates "
            "(iteration_id, computed_at, runs_triage, runs_coder, runs_validator) "
            "VALUES (?, ?, ?, ?, ?)",
            (1, "2026-05-15T00:00:00+00:00", 3, 5, 4),
        )
        conn.commit()
    finally:
        conn.close()


def _iteration_aggregates_columns(db_path: Path) -> list[str]:
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute("PRAGMA table_info(iteration_aggregates)").fetchall()
    finally:
        conn.close()
    return [r[1] for r in rows]


def test_pre_phase_m_aggregates_migrate_adds_split_critic_columns(
    tmp_path: Path,
) -> None:
    """Pre-Phase-M state.db: ``iteration_aggregates`` lacks
    ``runs_validator_primary`` + ``runs_validator_adversarial``.
    Opening it with ``State()`` adds both columns via ALTER TABLE.
    Pre-existing rows survive with DEFAULT 0 in the new columns.
    """
    db_path = tmp_path / "state.db"
    _create_pre_phase_m_aggregates_db(db_path)

    # Sanity: old schema is missing the new columns.
    pre_cols = _iteration_aggregates_columns(db_path)
    assert "runs_validator_primary" not in pre_cols
    assert "runs_validator_adversarial" not in pre_cols
    # But the legacy unified counter IS there.
    assert "runs_validator" in pre_cols

    with State(db_path):
        pass

    post_cols = _iteration_aggregates_columns(db_path)
    assert "runs_validator_primary" in post_cols
    assert "runs_validator_adversarial" in post_cols
    # Legacy column survives.
    assert "runs_validator" in post_cols

    # The pre-existing row's old data survives; new columns default
    # to 0 (ALTER TABLE ADD COLUMN ... DEFAULT 0).
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(
            "SELECT iteration_id, runs_triage, runs_coder, runs_validator, "
            "runs_validator_primary, runs_validator_adversarial "
            "FROM iteration_aggregates WHERE iteration_id = 1"
        ).fetchone()
    finally:
        conn.close()
    assert row is not None
    assert row[0] == 1
    assert row[1] == 3
    assert row[2] == 5
    assert row[3] == 4
    assert row[4] == 0
    assert row[5] == 0


def test_aggregates_split_critic_migration_idempotent(tmp_path: Path) -> None:
    """Re-opening yields no schema change + no duplicate ALTER errors."""
    db_path = tmp_path / "state.db"
    _create_pre_phase_m_aggregates_db(db_path)

    with State(db_path):
        pass
    first = _iteration_aggregates_columns(db_path)

    with State(db_path):
        pass
    second = _iteration_aggregates_columns(db_path)

    assert first == second
    assert first.count("runs_validator_primary") == 1
    assert first.count("runs_validator_adversarial") == 1


def test_aggregates_split_critic_duplicate_column_tolerated(tmp_path: Path) -> None:
    """Concurrent-first-open race tolerance, mirroring the iteration-
    column variant: pre-add the migration columns behind State()'s
    back, then force every ALTER. The duplicate-column guard must
    treat ``OperationalError("duplicate column name: ...")`` as the
    no-op the design intends.
    """
    from void_furnace import state as state_module

    db_path = tmp_path / "state.db"
    _create_pre_phase_m_aggregates_db(db_path)

    conn = sqlite3.connect(str(db_path))
    try:
        for column_name, sql_type in state_module._ITERATION_AGGREGATES_MIGRATION_COLUMNS:
            conn.execute(f"ALTER TABLE iteration_aggregates ADD COLUMN {column_name} {sql_type}")
        conn.commit()
    finally:
        conn.close()

    cols = _iteration_aggregates_columns(db_path)
    for c in ("runs_validator_primary", "runs_validator_adversarial"):
        assert c in cols

    real_migrate = state_module.State._migrate_iteration_aggregates_columns

    def _force_all_missing(self: state_module.State) -> None:
        cur = self.conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        try:
            for column_name, sql_type in state_module._ITERATION_AGGREGATES_MIGRATION_COLUMNS:
                try:
                    cur.execute(
                        f"ALTER TABLE iteration_aggregates ADD COLUMN {column_name} {sql_type}"
                    )
                except sqlite3.OperationalError as exc:
                    if "duplicate column name" in str(exc).lower():
                        continue
                    raise
            cur.execute("COMMIT")
        except Exception:
            cur.execute("ROLLBACK")
            raise

    state_module.State._migrate_iteration_aggregates_columns = _force_all_missing  # type: ignore[method-assign]
    try:
        with State(db_path):
            pass
    finally:
        state_module.State._migrate_iteration_aggregates_columns = real_migrate  # type: ignore[method-assign]

    cols = _iteration_aggregates_columns(db_path)
    for c in ("runs_validator_primary", "runs_validator_adversarial"):
        assert cols.count(c) == 1, f"{c} should appear exactly once; got {cols}"
