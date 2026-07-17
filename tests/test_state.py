"""Tests for void_furnace.state."""

from __future__ import annotations

import sqlite3
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from void_furnace.state import State


def test_schema_creates_expected_tables(tmp_path: Path) -> None:
    """H2: ``tick_singleton`` MUST NOT be present (regression guard against
    re-introducing the dead-schema table); the per-role DLQ
    ``role_attempts`` table MUST be present.

    The previous incarnation of this test asserted ``tick_singleton`` IS
    in the schema; H2 actively drops it (lockfile is the sole
    tick-overlap guard) so the assertion is flipped here.
    """
    db = tmp_path / "state.db"
    with State(db):
        pass
    conn = sqlite3.connect(str(db))
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()
        names = {r[0] for r in rows}
    finally:
        conn.close()
    # H2: tick_singleton is DEAD SCHEMA -- the lockfile already enforces
    # tick-overlap and the table was never written. The DROP IF EXISTS
    # at _init_schema() top is the migration mechanism.
    assert "tick_singleton" not in names
    assert {"per_target_lock", "fix_attempts", "role_attempts", "iteration"} <= names
    # Phase N Step N2: autoresearch lock table is created on State init.
    assert "autoresearch_lock" in names
    # Phase N Step N3: autoresearch_iteration cycle-tracker table is also
    # created on State init.
    assert "autoresearch_iteration" in names


def test_autoresearch_iteration_table_shape(tmp_path: Path) -> None:
    """Phase N Step N3: ``autoresearch_iteration`` table exists with the
    expected columns (id INTEGER PK, started_at TEXT NOT NULL, ended_at
    TEXT nullable, status TEXT NOT NULL, total_usd REAL NOT NULL DEFAULT 0).
    """
    db = tmp_path / "state.db"
    with State(db):
        pass
    conn = sqlite3.connect(str(db))
    try:
        cols = conn.execute("PRAGMA table_info(autoresearch_iteration)").fetchall()
    finally:
        conn.close()
    # PRAGMA table_info row shape: (cid, name, type, notnull, dflt_value, pk)
    by_name = {row[1]: row for row in cols}
    assert set(by_name) == {"id", "started_at", "ended_at", "status", "total_usd"}
    # id: INTEGER PRIMARY KEY (pk == 1, type INTEGER)
    assert by_name["id"][2].upper() == "INTEGER"
    assert by_name["id"][5] == 1  # pk
    # started_at: TEXT NOT NULL
    assert by_name["started_at"][2].upper() == "TEXT"
    assert by_name["started_at"][3] == 1
    # ended_at: TEXT nullable (set on end())
    assert by_name["ended_at"][2].upper() == "TEXT"
    assert by_name["ended_at"][3] == 0  # nullable
    # status: TEXT NOT NULL
    assert by_name["status"][2].upper() == "TEXT"
    assert by_name["status"][3] == 1
    # total_usd: REAL NOT NULL DEFAULT 0
    assert by_name["total_usd"][2].upper() == "REAL"
    assert by_name["total_usd"][3] == 1


def test_autoresearch_lock_table_shape(tmp_path: Path) -> None:
    """Phase N Step N2: ``autoresearch_lock`` table exists with the two
    expected columns (holder TEXT NOT NULL, acquired_at TEXT NOT NULL).
    """
    db = tmp_path / "state.db"
    with State(db):
        pass
    conn = sqlite3.connect(str(db))
    try:
        cols = conn.execute("PRAGMA table_info(autoresearch_lock)").fetchall()
    finally:
        conn.close()
    # PRAGMA table_info row shape: (cid, name, type, notnull, dflt_value, pk)
    by_name = {row[1]: row for row in cols}
    assert set(by_name) == {"holder", "acquired_at"}
    assert by_name["holder"][2].upper() == "TEXT"
    assert by_name["holder"][3] == 1  # NOT NULL
    assert by_name["acquired_at"][2].upper() == "TEXT"
    assert by_name["acquired_at"][3] == 1  # NOT NULL


def test_init_schema_actively_drops_existing_tick_singleton(tmp_path: Path) -> None:
    """The ``DROP TABLE IF EXISTS tick_singleton`` at the top of
    ``_init_schema()`` runs on EVERY init, not just on fresh DBs. This
    confirms the migration path actively removes the table from a
    long-lived ``state.db`` that pre-existed H2.
    """
    db = tmp_path / "state.db"
    # Simulate a pre-H2 DB that has the dead table populated.
    raw = sqlite3.connect(str(db))
    try:
        raw.execute(
            "CREATE TABLE tick_singleton (pid INTEGER PRIMARY KEY, started_at TEXT NOT NULL)"
        )
        raw.execute("INSERT INTO tick_singleton VALUES (?, ?)", (1234, "2026-05-13T00:00:00"))
        raw.commit()
    finally:
        raw.close()
    # Sanity: the table really exists before we open State.
    raw = sqlite3.connect(str(db))
    try:
        cnt = raw.execute("SELECT COUNT(*) FROM tick_singleton").fetchone()[0]
        assert cnt == 1
    finally:
        raw.close()
    # State init must DROP it.
    with State(db):
        pass
    raw = sqlite3.connect(str(db))
    try:
        rows = raw.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='tick_singleton'"
        ).fetchall()
    finally:
        raw.close()
    assert rows == [], "tick_singleton must be DROPPED by _init_schema()"


def test_acquire_target_lock_self_cleans_expired_row(tmp_path: Path) -> None:
    db = tmp_path / "state.db"
    with State(db) as s:
        # Seed an expired lock manually.
        past = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
        s.conn.execute(
            "INSERT INTO per_target_lock (issue_number, run_id, role, acquired_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (42, "old-run", "coder", past, past),
        )
        # Acquire should self-clean and succeed.
        ok = s.acquire_target_lock(42, "validator", "new-run", timeout_s=600)
        assert ok is True
        # And the row in the table is the new one.
        rows = s.list_target_locks()
        assert len(rows) == 1
        assert rows[0]["run_id"] == "new-run"


def test_acquire_target_lock_returns_false_when_held(tmp_path: Path) -> None:
    db = tmp_path / "state.db"
    with State(db) as s:
        first = s.acquire_target_lock(7, "coder", "run-A", timeout_s=600)
        assert first is True
        second = s.acquire_target_lock(7, "coder", "run-B", timeout_s=600)
        assert second is False


def test_release_target_lock(tmp_path: Path) -> None:
    db = tmp_path / "state.db"
    with State(db) as s:
        assert s.acquire_target_lock(11, "coder", "run-X", timeout_s=600)
        s.release_target_lock(11, "run-X")
        # Now should be re-acquirable.
        assert s.acquire_target_lock(11, "coder", "run-Y", timeout_s=600)


def test_get_fix_attempts_defaults_to_zero(tmp_path: Path) -> None:
    db = tmp_path / "state.db"
    with State(db) as s:
        assert s.get_fix_attempts(999) == 0


def test_increment_fix_attempts_round_trip(tmp_path: Path) -> None:
    db = tmp_path / "state.db"
    with State(db) as s:
        assert s.increment_fix_attempts(5, last_pr_number=None) == 1
        assert s.increment_fix_attempts(5, last_pr_number=42) == 2
        assert s.get_fix_attempts(5) == 2
        rows = s.list_fix_attempts()
        assert len(rows) == 1
        assert rows[0]["last_pr_number"] == 42


def test_iteration_lifecycle(tmp_path: Path) -> None:
    db = tmp_path / "state.db"
    with State(db) as s:
        i1 = s.iteration_start([1, 2, 3], notes="first")
        i2 = s.iteration_start([4], notes=None)
        assert i2 > i1
        # End i1.
        time.sleep(0.001)
        s.iteration_end(i1, notes="done")
        rows = s.iteration_list()
        assert len(rows) == 2
        first = next(r for r in rows if r["iteration_id"] == i1)
        second = next(r for r in rows if r["iteration_id"] == i2)
        assert first["seed_issues"] == [1, 2, 3]
        assert first["ended_at"] is not None
        assert first["notes"] == "done"
        assert second["seed_issues"] == [4]
        assert second["ended_at"] is None


def test_role_attempts_default_returns_zero_and_none(tmp_path: Path) -> None:
    """Untouched ``(issue_number, role)`` rows return ``(0, None)`` --
    callers treat that as "never attempted"."""
    db = tmp_path / "state.db"
    with State(db) as s:
        count, ts = s.role_attempts(42, "triage")
        assert count == 0
        assert ts is None


def test_increment_role_attempts_upsert_inserts_then_increments(tmp_path: Path) -> None:
    """First call inserts with ``count=1``; subsequent calls increment.

    Tests the UPSERT semantics: ``ON CONFLICT(issue_number, role) DO
    UPDATE SET count = count + 1``.
    """
    db = tmp_path / "state.db"
    with State(db) as s:
        # First call inserts.
        n1 = s.increment_role_attempts(42, "triage")
        assert n1 == 1
        # Second call increments.
        n2 = s.increment_role_attempts(42, "triage")
        assert n2 == 2
        count, ts = s.role_attempts(42, "triage")
        assert count == 2
        assert ts is not None  # last_attempt_at populated
        # Round-trips as ISO8601 UTC.
        parsed = datetime.fromisoformat(ts)
        assert parsed.tzinfo is not None


def test_increment_role_attempts_independent_rows_per_role(tmp_path: Path) -> None:
    """Composite PK on ``(issue_number, role)`` keeps triage / validator
    counters independent for the SAME issue."""
    db = tmp_path / "state.db"
    with State(db) as s:
        s.increment_role_attempts(99, "triage")
        s.increment_role_attempts(99, "triage")
        s.increment_role_attempts(99, "validator")
        assert s.role_attempts(99, "triage")[0] == 2
        assert s.role_attempts(99, "validator")[0] == 1
        assert s.role_attempts(99, "coder")[0] == 0


def test_increment_role_attempts_bumps_timestamp(tmp_path: Path) -> None:
    """Each ``increment_role_attempts`` call MUST refresh
    ``last_attempt_at`` -- recovery sweep case 6 reads that field to
    decide staleness."""
    db = tmp_path / "state.db"
    with State(db) as s:
        s.increment_role_attempts(7, "validator")
        _, ts1 = s.role_attempts(7, "validator")
        # Force a measurable delta.
        time.sleep(0.005)
        s.increment_role_attempts(7, "validator")
        _, ts2 = s.role_attempts(7, "validator")
        assert ts1 is not None and ts2 is not None
        assert ts2 > ts1


def test_label_transitions_record_and_read(tmp_path: Path) -> None:
    """Round-trip: record a transition row, read it back via
    ``get_latest_label_transition``.

    Asserts dict shape ({op, label, role, run_id, transitioned_at}) +
    values. Each call to ``record_label_transition`` writes ONE row that
    mirrors the gh op it follows; ``get_latest_label_transition`` returns
    the most recent row for the issue, regardless of label, so the UI
    can compute "what changed last + how long ago".
    """
    db = tmp_path / "state.db"
    with State(db) as s:
        # No transitions yet -> None.
        assert s.get_latest_label_transition(42) is None

        s.record_label_transition(
            42,
            op="add",
            label="factory:triaging",
            role="triage",
            run_id="01ABC",
        )
        row = s.get_latest_label_transition(42)
        assert row is not None
        assert row["op"] == "add"
        assert row["label"] == "factory:triaging"
        assert row["role"] == "triage"
        assert row["run_id"] == "01ABC"
        assert isinstance(row["transitioned_at"], str)
        # ISO-8601 round-trip.
        parsed = datetime.fromisoformat(row["transitioned_at"])
        assert parsed.tzinfo is not None

        # Second op (the paired remove) -> latest now reflects the
        # second row, not the first.
        time.sleep(0.005)
        s.record_label_transition(
            42,
            op="remove",
            label="factory:triaging",
            role="triage",
            run_id="01ABC",
        )
        row2 = s.get_latest_label_transition(42)
        assert row2 is not None
        assert row2["op"] == "remove"
        assert row2["transitioned_at"] > row["transitioned_at"]


def test_label_transitions_unrelated_issue_does_not_leak(tmp_path: Path) -> None:
    """``get_latest_label_transition`` filters by ``issue_number``."""
    db = tmp_path / "state.db"
    with State(db) as s:
        s.record_label_transition(1, op="add", label="factory:triaging", role="triage", run_id=None)
        s.record_label_transition(2, op="add", label="factory:accepted", role="triage", run_id=None)
        row1 = s.get_latest_label_transition(1)
        row2 = s.get_latest_label_transition(2)
        assert row1 is not None and row2 is not None
        assert row1["label"] == "factory:triaging"
        assert row2["label"] == "factory:accepted"
        # Unrelated issue.
        assert s.get_latest_label_transition(999) is None


def test_label_transitions_unique_constraint_prevents_duplicates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HIGH-1 regression guard (iter-2 review).

    The ``label_transitions`` schema carries a
    ``UNIQUE(issue_number, op, label, transitioned_at)`` constraint so
    a TOCTOU race between the backfill script (which reads
    ``list_label_transitions`` outside a transaction, then INSERTs) and
    a live factory tick cannot write a duplicate row.

    We freeze ``_now_iso`` to a fixed timestamp via monkeypatch so the
    two ``record_label_transition`` calls both attempt to write the
    same key tuple; without the UNIQUE constraint + ``INSERT OR IGNORE``
    in the recorder, the second call would succeed and we'd see TWO
    rows. With the fix, we see exactly ONE.

    Asserting `list_label_transitions(...)` returns exactly one row is
    the load-bearing check; if `INSERT OR IGNORE` ever silently regresses
    to plain `INSERT`, the IntegrityError would still be absorbed by the
    broadened except clause in `record_label_transition`, so the row
    count is the only safe oracle.
    """
    from void_furnace import state as state_mod

    fixed_ts = "2026-05-20T12:00:00.000000+00:00"
    monkeypatch.setattr(state_mod, "_now_iso", lambda: fixed_ts)

    db = tmp_path / "state.db"
    with State(db) as s:
        s.record_label_transition(
            42,
            op="add",
            label="factory:in-progress",
            role="coder",
            run_id="01ABC",
        )
        # Identical args + identical (frozen) timestamp -> duplicate
        # key under the UNIQUE constraint. Must silently no-op.
        s.record_label_transition(
            42,
            op="add",
            label="factory:in-progress",
            role="coder",
            run_id="01ABC",
        )
        rows = s.list_label_transitions(42)
    assert len(rows) == 1, (
        f"UNIQUE(issue_number, op, label, transitioned_at) should make "
        f"a duplicate insert a silent no-op; saw {len(rows)} row(s) "
        f"instead of 1: {rows}"
    )


def test_get_latest_label_transition_table_missing_returns_none(tmp_path: Path) -> None:
    """If the ``label_transitions`` table is dropped (simulating a
    substrate state.db from before the feature shipped), the read MUST
    return ``None`` rather than raise -- the UI degrades gracefully.
    """
    db = tmp_path / "state.db"
    with State(db) as s:
        s.conn.execute("DROP TABLE IF EXISTS label_transitions")
        assert s.get_latest_label_transition(1) is None


def test_delete_expired_target_locks(tmp_path: Path) -> None:
    db = tmp_path / "state.db"
    with State(db) as s:
        past = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
        s.conn.execute(
            "INSERT INTO per_target_lock (issue_number, run_id, role, acquired_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (1, "expired", "coder", past, past),
        )
        # Also a non-expired one.
        future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        s.conn.execute(
            "INSERT INTO per_target_lock (issue_number, run_id, role, acquired_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (2, "live", "coder", future, future),
        )
        deleted = s.delete_expired_target_locks()
        assert deleted == 1
        remaining = s.list_target_locks()
        assert len(remaining) == 1
        assert remaining[0]["issue_number"] == 2


# ---------------------------------------------------------------------------
# R4 (Phase 1.8): escalation_reasons table + helpers
# ---------------------------------------------------------------------------


def test_record_escalation_reason_inserts_row(tmp_path: Path) -> None:
    """Round-trip: a single ``record_escalation_reason`` call writes
    one row with matching ``issue_number`` + ``reason`` + an ISO-8601
    UTC ``recorded_at`` timestamp.
    """
    db = tmp_path / "state.db"
    with State(db) as s:
        # No reasons yet -> empty list.
        assert s.list_escalation_reasons(42) == []

        s.record_escalation_reason(42, "cost_ceiling_2.00usd")
        rows = s.list_escalation_reasons(42)
        assert len(rows) == 1
        row = rows[0]
        assert row["issue_number"] == 42
        assert row["reason"] == "cost_ceiling_2.00usd"
        assert isinstance(row["recorded_at"], str)
        parsed = datetime.fromisoformat(row["recorded_at"])
        assert parsed.tzinfo is not None


def test_record_escalation_reason_allows_multiple_per_issue(tmp_path: Path) -> None:
    """Multiple gate trips on the same issue must each persist as a
    separate row -- the operator wants to see the full trip history
    (cost trip then convergence trip then time trip), not a
    "last-trip-wins" upsert.
    """
    db = tmp_path / "state.db"
    with State(db) as s:
        s.record_escalation_reason(7, "cost_ceiling_2.00usd")
        time.sleep(0.005)  # ensure timestamp ordering is observable
        s.record_escalation_reason(7, "time_ceiling_3600s")
        time.sleep(0.005)
        s.record_escalation_reason(7, "convergence_0.92")

        rows = s.list_escalation_reasons(7)
        assert len(rows) == 3
        # Newest first per docstring + index.
        reasons = [r["reason"] for r in rows]
        assert reasons == [
            "convergence_0.92",
            "time_ceiling_3600s",
            "cost_ceiling_2.00usd",
        ]


def test_list_escalation_reasons_isolates_per_issue(tmp_path: Path) -> None:
    """``list_escalation_reasons(N)`` only returns rows for issue N --
    a different issue's rows must not leak through.
    """
    db = tmp_path / "state.db"
    with State(db) as s:
        s.record_escalation_reason(1, "cost_ceiling_2.00usd")
        s.record_escalation_reason(2, "time_ceiling_3600s")
        s.record_escalation_reason(1, "convergence_0.95")

        rows_1 = s.list_escalation_reasons(1)
        rows_2 = s.list_escalation_reasons(2)
        assert len(rows_1) == 2
        assert len(rows_2) == 1
        assert all(r["issue_number"] == 1 for r in rows_1)
        assert all(r["issue_number"] == 2 for r in rows_2)


def test_escalation_reasons_table_in_schema(tmp_path: Path) -> None:
    """R4 schema regression guard: the ``escalation_reasons`` table must
    appear in ``sqlite_master`` after ``State()`` init. Catches a
    future schema-block edit that accidentally removes the table.
    """
    db = tmp_path / "state.db"
    with State(db):
        pass
    conn = sqlite3.connect(str(db))
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()
        names = {r[0] for r in rows}
    finally:
        conn.close()
    assert "escalation_reasons" in names


def test_record_escalation_reason_does_not_raise_on_sqlite_failure(
    tmp_path: Path,
) -> None:
    """Best-effort contract: a SQLite failure on the INSERT logs a
    WARNING and returns without raising. The orchestrator's gh
    add_label / remove_label calls that immediately follow are the
    load-bearing escalation side effects; the row is observability.

    We simulate a SQLite failure by closing the underlying connection
    before calling ``record_escalation_reason`` -- any cursor op then
    raises ``sqlite3.ProgrammingError("Cannot operate on a closed
    database.")``, which the best-effort wrapper catches via the
    broad ``except Exception``.
    """
    db = tmp_path / "state.db"
    s = State(db)
    try:
        # Close the underlying connection -- subsequent cursor ops will
        # raise. The best-effort wrapper should catch the raise and
        # return normally.
        s.conn.close()
        s.record_escalation_reason(99, "cost_ceiling_2.00usd")  # must not raise
    finally:
        # Re-open just for cleanup of the State wrapper; we cannot
        # double-close so just swallow.
        try:
            s.close()
        except sqlite3.ProgrammingError:
            pass


# ----------------------------------------------------------------------
# Phase M Step M4: iteration_aggregates split-critic columns
# ----------------------------------------------------------------------


def test_fresh_db_has_split_critic_aggregate_columns(tmp_path: Path) -> None:
    """Phase M Step M4: fresh state.db has both ``runs_validator_primary``
    and ``runs_validator_adversarial`` columns on ``iteration_aggregates``.
    The CREATE TABLE IF NOT EXISTS path in _SCHEMA covers the new
    columns; the migration's missing list is empty (no ALTER needed).
    """
    db = tmp_path / "state.db"
    with State(db):
        pass
    conn = sqlite3.connect(str(db))
    try:
        rows = conn.execute("PRAGMA table_info(iteration_aggregates)").fetchall()
    finally:
        conn.close()
    column_names = [r[1] for r in rows]
    assert "runs_validator_primary" in column_names
    assert "runs_validator_adversarial" in column_names
    # Legacy unified counter must STILL be present too.
    assert "runs_validator" in column_names


# ----------------------------------------------------------------------
# Phase M Step M5: iteration.harness_version_id column
# ----------------------------------------------------------------------


def test_fresh_db_has_harness_version_id_column(tmp_path: Path) -> None:
    """Phase M Step M5: ``iteration.harness_version_id`` exists after
    ``State()`` initialization. Stamps the active harness version on
    every ``iteration start`` so Phase N can attribute outcomes back
    to a concrete snapshot.
    """
    db = tmp_path / "state.db"
    with State(db):
        pass
    conn = sqlite3.connect(str(db))
    try:
        rows = conn.execute("PRAGMA table_info(iteration)").fetchall()
    finally:
        conn.close()
    column_names = [r[1] for r in rows]
    assert "harness_version_id" in column_names


def test_harness_version_id_migration_is_idempotent(tmp_path: Path) -> None:
    """Re-opening yields no schema change + no duplicate ALTER errors."""
    db = tmp_path / "state.db"
    with State(db):
        pass
    with State(db):
        pass
    conn = sqlite3.connect(str(db))
    try:
        rows = conn.execute("PRAGMA table_info(iteration)").fetchall()
    finally:
        conn.close()
    column_names = [r[1] for r in rows]
    # Column appears exactly once.
    assert column_names.count("harness_version_id") == 1


def test_iteration_start_persists_harness_version_id(tmp_path: Path) -> None:
    """``iteration_start(..., harness_version_id="v1")`` round-trips
    through SQLite + the iteration_get/list/current accessors.
    """
    db = tmp_path / "state.db"
    with State(db) as state:
        iter_id = state.iteration_start(
            seed_issues=[1],
            notes="m5-round-trip",
            harness_version_id="v1",
        )
        got = state.iteration_get(iter_id)
        assert got is not None
        assert got["harness_version_id"] == "v1"

        rows = state.iteration_list()
        assert rows[-1]["harness_version_id"] == "v1"

        current = state.iteration_current()
        assert current is not None
        assert current["harness_version_id"] == "v1"


def test_iteration_start_omitting_harness_version_id_persists_null(
    tmp_path: Path,
) -> None:
    """Backward compat: callers that pre-date M5 omit the kwarg; the
    column persists NULL rather than erroring.
    """
    db = tmp_path / "state.db"
    with State(db) as state:
        iter_id = state.iteration_start(seed_issues=[2], notes="legacy")
        got = state.iteration_get(iter_id)
        assert got is not None
        assert got["harness_version_id"] is None


# ----------------------------------------------------------------------
# Phase J Step 3: triage_verdicts table + helpers (needs-human triage store)
# ----------------------------------------------------------------------


def test_triage_verdicts_table_in_schema(tmp_path: Path) -> None:
    """J3 schema regression guard: the ``triage_verdicts`` table must
    appear in ``sqlite_master`` after ``State()`` init.
    """
    db = tmp_path / "state.db"
    with State(db):
        pass
    conn = sqlite3.connect(str(db))
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()
        names = {r[0] for r in rows}
    finally:
        conn.close()
    assert "triage_verdicts" in names


def test_record_triage_verdict_round_trips(tmp_path: Path) -> None:
    """A single ``record_triage_verdict`` writes one row whose primitive
    fields round-trip via ``get_triage_verdict`` / ``list_triage_verdicts``,
    with an ISO-8601 UTC ``recorded_at`` timestamp.
    """
    db = tmp_path / "state.db"
    with State(db) as s:
        # No verdict yet.
        assert s.get_triage_verdict(42, "abc1234") is None
        assert s.list_triage_verdicts(42) == []

        s.record_triage_verdict(
            42,
            "abc1234",
            "false_reject",
            0.92,
            "stale 200-line cap rejected a 230-line PR",
            "reseed via proposer",
        )
        row = s.get_triage_verdict(42, "abc1234")
        assert row is not None
        assert row["issue_number"] == 42
        assert row["head_sha"] == "abc1234"
        assert row["bucket"] == "false_reject"
        assert row["confidence"] == 0.92
        assert row["reasoning"] == "stale 200-line cap rejected a 230-line PR"
        assert row["proposed_action"] == "reseed via proposer"
        assert isinstance(row["recorded_at"], str)
        parsed = datetime.fromisoformat(row["recorded_at"])
        assert parsed.tzinfo is not None


def test_get_triage_verdict_returns_most_recent_for_head(tmp_path: Path) -> None:
    """``get_triage_verdict(issue, head)`` returns the NEWEST row matching
    that exact ``(issue, head)`` pair; a re-recorded verdict at the same
    head reads back the latest, and a different head is not matched.
    """
    db = tmp_path / "state.db"
    with State(db) as s:
        s.record_triage_verdict(7, "head1", "genuine", 0.4, "ambiguous", "")
        time.sleep(0.005)  # ensure timestamp ordering is observable
        s.record_triage_verdict(7, "head1", "mis_scope", 0.8, "stale spec", "operator re-scope")
        # A row at a DIFFERENT head must not be matched.
        s.record_triage_verdict(7, "head2", "false_reject", 0.9, "size cap drift", "reseed")

        row = s.get_triage_verdict(7, "head1")
        assert row is not None
        # Newest matching row wins.
        assert row["bucket"] == "mis_scope"
        assert row["confidence"] == 0.8

        # Unknown head -> None (the idempotency check's "not yet triaged").
        assert s.get_triage_verdict(7, "head-never-seen") is None


def test_list_triage_verdicts_newest_first_and_isolated(tmp_path: Path) -> None:
    """``list_triage_verdicts(N)`` returns every row for issue N newest-first
    and never leaks another issue's rows.
    """
    db = tmp_path / "state.db"
    with State(db) as s:
        s.record_triage_verdict(1, "h1", "genuine", 0.3, "first", "")
        time.sleep(0.005)
        s.record_triage_verdict(1, "h2", "false_reject", 0.9, "second", "reseed")
        s.record_triage_verdict(2, "hX", "mis_scope", 0.7, "other issue", "re-scope")

        rows_1 = s.list_triage_verdicts(1)
        rows_2 = s.list_triage_verdicts(2)
        assert len(rows_1) == 2
        assert len(rows_2) == 1
        assert all(r["issue_number"] == 1 for r in rows_1)
        # Newest first.
        assert [r["reasoning"] for r in rows_1] == ["second", "first"]
        assert rows_2[0]["issue_number"] == 2


def test_triage_verdict_readers_graceful_on_missing_table(tmp_path: Path) -> None:
    """When the ``triage_verdicts`` table is missing (pre-J3 substrate
    state.db), ``get_triage_verdict`` -> None and ``list_triage_verdicts``
    -> [] rather than raising ``sqlite3.OperationalError``.
    """
    db = tmp_path / "state.db"
    with State(db) as s:
        s.conn.execute("DROP TABLE IF EXISTS triage_verdicts")
        assert s.get_triage_verdict(5, "sha") is None
        assert s.list_triage_verdicts(5) == []


def test_record_triage_verdict_does_not_raise_on_sqlite_failure(tmp_path: Path) -> None:
    """Best-effort contract: a SQLite failure on the INSERT logs a WARNING
    and returns without raising (mirrors ``record_escalation_reason``). We
    simulate the failure by closing the underlying connection first.
    """
    db = tmp_path / "state.db"
    s = State(db)
    try:
        s.conn.close()
        s.record_triage_verdict(99, "sha", "genuine", 0.0, "x", "")  # must not raise
    finally:
        try:
            s.close()
        except sqlite3.ProgrammingError:
            pass


# --------------------------------------------------------------------- #
# readiness_verdicts (Phase RG Step 3: feasibility-reject intake gate)
# --------------------------------------------------------------------- #


def test_readiness_verdicts_table_in_schema(tmp_path: Path) -> None:
    """RG3 schema regression guard: ``readiness_verdicts`` appears in
    ``sqlite_master`` after ``State()`` init.
    """
    db = tmp_path / "state.db"
    with State(db):
        pass
    conn = sqlite3.connect(str(db))
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()
        names = {r[0] for r in rows}
    finally:
        conn.close()
    assert "readiness_verdicts" in names


def test_record_readiness_verdict_round_trips(tmp_path: Path) -> None:
    """A single ``record_readiness_verdict`` writes one row whose primitive
    fields round-trip via ``get_readiness_verdict``, with an ISO-8601 UTC
    ``recorded_at`` timestamp.
    """
    db = tmp_path / "state.db"
    with State(db) as s:
        # No verdict yet.
        assert s.get_readiness_verdict(42) is None

        s.record_readiness_verdict(
            42,
            "spechash-abc",
            "TRACTABLE",
            1.0,
            "pure, self-contained work inside the coder's envelope",
        )
        row = s.get_readiness_verdict(42)
        assert row is not None
        assert row["issue_number"] == 42
        assert row["spec_hash"] == "spechash-abc"
        assert row["bucket"] == "TRACTABLE"
        assert row["confidence"] == 1.0
        assert row["reasoning"] == "pure, self-contained work inside the coder's envelope"
        assert isinstance(row["recorded_at"], str)
        parsed = datetime.fromisoformat(row["recorded_at"])
        assert parsed.tzinfo is not None


def test_get_readiness_verdict_returns_most_recent(tmp_path: Path) -> None:
    """``get_readiness_verdict(issue)`` returns the NEWEST row for the issue --
    so a re-edited spec (new spec-hash) reads back the latest verdict.
    """
    db = tmp_path / "state.db"
    with State(db) as s:
        s.record_readiness_verdict(7, "hash-v1", "TRACTABLE", 1.0, "first spec")
        time.sleep(0.005)  # ensure timestamp ordering is observable
        s.record_readiness_verdict(7, "hash-v2", "TRACTABLE", 1.0, "re-edited spec")

        row = s.get_readiness_verdict(7)
        assert row is not None
        # Newest row wins (the re-edited spec's hash).
        assert row["spec_hash"] == "hash-v2"
        assert row["reasoning"] == "re-edited spec"

        # Another issue is isolated.
        assert s.get_readiness_verdict(999) is None


def test_readiness_verdict_reader_graceful_on_missing_table(tmp_path: Path) -> None:
    """When ``readiness_verdicts`` is missing (pre-RG3 substrate state.db),
    ``get_readiness_verdict`` returns None rather than raising
    ``sqlite3.OperationalError``.
    """
    db = tmp_path / "state.db"
    with State(db) as s:
        s.conn.execute("DROP TABLE IF EXISTS readiness_verdicts")
        assert s.get_readiness_verdict(5) is None


def test_readiness_verdicts_migration_adds_table_to_preexisting_db(tmp_path: Path) -> None:
    """Additive migration: a pre-RG3 state.db WITHOUT ``readiness_verdicts``
    gets the table added on the next ``State()`` open.

    Mirrors the triage_verdicts migration mechanism: the
    ``CREATE TABLE IF NOT EXISTS`` in ``_SCHEMA`` re-runs on every init, so a
    long-lived state.db that pre-dates the table (simulated here by DROPping
    it) has it re-created on reopen -- no data loss, idempotent.
    """
    db = tmp_path / "state.db"
    # First open: table exists; write a row into another long-lived table.
    with State(db) as s:
        s.record_label_transition(1, op="add", label="factory:accepted", role="triage", run_id=None)
    # Simulate a pre-RG3 db: drop the readiness_verdicts table out of band.
    conn = sqlite3.connect(str(db))
    try:
        conn.execute("DROP TABLE IF EXISTS readiness_verdicts")
        conn.commit()
        names = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert "readiness_verdicts" not in names, "precondition: table dropped"
    finally:
        conn.close()
    # Reopen via State(): the additive CREATE TABLE IF NOT EXISTS re-adds it.
    with State(db) as s:
        assert s.get_readiness_verdict(1) is None  # table present, no rows -> None (not a raise)
        s.record_readiness_verdict(1, "h", "TRACTABLE", 1.0, "ok")
        row = s.get_readiness_verdict(1)
        assert row is not None and row["bucket"] == "TRACTABLE"
    # The pre-existing label_transitions row survived the migration.
    conn = sqlite3.connect(str(db))
    try:
        conn.row_factory = sqlite3.Row
        lt = conn.execute(
            "SELECT COUNT(*) AS n FROM label_transitions WHERE issue_number = 1"
        ).fetchone()
        assert lt["n"] == 1
    finally:
        conn.close()


def test_record_readiness_verdict_does_not_raise_on_sqlite_failure(tmp_path: Path) -> None:
    """Best-effort contract: a SQLite failure on the INSERT logs a WARNING and
    returns without raising (mirrors ``record_triage_verdict``). Simulated by
    closing the underlying connection first.
    """
    db = tmp_path / "state.db"
    s = State(db)
    try:
        s.conn.close()
        s.record_readiness_verdict(99, "h", "TRACTABLE", 1.0, "x")  # must not raise
    finally:
        try:
            s.close()
        except sqlite3.ProgrammingError:
            pass


# --------------------------------------------------------------------- #
# readiness_enrichments (Phase RG Step 4: automated spec-enrichment marker)
#
# Deploy-resilience parity with readiness_verdicts: round-trip + most-recent
# ordering, graceful-degradation on a pre-RG4 db missing the table, additive
# migration onto a pre-existing db without data loss, and best-effort recording
# that does not raise on a failed connection.
# --------------------------------------------------------------------- #


def test_record_readiness_enrichment_round_trips(tmp_path: Path) -> None:
    """A single ``record_readiness_enrichment`` writes one row whose primitive
    fields round-trip via ``get_readiness_enrichment``, with an ISO-8601 UTC
    ``recorded_at`` timestamp.
    """
    db = tmp_path / "state.db"
    with State(db) as s:
        assert s.get_readiness_enrichment(42) is None  # nothing yet
        s.record_readiness_enrichment(42, "spechash-abc", "Annotate everything (strict mypy).")
        row = s.get_readiness_enrichment(42)
        assert row is not None
        assert row["issue_number"] == 42
        assert row["spec_hash"] == "spechash-abc"
        assert row["enrichment"] == "Annotate everything (strict mypy)."
        assert isinstance(row["recorded_at"], str)
        assert datetime.fromisoformat(row["recorded_at"]).tzinfo is not None


def test_get_readiness_enrichment_returns_most_recent(tmp_path: Path) -> None:
    """``get_readiness_enrichment(issue)`` returns the NEWEST row for the issue
    and isolates other issues.
    """
    db = tmp_path / "state.db"
    with State(db) as s:
        s.record_readiness_enrichment(7, "hash-v1", "first enrichment")
        time.sleep(0.005)  # ensure timestamp ordering is observable
        s.record_readiness_enrichment(7, "hash-v2", "second enrichment")
        row = s.get_readiness_enrichment(7)
        assert row is not None
        assert row["spec_hash"] == "hash-v2"
        assert row["enrichment"] == "second enrichment"
        assert s.get_readiness_enrichment(999) is None  # another issue is isolated


def test_readiness_enrichment_reader_graceful_on_missing_table(tmp_path: Path) -> None:
    """When ``readiness_enrichments`` is missing (pre-RG4 substrate state.db),
    ``get_readiness_enrichment`` returns None rather than raising
    ``sqlite3.OperationalError``.
    """
    db = tmp_path / "state.db"
    with State(db) as s:
        s.conn.execute("DROP TABLE IF EXISTS readiness_enrichments")
        assert s.get_readiness_enrichment(5) is None


def test_readiness_enrichments_migration_adds_table_to_preexisting_db(tmp_path: Path) -> None:
    """Additive migration: a pre-RG4 state.db WITHOUT ``readiness_enrichments``
    gets the table re-added on the next ``State()`` open, without losing other
    data (the ``CREATE TABLE IF NOT EXISTS`` in ``_SCHEMA`` re-runs on init).
    """
    db = tmp_path / "state.db"
    with State(db) as s:
        s.record_label_transition(1, op="add", label="factory:accepted", role="triage", run_id=None)
    # Simulate a pre-RG4 db: drop the readiness_enrichments table out of band.
    conn = sqlite3.connect(str(db))
    try:
        conn.execute("DROP TABLE IF EXISTS readiness_enrichments")
        conn.commit()
        names = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert "readiness_enrichments" not in names, "precondition: table dropped"
    finally:
        conn.close()
    # Reopen via State(): the additive CREATE TABLE IF NOT EXISTS re-adds it.
    with State(db) as s:
        assert s.get_readiness_enrichment(1) is None  # table present, no rows -> None
        s.record_readiness_enrichment(1, "h", "clause")
        row = s.get_readiness_enrichment(1)
        assert row is not None and row["enrichment"] == "clause"
    # The pre-existing label_transitions row survived the migration.
    conn = sqlite3.connect(str(db))
    try:
        conn.row_factory = sqlite3.Row
        lt = conn.execute(
            "SELECT COUNT(*) AS n FROM label_transitions WHERE issue_number = 1"
        ).fetchone()
        assert lt["n"] == 1
    finally:
        conn.close()


def test_record_readiness_enrichment_does_not_raise_on_sqlite_failure(tmp_path: Path) -> None:
    """Best-effort contract: a SQLite failure on the INSERT logs a WARNING and
    returns without raising. Simulated by closing the underlying connection.
    """
    db = tmp_path / "state.db"
    s = State(db)
    try:
        s.conn.close()
        s.record_readiness_enrichment(99, "h", "clause")  # must not raise
    finally:
        try:
            s.close()
        except sqlite3.ProgrammingError:
            pass


# --------------------------------------------------------------------- #
# readiness_enrichment_attempts (Phase RG Step 4, iter 2: edit-retry cap)
#
# The per-(issue, spec_hash) attempt counter that bounds the enrichment
# edit-retry loop. Same deploy-resilience parity as readiness_verdicts.
# --------------------------------------------------------------------- #


def test_readiness_enrichment_attempts_increment_and_round_trip(tmp_path: Path) -> None:
    """``increment_readiness_enrichment_attempts`` UPSERTs a per-(issue, spec)
    counter that ``get_readiness_enrichment_attempts`` reads back; distinct
    spec-hashes and issues are isolated.
    """
    db = tmp_path / "state.db"
    with State(db) as s:
        assert s.get_readiness_enrichment_attempts(3, "h1") == 0  # nothing yet
        assert s.increment_readiness_enrichment_attempts(3, "h1") == 1
        assert s.increment_readiness_enrichment_attempts(3, "h1") == 2
        assert s.get_readiness_enrichment_attempts(3, "h1") == 2
        # A different spec-hash for the same issue is a fresh budget.
        assert s.get_readiness_enrichment_attempts(3, "h2") == 0
        assert s.increment_readiness_enrichment_attempts(3, "h2") == 1
        # A different issue is isolated.
        assert s.get_readiness_enrichment_attempts(4, "h1") == 0


def test_readiness_enrichment_attempts_reader_graceful_on_missing_table(tmp_path: Path) -> None:
    """When ``readiness_enrichment_attempts`` is missing (pre-iter-2 state.db),
    ``get_readiness_enrichment_attempts`` returns 0 rather than raising.
    """
    db = tmp_path / "state.db"
    with State(db) as s:
        s.conn.execute("DROP TABLE IF EXISTS readiness_enrichment_attempts")
        assert s.get_readiness_enrichment_attempts(5, "h") == 0


def test_readiness_enrichment_attempts_migration_adds_table_to_preexisting_db(
    tmp_path: Path,
) -> None:
    """Additive migration: a pre-iter-2 state.db WITHOUT
    ``readiness_enrichment_attempts`` gets the table re-added on the next
    ``State()`` open without losing other data.
    """
    db = tmp_path / "state.db"
    with State(db) as s:
        s.record_label_transition(1, op="add", label="factory:accepted", role="triage", run_id=None)
    conn = sqlite3.connect(str(db))
    try:
        conn.execute("DROP TABLE IF EXISTS readiness_enrichment_attempts")
        conn.commit()
        names = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert "readiness_enrichment_attempts" not in names, "precondition: table dropped"
    finally:
        conn.close()
    with State(db) as s:
        assert s.get_readiness_enrichment_attempts(1, "h") == 0  # table present, no rows
        assert s.increment_readiness_enrichment_attempts(1, "h") == 1
    conn = sqlite3.connect(str(db))
    try:
        conn.row_factory = sqlite3.Row
        lt = conn.execute(
            "SELECT COUNT(*) AS n FROM label_transitions WHERE issue_number = 1"
        ).fetchone()
        assert lt["n"] == 1
    finally:
        conn.close()


def test_increment_readiness_enrichment_attempts_does_not_raise_on_sqlite_failure(
    tmp_path: Path,
) -> None:
    """Best-effort contract: a SQLite failure on the UPSERT logs a WARNING and
    returns (a count) without raising -- the gate must never crash the tick.
    """
    db = tmp_path / "state.db"
    s = State(db)
    try:
        s.conn.close()
        s.increment_readiness_enrichment_attempts(99, "h")  # must not raise
    finally:
        try:
            s.close()
        except sqlite3.ProgrammingError:
            pass


# --------------------------------------------------------------------- #
# ui_verdicts (Phase OMR Step 10)
# --------------------------------------------------------------------- #


def test_record_and_get_ui_verdict(tmp_path: Path) -> None:
    """Round-trip: record a ui_verdict row, read it back via get_ui_verdict."""
    db = tmp_path / "state.db"
    with State(db) as s:
        s.record_ui_verdict(
            issue_number=10,
            head_sha="sha10",
            layout_ok=True,
            usability_score=0.8,
            issues=["button X cut off"],
            reasoning="looks mostly fine",
            confidence=0.9,
        )
        row = s.get_ui_verdict(10, "sha10")
        assert row is not None
        assert row["issue_number"] == 10
        assert row["head_sha"] == "sha10"
        assert row["layout_ok"] is True
        assert abs(row["usability_score"] - 0.8) < 1e-9
        assert row["issues"] == ["button X cut off"]
        assert row["reasoning"] == "looks mostly fine"
        assert abs(row["confidence"] - 0.9) < 1e-9
        assert "recorded_at" in row


def test_get_ui_verdict_none_on_missing_table(tmp_path: Path) -> None:
    """Pre-OMR10 DB (no ui_verdicts table) returns None gracefully."""
    db = tmp_path / "state.db"
    with State(db) as s:
        s.conn.execute("DROP TABLE IF EXISTS ui_verdicts")
        assert s.get_ui_verdict(5, "sha") is None
        assert s.list_ui_verdicts(5) == []


def test_list_ui_verdicts_empty(tmp_path: Path) -> None:
    """Returns [] when no ui_verdicts rows exist."""
    db = tmp_path / "state.db"
    with State(db) as s:
        assert s.list_ui_verdicts(999) == []


def test_ui_verdict_idempotency_same_head(tmp_path: Path) -> None:
    """Two records at the same head: get_ui_verdict returns the latest row."""
    db = tmp_path / "state.db"
    with State(db) as s:
        s.record_ui_verdict(
            issue_number=20,
            head_sha="same-sha",
            layout_ok=False,
            usability_score=0.1,
            issues=["broken"],
            reasoning="first",
            confidence=0.5,
        )
        time.sleep(0.005)
        s.record_ui_verdict(
            issue_number=20,
            head_sha="same-sha",
            layout_ok=True,
            usability_score=0.9,
            issues=[],
            reasoning="second (now it's fixed)",
            confidence=0.95,
        )
        row = s.get_ui_verdict(20, "same-sha")
        assert row is not None
        # latest row wins (ORDER BY recorded_at DESC, id DESC)
        assert row["layout_ok"] is True
        assert abs(row["confidence"] - 0.95) < 1e-9
        # list returns both rows newest-first
        rows = s.list_ui_verdicts(20)
        assert len(rows) == 2
        assert rows[0]["reasoning"] == "second (now it's fixed)"


def test_ui_verdict_layout_ok_false_round_trips(tmp_path: Path) -> None:
    """layout_ok=False is stored as INTEGER 0 and read back as Python False."""
    db = tmp_path / "state.db"
    with State(db) as s:
        s.record_ui_verdict(
            issue_number=30,
            head_sha="sha30",
            layout_ok=False,
            usability_score=0.0,
            issues=[],
            reasoning="blank page",
            confidence=0.0,
        )
        row = s.get_ui_verdict(30, "sha30")
        assert row is not None
        assert row["layout_ok"] is False


def test_ui_verdict_issues_json_round_trip(tmp_path: Path) -> None:
    """issues list with multiple items round-trips correctly."""
    db = tmp_path / "state.db"
    issues = ["no display", "equals key missing", "layout overflows"]
    with State(db) as s:
        s.record_ui_verdict(
            issue_number=40,
            head_sha="sha40",
            layout_ok=False,
            usability_score=0.3,
            issues=issues,
            reasoning="many problems",
            confidence=0.8,
        )
        row = s.get_ui_verdict(40, "sha40")
        assert row is not None
        assert row["issues"] == issues


def test_record_ui_verdict_does_not_raise_on_sqlite_failure(tmp_path: Path) -> None:
    """Best-effort contract: a SQLite failure logs a WARNING and does not raise."""
    db = tmp_path / "state.db"
    s = State(db)
    try:
        s.conn.close()
        # Must not raise even though the connection is closed.
        s.record_ui_verdict(99, "sha", False, 0.0, [], "x", 0.0)
    finally:
        try:
            s.close()
        except sqlite3.ProgrammingError:
            pass


# --------------------------------------------------------------------- #
# governance_verdicts (Phase OMR Step 11)
# --------------------------------------------------------------------- #


def test_record_and_get_governance_verdict(tmp_path: Path) -> None:
    """Round-trip: record a governance_verdict row, read it back via get_governance_verdict."""
    db = tmp_path / "state.db"
    with State(db) as s:
        s.record_governance_verdict(
            issue_number=10,
            head_sha="sha10",
            compliant=True,
            violations=[],
            reasoning="no violations found",
            confidence=0.9,
        )
        row = s.get_governance_verdict(10, "sha10")
        assert row is not None
        assert row["issue_number"] == 10
        assert row["head_sha"] == "sha10"
        assert row["compliant"] is True
        assert row["violations"] == []
        assert row["reasoning"] == "no violations found"
        assert abs(row["confidence"] - 0.9) < 1e-9


def test_get_governance_verdict_none_on_missing_table(tmp_path: Path) -> None:
    """Pre-OMR11 DB (no governance_verdicts table) returns None gracefully."""
    db = tmp_path / "state.db"
    with State(db) as s:
        s.conn.execute("DROP TABLE IF EXISTS governance_verdicts")
        assert s.get_governance_verdict(5, "sha") is None
        assert s.list_governance_verdicts(5) == []


def test_list_governance_verdicts_empty(tmp_path: Path) -> None:
    """Returns [] when no governance_verdicts rows exist."""
    db = tmp_path / "state.db"
    with State(db) as s:
        assert s.list_governance_verdicts(999) == []


def test_governance_verdict_compliant_false_round_trips(tmp_path: Path) -> None:
    """compliant=False is stored as INTEGER 0 and read back as Python False."""
    db = tmp_path / "state.db"
    with State(db) as s:
        s.record_governance_verdict(
            issue_number=30,
            head_sha="sha30",
            compliant=False,
            violations=["touches MISSION.md"],
            reasoning="protected file touched",
            confidence=0.95,
        )
        row = s.get_governance_verdict(30, "sha30")
        assert row is not None
        assert row["compliant"] is False


def test_governance_verdict_violations_json_round_trip(tmp_path: Path) -> None:
    """violations list with multiple items round-trips correctly."""
    db = tmp_path / "state.db"
    violations = ["modifies FACTORY_RULES.md", "adds out-of-scope feature", "touches .github/"]
    with State(db) as s:
        s.record_governance_verdict(
            issue_number=40,
            head_sha="sha40",
            compliant=False,
            violations=violations,
            reasoning="multiple violations",
            confidence=0.85,
        )
        row = s.get_governance_verdict(40, "sha40")
        assert row is not None
        assert row["violations"] == violations


def test_governance_verdict_idempotency_same_head(tmp_path: Path) -> None:
    """Two records at the same head: get_governance_verdict returns the latest row."""
    db = tmp_path / "state.db"
    with State(db) as s:
        s.record_governance_verdict(
            issue_number=20,
            head_sha="same-sha",
            compliant=True,
            violations=[],
            reasoning="first assessment",
            confidence=0.8,
        )
        time.sleep(0.005)
        s.record_governance_verdict(
            issue_number=20,
            head_sha="same-sha",
            compliant=False,
            violations=["touches CLAUDE.md"],
            reasoning="second assessment -- now it's a violation",
            confidence=0.95,
        )
        row = s.get_governance_verdict(20, "same-sha")
        assert row is not None
        # latest row wins (ORDER BY recorded_at DESC, id DESC)
        assert row["compliant"] is False
        assert abs(row["confidence"] - 0.95) < 1e-9
        # list returns both rows newest-first
        rows = s.list_governance_verdicts(20)
        assert len(rows) == 2
        assert rows[0]["reasoning"] == "second assessment -- now it's a violation"


def test_record_governance_verdict_does_not_raise_on_sqlite_failure(tmp_path: Path) -> None:
    """Best-effort contract: a SQLite failure logs a WARNING and does not raise."""
    db = tmp_path / "state.db"
    s = State(db)
    try:
        s.conn.close()
        # Must not raise even though the connection is closed.
        s.record_governance_verdict(99, "sha", False, [], "x", 0.0)
    finally:
        try:
            s.close()
        except sqlite3.ProgrammingError:
            pass
