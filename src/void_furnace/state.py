"""SQLite state store for void_furnace.

Schema lives in `_SCHEMA`. All mutations use `BEGIN IMMEDIATE`. Timestamps
are ISO8601 UTC (`datetime.now(timezone.utc).isoformat()`).

The `acquire_target_lock` method is *self-cleaning*: in the same IMMEDIATE
transaction it deletes any expired row for the issue, then inserts a new
one. No separate janitor needed.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import TracebackType
from typing import Any, Literal

logger = logging.getLogger(__name__)

# Migration discipline:
#
# `DROP TABLE IF EXISTS tick_singleton` runs UNCONDITIONALLY at every
# `_init_schema()` invocation. The table was dead schema (the lockfile
# is the sole tick-overlap guard); H2 actively removes it from any
# long-lived `state.db` while remaining a no-op on fresh DBs. SQLite has
# no `ALTER TABLE ... DROP`, so `DROP IF EXISTS` is the correct
# mechanism. Do NOT wrap this in any conditional check.
#
# V2 Phase A Step 2: the `iteration` table grows 4 new columns
# (factory_version, target_version, governance_sha, parent_iteration_id).
# Because pre-existing substrate state.db files already carry iteration
# rows under the old shape, the additive columns are NOT created via
# `_SCHEMA` (that only fires on fresh databases). Instead `_migrate_*`
# helpers below run `PRAGMA table_info(iteration)` then `ALTER TABLE`
# for each missing column. Existing rows get NULL in the new columns.
# See `review-dev-gauntlet` § "CREATE TABLE without migration".
_SCHEMA = """
DROP TABLE IF EXISTS tick_singleton;

CREATE TABLE IF NOT EXISTS per_target_lock (
    issue_number INTEGER PRIMARY KEY,
    run_id TEXT NOT NULL,
    role TEXT NOT NULL,
    acquired_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

-- Phase N Step N2: serializing primitive that guards the autoresearch
-- loop. SEPARATE from the per-tick lockfile (KDD-9) -- this guards a
-- different shared resource (the operator-spawned autoresearch CLI vs.
-- overlapping factory ticks). Single-row mutex: at most one row at any
-- time. When held, the factory tick skips cleanly with
-- decision="autoresearch-held" (see orchestrator._tick_inner). No TTL
-- at v1; the autoresearch loop's try/finally releases on exit. A
-- stale lock from a crashed CLI is cleared via the
-- autoresearch-pause / autoresearch-resume operator dance (N8/N9).
CREATE TABLE IF NOT EXISTS autoresearch_lock (
    holder TEXT NOT NULL,
    acquired_at TEXT NOT NULL
);

-- Phase N Step N3: autoresearch cycle lifecycle tracker. Each
-- operator-triggered `autoresearch-propose` cycle inserts one row
-- via `cost_attribution.start()` (status='active', ended_at=NULL); on
-- cycle exit `cost_attribution.end()` finalizes the row with
-- ended_at + status (one of 'completed' / 'rejected' / 'failed') +
-- total_usd. The id is threaded into cost ledger rows via the
-- `autoresearch_iteration_id` field on `CostLedger.record()` so the
-- daily-budget gate (N5) can sum 24h spend across cycles. INTEGER
-- PRIMARY KEY auto-increments per SQLite's ROWID semantics.
CREATE TABLE IF NOT EXISTS autoresearch_iteration (
    id INTEGER PRIMARY KEY,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    status TEXT NOT NULL,
    total_usd REAL NOT NULL DEFAULT 0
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
    parent_iteration_id INTEGER REFERENCES iteration(iteration_id),
    harness_version_id TEXT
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
    runs_validator_primary INTEGER NOT NULL DEFAULT 0,
    runs_validator_adversarial INTEGER NOT NULL DEFAULT 0,
    coder_fix_retries_consumed INTEGER NOT NULL DEFAULT 0,
    role_attempt_dlq_hits INTEGER NOT NULL DEFAULT 0,
    wall_clock_s REAL NOT NULL DEFAULT 0.0,
    unkillable_subprocesses INTEGER NOT NULL DEFAULT 0,
    tick_count INTEGER NOT NULL DEFAULT 0,
    noop_tick_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS iteration_score (
    iteration_id INTEGER PRIMARY KEY REFERENCES iteration(iteration_id),
    computed_at TEXT NOT NULL,
    provisional INTEGER NOT NULL,
    gates_passed INTEGER NOT NULL,
    gate_failures TEXT NOT NULL,
    hi_compliance_ratio REAL,
    hi_breakdown TEXT,
    diagnostics TEXT NOT NULL,
    notes TEXT
);

CREATE INDEX IF NOT EXISTS idx_iteration_aggregates_computed_at
    ON iteration_aggregates(computed_at);

CREATE TABLE IF NOT EXISTS label_transitions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    issue_number INTEGER NOT NULL,
    op TEXT NOT NULL CHECK(op IN ('add', 'remove')),
    label TEXT NOT NULL,
    role TEXT,
    run_id TEXT,
    transitioned_at TEXT NOT NULL,
    UNIQUE(issue_number, op, label, transitioned_at)
);

CREATE INDEX IF NOT EXISTS idx_label_transitions_issue
    ON label_transitions(issue_number, transitioned_at DESC);

-- Composite index for flow_state's GROUP BY (issue_number, label)
-- WHERE op='add' query + the backfill idempotency check. The plain
-- `idx_label_transitions_issue` index above does NOT cover the
-- `op` + `label` filter so the planner falls back to a full scan
-- on those queries without this second index.
CREATE INDEX IF NOT EXISTS idx_label_transitions_issue_op_label
    ON label_transitions(issue_number, op, label, transitioned_at DESC);

-- R4 (Phase 1.8) -- per-issue escalation reasons.
--
-- The orchestrator's fix-pr ceiling check writes one row here every
-- time a gate fires (cost / time / convergence). Recording a separate
-- row per trip rather than upserting one row per issue is intentional:
-- the operator sometimes wants to see whether an issue burned its cost
-- ceiling AND then its convergence ceiling (two flavours of "stuck")
-- vs. tripping the same gate twice. Retros + the forensics CLI read
-- these rows to attribute escalations to a specific gate rather than
-- guessing from the label-transition record alone.
CREATE TABLE IF NOT EXISTS escalation_reasons (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    issue_number INTEGER NOT NULL,
    reason TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_escalation_reasons_issue
    ON escalation_reasons (issue_number, recorded_at DESC);

-- Phase J Step 3 -- the needs-human triage judge verdict store.
--
-- One row per (issue, head SHA) classification the J3 sweep persists. The
-- (issue_number, head_sha) pair is the idempotency key: the sweep skips
-- the expensive classify() call when a row already exists for the issue at
-- the PR's CURRENT head SHA, and re-triages only when the head advances
-- (a new fix-PR push). Multiple rows per issue are intentional -- a stuck
-- issue that escalates, gets a fix-PR, and re-escalates yields one row per
-- distinct head, so the verdict history shows how the classification
-- shifted as the PR evolved. Routing (J4/J5) reads the latest verdict; this
-- store is classify+persist only.
CREATE TABLE IF NOT EXISTS triage_verdicts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    issue_number INTEGER NOT NULL,
    head_sha TEXT NOT NULL,
    bucket TEXT NOT NULL,
    confidence REAL NOT NULL,
    reasoning TEXT NOT NULL,
    proposed_action TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_triage_verdicts_issue
    ON triage_verdicts (issue_number, recorded_at DESC);

-- ui_verdicts (Phase OMR Step 10) -- VL UI-judge store
--
-- Records the result of judging the built calculator UI screenshot
-- against MISSION. The (issue_number, head_sha) pair is the
-- idempotency key: the sweep checks this before the expensive
-- launch+capture+classify call. Multiple rows per issue are
-- intentional (one per PR head advance). issues is stored as a JSON
-- array string (json.dumps). layout_ok is stored as 0/1 (SQLite
-- boolean -- no native BOOLEAN type).
--
-- IMPORTANT: state.py must NOT import from void_furnace.judges (import
-- cycle). The methods below accept PRIMITIVE fields only.
CREATE TABLE IF NOT EXISTS ui_verdicts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    issue_number INTEGER NOT NULL,
    head_sha TEXT NOT NULL,
    layout_ok INTEGER NOT NULL,
    usability_score REAL NOT NULL,
    issues TEXT NOT NULL,
    reasoning TEXT NOT NULL,
    confidence REAL NOT NULL,
    recorded_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ui_verdicts_issue
    ON ui_verdicts (issue_number, recorded_at DESC);

-- governance_verdicts (Phase OMR Step 11) -- governance-compliance judge store
--
-- Records the result of judging a merged PR diff against the governance
-- docs (FACTORY_RULES.md, MISSION.md, protected-files allowlist).
-- The (issue_number, head_sha) pair is the idempotency key: the sweep
-- checks this before the expensive classify call. Multiple rows per issue
-- are intentional (one per PR head advance). violations is stored as a
-- JSON array string (json.dumps). compliant is stored as 0/1 (SQLite
-- boolean -- no native BOOLEAN type).
--
-- IMPORTANT: state.py must NOT import from void_furnace.judges (import
-- cycle). The methods below accept PRIMITIVE fields only.
CREATE TABLE IF NOT EXISTS governance_verdicts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    issue_number INTEGER NOT NULL,
    head_sha TEXT NOT NULL,
    compliant INTEGER NOT NULL,      -- 0/1
    violations TEXT NOT NULL,        -- JSON array
    reasoning TEXT NOT NULL,
    confidence REAL NOT NULL,
    recorded_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_governance_verdicts_issue
    ON governance_verdicts (issue_number, recorded_at DESC);

-- readiness_verdicts (Phase RG Step 3) -- the feasibility-reject intake gate.
--
-- One row per (issue, spec_hash) classification the readiness gate persists.
-- The (issue_number, spec_hash) pair is the idempotency key: the picker skips
-- the gate (dispatches the coder instead) once a TRACTABLE verdict exists for
-- the issue's CURRENT spec-hash, and re-judges only when the spec text changes
-- (a re-edited issue yields a new spec_hash -> a new gate run). Multiple rows
-- per issue are intentional -- a re-edited spec yields one row per distinct
-- hash, so the verdict history shows how the classification shifted as the
-- spec evolved.
--
-- Escalated verdicts (INTRACTABLE / BLOCKED / ENRICHABLE) are NOT recorded
-- here: the gate swaps the issue out of factory:accepted for those, so the
-- label swap -- not a DB row -- is their idempotency mechanism (a recorded
-- verdict on an accepted issue would tell the picker to dispatch the coder on
-- work the gate deemed infeasible). Only TRACTABLE, which leaves the issue
-- accepted, records a row.
--
-- IMPORTANT: state.py must NOT import from void_furnace.readiness (keeps the
-- gate one-directional: gate -> state, never state -> gate). The methods below
-- accept PRIMITIVE fields only.
CREATE TABLE IF NOT EXISTS readiness_verdicts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    issue_number INTEGER NOT NULL,
    spec_hash TEXT NOT NULL,
    bucket TEXT NOT NULL,
    confidence REAL NOT NULL,
    reasoning TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_readiness_verdicts_issue
    ON readiness_verdicts (issue_number, recorded_at DESC);

-- readiness_enrichments (Phase RG Step 4) -- the automated spec-enrichment
-- loop-prevention marker. One row per issue the readiness gate has enriched
-- (appended the deterministic strict-mypy annotation clause to its body).
--
-- The gate checks this BEFORE enriching: an issue that was ALREADY enriched
-- once and is STILL ENRICHABLE escalates to factory:needs-human instead of
-- re-enriching. In the convergent case a single enrichment flips the re-judged
-- spec to TRACTABLE, so this marker is only consulted on the pathological path
-- where enrichment does not change the classification -- there it breaks the
-- infinite edit loop. Keyed by issue_number (a per-issue "enriched once" fact);
-- spec_hash records the PRE-enrichment spec so forensics can see what triggered
-- it. Multiple rows per issue are possible only across DB resets.
--
-- IMPORTANT: like readiness_verdicts, state.py must NOT import from
-- void_furnace.readiness. The methods below accept PRIMITIVE fields only.
CREATE TABLE IF NOT EXISTS readiness_enrichments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    issue_number INTEGER NOT NULL,
    spec_hash TEXT NOT NULL,
    enrichment TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_readiness_enrichments_issue
    ON readiness_enrichments (issue_number, recorded_at DESC);

-- readiness_enrichment_attempts (Phase RG Step 4, iter 2) -- the per-(issue,
-- spec_hash) enrichment ATTEMPT counter that bounds the edit-retry loop.
--
-- Distinct from readiness_enrichments (recorded ONLY on a SUCCESSFUL body edit;
-- the issue-keyed loop guard). This counts EVERY enrichment attempt -- including
-- ticks whose gh.edit_issue_body raised -- so a PERSISTENT edit failure escalates
-- to factory:needs-human after a small cap instead of retrying forever (the
-- validator-#188-class livelock). Keyed by (issue_number, spec_hash): a failed
-- edit leaves the body (hence spec_hash) unchanged so retries accumulate on one
-- key, while a successful edit changes the body (new spec_hash) and the issue
-- either converges (re-judged TRACTABLE) or trips the success-marker loop guard.
-- Mirrors role_attempts' composite-key UPSERT shape.
--
-- IMPORTANT: like readiness_verdicts / readiness_enrichments, state.py must NOT
-- import from void_furnace.readiness. The methods below accept PRIMITIVE fields.
CREATE TABLE IF NOT EXISTS readiness_enrichment_attempts (
    issue_number INTEGER NOT NULL,
    spec_hash TEXT NOT NULL,
    count INTEGER NOT NULL,
    last_attempt_at TEXT NOT NULL,
    PRIMARY KEY (issue_number, spec_hash)
);
"""

# Columns the V2 Phase A Step 2 migration adds to a pre-existing
# `iteration` table. Tuples are `(column_name, sql_type_clause)`. Keep
# in sync with the `_SCHEMA` block above; the schema block has the
# canonical types for fresh databases.
#
# Phase M Step M5 appends `harness_version_id TEXT` -- additive ALTER
# follows the same race-tolerant pattern as the V2 Phase A columns. A
# pre-Phase-M state.db with iterations 1+2 will surface NULL on read
# (M6's backfill writes "v0" into those rows).
_ITERATION_MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("factory_version", "TEXT"),
    ("target_version", "TEXT"),
    ("governance_sha", "TEXT"),
    ("parent_iteration_id", "INTEGER REFERENCES iteration(iteration_id)"),
    ("harness_version_id", "TEXT"),
)

# Phase M Step M4: split-critic per-slot counters on
# ``iteration_aggregates``. Same additive-ALTER pattern as
# ``_ITERATION_MIGRATION_COLUMNS`` above -- a pre-Phase-M state.db has
# the unified ``runs_validator`` column but neither of the new
# per-slot columns; ALTER TABLE adds them in-place with DEFAULT 0.
_ITERATION_AGGREGATES_MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("runs_validator_primary", "INTEGER NOT NULL DEFAULT 0"),
    ("runs_validator_adversarial", "INTEGER NOT NULL DEFAULT 0"),
)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


class State:
    """SQLite wrapper. Open per-process; close via .close() or context manager."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(db_path), isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        # Default sqlite3 busy_timeout is 0 -- concurrent BEGIN IMMEDIATE
        # against the same DB raises "database is locked" immediately.
        # On substrate the orchestrator + recovery sweep + CLI invocations
        # share state.db; 5s is plenty for the longest legitimate write
        # transaction (migration: 4 ALTERs; tick: a few UPSERTs).
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.executescript(_SCHEMA)
        # V2 Phase A Step 2 additive migration: on long-lived state.db
        # files the `iteration` table pre-dates the 4 new columns; the
        # `CREATE TABLE IF NOT EXISTS` above is a no-op there. Add any
        # missing columns via `ALTER TABLE`. Existing rows get NULL in
        # the new columns; the index + the two new tables are handled
        # by the CREATE ... IF NOT EXISTS / CREATE INDEX IF NOT EXISTS
        # clauses in `_SCHEMA` itself.
        self._migrate_iteration_columns()
        # Phase M Step M4 additive migration: split-critic per-slot
        # columns on `iteration_aggregates`. Same pattern: pre-Phase-M
        # tables miss the two new columns, ALTER TABLE adds them
        # in-place with DEFAULT 0.
        self._migrate_iteration_aggregates_columns()

    def __enter__(self) -> State:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        self.conn.close()

    # ------------------------------------------------------------------
    # migration (V2 Phase A Step 2)
    # ------------------------------------------------------------------

    def _migrate_iteration_columns(self) -> None:
        """Additive ALTER TABLE for `iteration` columns missing on a
        pre-Phase-A state.db.

        ``PRAGMA table_info(iteration)`` lists every existing column;
        we ALTER for each tuple in ``_ITERATION_MIGRATION_COLUMNS``
        whose ``column_name`` is not present. SQLite ``ADD COLUMN`` is
        an atomic metadata-only operation; pre-existing rows materialize
        the new column as NULL on read. Idempotent: re-running yields
        no work when all columns already exist.

        Race-safety (F2 in iter-2 review): the substrate runs the
        orchestrator + CLI + recovery sweep against the same
        ``state.db`` simultaneously. PRAGMA table_info is necessarily
        read OUTSIDE the IMMEDIATE lock (it's a connection-scoped
        read), so two processes can compute identical ``missing`` lists
        before one of them serializes on BEGIN. The loser would then
        ALTER a column that the winner has already added -- SQLite
        raises ``OperationalError: duplicate column name: <X>``. We
        catch that specific shape per ALTER and treat it as the
        other-winner-already-did-it no-op the design intends. Any
        other OperationalError (corrupt DB, locked beyond timeout,
        disk full) re-raises.

        Wrapped in ``BEGIN IMMEDIATE`` to match the write-side
        conventions used elsewhere in this module (see e.g.
        ``increment_fix_attempts``); duplicate-column tolerance + the
        IMMEDIATE lock together make the migration safe under
        concurrent first-open. The pattern mirrors H2's unconditional
        ``DROP TABLE IF EXISTS tick_singleton`` -- same race shape,
        same race-tolerant resolution.
        """
        cur = self.conn.cursor()
        existing: set[str] = set()
        for row in cur.execute("PRAGMA table_info(iteration)"):
            # PRAGMA table_info row shape: (cid, name, type, notnull, dflt_value, pk)
            name = row[1]
            if isinstance(name, str):
                existing.add(name)
        missing = [(c, t) for c, t in _ITERATION_MIGRATION_COLUMNS if c not in existing]
        if not missing:
            return
        cur.execute("BEGIN IMMEDIATE")
        try:
            for column_name, sql_type in missing:
                # column_name + sql_type come from a module-level tuple
                # constant (not user input) so f-string interpolation
                # is the right call here -- SQLite does not parametrize
                # DDL.
                try:
                    cur.execute(f"ALTER TABLE iteration ADD COLUMN {column_name} {sql_type}")
                except sqlite3.OperationalError as exc:
                    # "duplicate column name" => another process won the
                    # race and added this column between our PRAGMA read
                    # and our BEGIN IMMEDIATE. The schema is now in the
                    # state we wanted; skip this column. SQLite's error
                    # message includes the column name and the literal
                    # phrase "duplicate column name" (case-insensitive
                    # match guards against version drift).
                    if "duplicate column name" in str(exc).lower():
                        continue
                    raise
            cur.execute("COMMIT")
        except Exception:
            cur.execute("ROLLBACK")
            raise

    def _migrate_iteration_aggregates_columns(self) -> None:
        """Phase M Step M4: additive ALTER TABLE for the two split-critic
        per-slot columns missing on a pre-Phase-M `iteration_aggregates`.

        Same shape as :meth:`_migrate_iteration_columns` -- PRAGMA
        table_info reveals existing columns, ALTER TABLE adds any
        missing tuples from
        :data:`_ITERATION_AGGREGATES_MIGRATION_COLUMNS`. Race-safe via
        the same duplicate-column-name catch + BEGIN IMMEDIATE wrap;
        idempotent re-runs are no-ops.
        """
        cur = self.conn.cursor()
        existing: set[str] = set()
        for row in cur.execute("PRAGMA table_info(iteration_aggregates)"):
            name = row[1]
            if isinstance(name, str):
                existing.add(name)
        missing = [(c, t) for c, t in _ITERATION_AGGREGATES_MIGRATION_COLUMNS if c not in existing]
        if not missing:
            return
        cur.execute("BEGIN IMMEDIATE")
        try:
            for column_name, sql_type in missing:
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

    # ------------------------------------------------------------------
    # per_target_lock
    # ------------------------------------------------------------------

    def acquire_target_lock(
        self,
        issue_number: int,
        role: str,
        run_id: str,
        timeout_s: int,
    ) -> bool:
        """Try to acquire a lock on (issue_number).

        Self-cleaning: deletes any expired row for this issue first, then
        inserts. Returns True on success, False if a non-expired row exists.
        """
        now = datetime.now(UTC)
        acquired_at = now.isoformat()
        expires_at = (now + timedelta(seconds=timeout_s)).isoformat()
        cur = self.conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            cur.execute(
                "DELETE FROM per_target_lock WHERE issue_number = ? AND expires_at < ?",
                (issue_number, acquired_at),
            )
            try:
                cur.execute(
                    "INSERT INTO per_target_lock "
                    "(issue_number, run_id, role, acquired_at, expires_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (issue_number, run_id, role, acquired_at, expires_at),
                )
            except sqlite3.IntegrityError:
                cur.execute("ROLLBACK")
                return False
            cur.execute("COMMIT")
            return True
        except Exception:
            cur.execute("ROLLBACK")
            raise

    def release_target_lock(self, issue_number: int, run_id: str) -> None:
        cur = self.conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            cur.execute(
                "DELETE FROM per_target_lock WHERE issue_number = ? AND run_id = ?",
                (issue_number, run_id),
            )
            cur.execute("COMMIT")
        except Exception:
            cur.execute("ROLLBACK")
            raise

    def list_target_locks(self) -> list[dict[str, Any]]:
        cur = self.conn.execute("SELECT * FROM per_target_lock")
        return [dict(r) for r in cur.fetchall()]

    def delete_expired_target_locks(self) -> int:
        """Used by recovery sweep (Case 4). Returns count deleted."""
        now = _now_iso()
        cur = self.conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            cur.execute("DELETE FROM per_target_lock WHERE expires_at < ?", (now,))
            deleted = cur.rowcount
            cur.execute("COMMIT")
            return deleted
        except Exception:
            cur.execute("ROLLBACK")
            raise

    # ------------------------------------------------------------------
    # fix_attempts
    # ------------------------------------------------------------------

    def get_fix_attempts(self, issue_number: int) -> int:
        row = self.conn.execute(
            "SELECT count FROM fix_attempts WHERE issue_number = ?",
            (issue_number,),
        ).fetchone()
        if row is None:
            return 0
        count: int = row["count"]
        return count

    def increment_fix_attempts(self, issue_number: int, last_pr_number: int | None) -> int:
        now = _now_iso()
        cur = self.conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            cur.execute(
                """
                INSERT INTO fix_attempts (issue_number, count, last_pr_number, last_attempt_at)
                VALUES (?, 1, ?, ?)
                ON CONFLICT(issue_number) DO UPDATE SET
                    count = count + 1,
                    last_pr_number = excluded.last_pr_number,
                    last_attempt_at = excluded.last_attempt_at
                """,
                (issue_number, last_pr_number, now),
            )
            cur.execute("COMMIT")
        except Exception:
            cur.execute("ROLLBACK")
            raise
        return self.get_fix_attempts(issue_number)

    def list_fix_attempts(self) -> list[dict[str, Any]]:
        cur = self.conn.execute("SELECT * FROM fix_attempts")
        return [dict(r) for r in cur.fetchall()]

    # ------------------------------------------------------------------
    # role_attempts (H2) -- per-role attempt cap surface
    #
    # `fix_attempts` only counts coder retries. Triage and validator can
    # silent-loop on a poison issue until the daily `usd_signal` cap kills
    # the whole factory. `role_attempts` is the per-role DLQ counter
    # consumed by recovery sweep case 5 (>= 2 -> factory:needs-human).
    # ------------------------------------------------------------------

    def role_attempts(self, issue_number: int, role: str) -> tuple[int, str | None]:
        """Return ``(count, last_attempt_at)`` for ``(issue_number, role)``.

        Returns ``(0, None)`` when no row exists -- callers treat that as
        "never attempted". The composite primary key on
        ``(issue_number, role)`` guarantees at most one row per pair.
        """
        row = self.conn.execute(
            "SELECT count, last_attempt_at FROM role_attempts WHERE issue_number = ? AND role = ?",
            (issue_number, role),
        ).fetchone()
        if row is None:
            return (0, None)
        count: int = row["count"]
        last_attempt_at: str = row["last_attempt_at"]
        return (count, last_attempt_at)

    def increment_role_attempts(self, issue_number: int, role: str) -> int:
        """Atomic UPSERT: insert with count=1 or increment + bump timestamp.

        Returns the new count after the increment. Called by triage /
        validator workflows on subprocess-failure and parse-failure
        return paths; the recovery sweep reads ``role_attempts`` to
        decide case 5.
        """
        now = _now_iso()
        cur = self.conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            cur.execute(
                """
                INSERT INTO role_attempts (issue_number, role, count, last_attempt_at)
                VALUES (?, ?, 1, ?)
                ON CONFLICT(issue_number, role) DO UPDATE SET
                    count = count + 1,
                    last_attempt_at = excluded.last_attempt_at
                """,
                (issue_number, role, now),
            )
            cur.execute("COMMIT")
        except Exception:
            cur.execute("ROLLBACK")
            raise
        count, _ = self.role_attempts(issue_number, role)
        return count

    def list_role_attempts(self) -> list[dict[str, Any]]:
        """Return every ``role_attempts`` row. Used by recovery sweep
        cases 5 and 6 to scan for items past their per-role cap or whose
        ``last_attempt_at`` has aged past the stale-needs-fix horizon.
        """
        cur = self.conn.execute("SELECT * FROM role_attempts")
        return [dict(r) for r in cur.fetchall()]

    # ------------------------------------------------------------------
    # iteration
    # ------------------------------------------------------------------

    def iteration_start(
        self,
        seed_issues: list[int],
        notes: str | None,
        factory_version: str | None = None,
        target_version: str | None = None,
        governance_sha: str | None = None,
        parent_iteration_id: int | None = None,
        harness_version_id: str | None = None,
    ) -> int:
        """Insert a new open iteration row; return its ``iteration_id``.

        V2 Phase A Step 2: the four version/lineage columns are
        captured by ``main.cmd_iteration_start`` from ``git`` + ``gh``
        and persisted here. Callers may omit them (NULL persists) for
        backward compatibility with Step 1's tests + the `iteration
        start` shape that pre-dates the version capture work.

        Phase M Step M5: ``harness_version_id`` captures the active
        ``harness/CURRENT`` value at iteration-start time so Phase N's
        autoresearch loop can attribute outcomes back to a concrete
        harness snapshot. Defaults to ``None`` for backward compat;
        the CLI handler passes ``harness.current().version``.
        """
        now = _now_iso()
        seed_json = json.dumps(seed_issues)
        cur = self.conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            cur.execute(
                "INSERT INTO iteration "
                "(started_at, ended_at, seed_issues, notes, "
                " factory_version, target_version, governance_sha, parent_iteration_id, "
                " harness_version_id) "
                "VALUES (?, NULL, ?, ?, ?, ?, ?, ?, ?)",
                (
                    now,
                    seed_json,
                    notes,
                    factory_version,
                    target_version,
                    governance_sha,
                    parent_iteration_id,
                    harness_version_id,
                ),
            )
            rowid = cur.lastrowid
            cur.execute("COMMIT")
        except Exception:
            cur.execute("ROLLBACK")
            raise
        if rowid is None:  # pragma: no cover — sqlite always returns lastrowid here
            raise RuntimeError("INSERT did not produce a rowid")
        return int(rowid)

    def iteration_end(self, iteration_id: int, notes: str | None) -> None:
        now = _now_iso()
        cur = self.conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            if notes is None:
                cur.execute(
                    "UPDATE iteration SET ended_at = ? WHERE iteration_id = ?",
                    (now, iteration_id),
                )
            else:
                cur.execute(
                    "UPDATE iteration SET ended_at = ?, notes = ? WHERE iteration_id = ?",
                    (now, notes, iteration_id),
                )
            cur.execute("COMMIT")
        except Exception:
            cur.execute("ROLLBACK")
            raise

    def iteration_list(self) -> list[dict[str, Any]]:
        """Return every iteration row in id order.

        Includes the V2 Phase A Step 2 captured-version columns
        (``factory_version``, ``target_version``, ``governance_sha``,
        ``parent_iteration_id``) so downstream consumers (Step 3 UI,
        Step 5 analyzer) can read what ``iteration_start`` wrote.
        Pre-Phase-A rows return ``None`` for the four new columns.
        F3 in iter-2 review.
        """
        cur = self.conn.execute(
            "SELECT iteration_id, started_at, ended_at, seed_issues, notes, "
            "factory_version, target_version, governance_sha, parent_iteration_id, "
            "harness_version_id "
            "FROM iteration ORDER BY iteration_id ASC"
        )
        out: list[dict[str, Any]] = []
        for r in cur.fetchall():
            d = dict(r)
            d["seed_issues"] = json.loads(d["seed_issues"])
            out.append(d)
        return out

    def iteration_current(self) -> dict[str, Any] | None:
        """Return the most recent open iteration row, or ``None``.

        "Open" = ``ended_at IS NULL``. The orchestrator calls this at
        tick start to stamp every telemetry write with the current
        ``iteration_id``; returning ``None`` when no iteration is open
        is the steady-state path (factory ticks without a wrapping
        iteration are valid -- iteration is an operator-driven
        meta-grouping, not a tick prerequisite).

        Shape matches `iteration_list` rows, including the V2 Phase A
        Step 2 columns (F3 in iter-2 review): ``factory_version``,
        ``target_version``, ``governance_sha``, ``parent_iteration_id``.
        On the open-iteration path ``ended_at`` is always ``None``.
        """
        cur = self.conn.execute(
            "SELECT iteration_id, started_at, ended_at, seed_issues, notes, "
            "factory_version, target_version, governance_sha, parent_iteration_id, "
            "harness_version_id "
            "FROM iteration WHERE ended_at IS NULL "
            "ORDER BY iteration_id DESC LIMIT 1"
        )
        row = cur.fetchone()
        if row is None:
            return None
        d = dict(row)
        d["seed_issues"] = json.loads(d["seed_issues"])
        return d

    # ------------------------------------------------------------------
    # label_transitions
    #
    # Every gh.add_label / gh.remove_label callsite in factory code is
    # paired with a `record_label_transition` call so the UI can compute
    # "time in current label" without a per-issue gh API round-trip on
    # the hot loop. Schema: one row per gh op (op in {'add','remove'}).
    # The pair pattern is enforced by `tests/test_label_transitions_ast_guard.py`.
    # ------------------------------------------------------------------

    def record_label_transition(
        self,
        issue_number: int,
        *,
        op: Literal["add", "remove"],
        label: str,
        role: str,
        run_id: str | None,
    ) -> None:
        """Record one label-op event for ``issue_number``.

        Best-effort: wraps the INSERT in try/except so a SQLite failure
        (corrupt DB, disk full) does not poison the calling workflow.
        Logs a warning on failure and returns. Callers MUST invoke this
        only AFTER the paired ``gh.add_label`` / ``gh.remove_label``
        succeeded -- recording an op that GitHub rejected would drift
        ``label_transitions`` away from GH truth.
        """
        now = _now_iso()
        cur = self.conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            # `INSERT OR IGNORE`: the UNIQUE(issue_number, op, label,
            # transitioned_at) constraint on `label_transitions` makes
            # duplicate rows impossible at the schema level. Without OR
            # IGNORE, a clock collision within the same microsecond
            # (extremely rare but possible if a backfill races with a
            # live tick) would raise IntegrityError and poison the
            # caller. OR IGNORE preserves the best-effort semantics --
            # a duplicate silently no-ops, which is the correct outcome
            # for a label-transition log.
            cur.execute(
                "INSERT OR IGNORE INTO label_transitions "
                "(issue_number, op, label, role, run_id, transitioned_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (issue_number, op, label, role, run_id, now),
            )
            cur.execute("COMMIT")
        except Exception as exc:  # noqa: BLE001 — best-effort recorder
            # Broadened from `sqlite3.Error` so a non-sqlite raise
            # (e.g. TypeError from a bad arg, OverflowError packing a
            # giant int, a future driver swap that raises a different
            # exception class) cannot escape and flip the caller's
            # `ok=False` even though the paired gh.add_label/
            # gh.remove_label op already succeeded. Misleading
            # telemetry (`validator.add_label_failed` when GH was fine)
            # is the failure mode this guards against. Matches the
            # broad-except best-effort pattern (BLE001-suppressed)
            # used elsewhere in this module.
            #
            # Common cases still covered:
            # - OperationalError (table missing on a pre-feature
            #   state.db, disk full, locked beyond timeout)
            # - IntegrityError (op CHECK violation -- programmer-bug
            #   only since `op` is typed Literal["add","remove"];
            #   UNIQUE violations are absorbed by `INSERT OR IGNORE`
            #   above and never reach this except clause)
            try:
                cur.execute("ROLLBACK")
            except Exception:  # noqa: BLE001
                pass
            logger.warning(
                "state.record_label_transition_failed",
                extra={
                    "issue_number": issue_number,
                    "op": op,
                    "label": label,
                    "error": str(exc),
                },
            )

    def get_latest_label_transition(self, issue_number: int) -> dict[str, Any] | None:
        """Return the most recent ``label_transitions`` row for ``issue_number``.

        Shape:
            ``{"op", "label", "role", "run_id", "transitioned_at"}``

        Returns ``None`` when no transitions exist OR when the
        ``label_transitions`` table is missing (substrate state.db from
        before the feature shipped). UI degrades gracefully -- the
        "age" column simply renders as "—".
        """
        try:
            row = self.conn.execute(
                "SELECT op, label, role, run_id, transitioned_at "
                "FROM label_transitions "
                "WHERE issue_number = ? "
                "ORDER BY transitioned_at DESC, id DESC LIMIT 1",
                (issue_number,),
            ).fetchone()
        except sqlite3.OperationalError as exc:
            # Table missing on a pre-feature substrate state.db. The
            # `_init_schema` block creates it on next State() open, but
            # an UI process that opened the DB read-only between the old
            # factory's last write and the new factory's first write
            # will see no table. Return None so the UI doesn't crash.
            logger.warning(
                "state.get_latest_label_transition_table_missing",
                extra={"issue_number": issue_number, "error": str(exc)},
            )
            return None
        if row is None:
            return None
        return {
            "op": row["op"],
            "label": row["label"],
            "role": row["role"],
            "run_id": row["run_id"],
            "transitioned_at": row["transitioned_at"],
        }

    def list_label_transitions(self, issue_number: int) -> list[dict[str, Any]]:
        """Return every transition row for ``issue_number`` in time order
        (newest first). Used by the backfill script to check idempotency
        and by ad-hoc operator queries.

        Returns ``[]`` when no rows exist OR when the table is missing.
        """
        try:
            cur = self.conn.execute(
                "SELECT op, label, role, run_id, transitioned_at "
                "FROM label_transitions "
                "WHERE issue_number = ? "
                "ORDER BY transitioned_at DESC, id DESC",
                (issue_number,),
            )
        except sqlite3.OperationalError:
            return []
        return [dict(r) for r in cur.fetchall()]

    # ------------------------------------------------------------------
    # escalation_reasons (R4) -- per-issue early-escalation attribution
    #
    # Mirrors the role_attempts / fix_attempts pattern. Best-effort
    # writer: a SQLite failure here logs WARNING and returns rather
    # than poisoning the orchestrator's escalation path (the gh
    # add_label / remove_label calls that immediately follow are the
    # load-bearing side effects; the row is observability only).
    # ------------------------------------------------------------------

    def record_escalation_reason(
        self,
        issue_number: int,
        reason: str,
    ) -> None:
        """Persist an escalation reason for ``issue_number`` to support
        forensics + retro attribution.

        ``reason`` is a free-form short string -- the convention is
        ``<gate>_<value>`` (e.g. ``cost_ceiling_2.00usd``,
        ``time_ceiling_3600s``, ``convergence_0.92``) so retros can
        group rows by gate kind via a ``LIKE`` filter. Multiple rows
        per issue are allowed and expected: a stuck issue that trips
        cost then convergence yields two rows so the operator can see
        the full trip history.

        Best-effort: a SQLite failure (corrupt DB, disk full, closed
        connection) logs a WARNING and returns without raising. The
        orchestrator's gh label flips are the load-bearing escalation
        side effects; this row is observability. The full body sits
        under the broad try so a ``conn.cursor()`` failure on a closed
        connection is caught too.
        """
        now = _now_iso()
        cur: sqlite3.Cursor | None = None
        try:
            cur = self.conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            cur.execute(
                "INSERT INTO escalation_reasons (issue_number, reason, recorded_at) "
                "VALUES (?, ?, ?)",
                (issue_number, reason, now),
            )
            cur.execute("COMMIT")
        except Exception as exc:  # noqa: BLE001 -- best-effort recorder
            if cur is not None:
                try:
                    cur.execute("ROLLBACK")
                except Exception:  # noqa: BLE001
                    pass
            logger.warning(
                "state.record_escalation_reason_failed",
                extra={
                    "issue_number": issue_number,
                    "reason": reason,
                    "error": str(exc),
                },
            )

    def list_escalation_reasons(self, issue_number: int) -> list[dict[str, Any]]:
        """Return every ``escalation_reasons`` row for ``issue_number``
        in newest-first order.

        Returns ``[]`` when no rows exist OR when the table is missing
        (substrate state.db from before R4 shipped). Mirrors the
        graceful-degradation pattern in ``list_label_transitions``.
        """
        try:
            cur = self.conn.execute(
                "SELECT id, issue_number, reason, recorded_at "
                "FROM escalation_reasons "
                "WHERE issue_number = ? "
                "ORDER BY recorded_at DESC, id DESC",
                (issue_number,),
            )
        except sqlite3.OperationalError:
            return []
        return [dict(r) for r in cur.fetchall()]

    # ------------------------------------------------------------------
    # triage_verdicts (Phase J Step 3) -- needs-human triage judge store
    #
    # Mirrors the escalation_reasons writer/readers: a best-effort INSERT
    # that logs WARNING + returns on failure (the verdict is observability
    # for the J4/J5 router + the UI history -- a SQLite hiccup must not
    # crash the sweep over many escalated issues), and graceful-degradation
    # readers that return None/[] when the table is missing on a pre-J3
    # substrate state.db.
    #
    # IMPORTANT: these methods take PRIMITIVE fields, NOT a TriageVerdict
    # object. state.py must not import from void_furnace.judges, which would
    # create an import cycle (judges.context + judges.needs_human_triage
    # both import State). The judges side passes the verdict's scalar fields.
    # ------------------------------------------------------------------

    def record_triage_verdict(
        self,
        issue_number: int,
        head_sha: str,
        bucket: str,
        confidence: float,
        reasoning: str,
        proposed_action: str,
    ) -> None:
        """Persist one needs-human triage verdict for ``issue_number`` at ``head_sha``.

        The ``(issue_number, head_sha)`` pair is the idempotency key the J3
        sweep checks (via :meth:`get_triage_verdict`) BEFORE the expensive
        classify() call -- so a row recorded here makes the next sweep skip
        that issue at the same head. A new row per distinct head builds the
        per-issue verdict history.

        Best-effort: a SQLite failure (corrupt DB, disk full, closed
        connection) logs a WARNING and returns without raising. The verdict
        is observability + the J4/J5 router's read source; a failed write
        simply means the next sweep re-classifies (no correctness loss).
        The full body sits under the broad try so a ``conn.cursor()`` failure
        on a closed connection is caught too -- mirroring
        :meth:`record_escalation_reason`.
        """
        now = _now_iso()
        cur: sqlite3.Cursor | None = None
        try:
            cur = self.conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            cur.execute(
                "INSERT INTO triage_verdicts "
                "(issue_number, head_sha, bucket, confidence, reasoning, "
                "proposed_action, recorded_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (issue_number, head_sha, bucket, confidence, reasoning, proposed_action, now),
            )
            cur.execute("COMMIT")
        except Exception as exc:  # noqa: BLE001 -- best-effort recorder
            if cur is not None:
                try:
                    cur.execute("ROLLBACK")
                except Exception:  # noqa: BLE001
                    pass
            logger.warning(
                "state.record_triage_verdict_failed",
                extra={
                    "issue_number": issue_number,
                    "head_sha": head_sha,
                    "bucket": bucket,
                    "error": str(exc),
                },
            )

    def get_triage_verdict(self, issue_number: int, head_sha: str) -> dict[str, Any] | None:
        """Return the MOST RECENT triage verdict for ``(issue_number, head_sha)``, or None.

        This is the J3 sweep's idempotency check: a non-None result means
        the issue was already triaged at this exact PR head, so the sweep
        skips the classify() call. Returns the newest matching row
        (``ORDER BY recorded_at DESC, id DESC``) so a re-recorded verdict at
        the same head reads back the latest.

        Returns ``None`` when no row matches OR when the table is missing
        (substrate state.db from before J3 shipped). Mirrors the
        graceful-degradation pattern in :meth:`list_escalation_reasons`.
        """
        try:
            cur = self.conn.execute(
                "SELECT id, issue_number, head_sha, bucket, confidence, reasoning, "
                "proposed_action, recorded_at "
                "FROM triage_verdicts "
                "WHERE issue_number = ? AND head_sha = ? "
                "ORDER BY recorded_at DESC, id DESC "
                "LIMIT 1",
                (issue_number, head_sha),
            )
        except sqlite3.OperationalError:
            return None
        row = cur.fetchone()
        return dict(row) if row is not None else None

    def list_triage_verdicts(self, issue_number: int) -> list[dict[str, Any]]:
        """Return every ``triage_verdicts`` row for ``issue_number``, newest-first.

        Powers the UI verdict history + the J4/J5 router's "latest verdict
        across all heads" read. Returns ``[]`` when no rows exist OR when
        the table is missing (pre-J3 substrate state.db). Mirrors
        :meth:`list_escalation_reasons`.
        """
        try:
            cur = self.conn.execute(
                "SELECT id, issue_number, head_sha, bucket, confidence, reasoning, "
                "proposed_action, recorded_at "
                "FROM triage_verdicts "
                "WHERE issue_number = ? "
                "ORDER BY recorded_at DESC, id DESC",
                (issue_number,),
            )
        except sqlite3.OperationalError:
            return []
        return [dict(r) for r in cur.fetchall()]

    # ------------------------------------------------------------------
    # readiness_verdicts (Phase RG Step 3) -- feasibility-reject intake gate
    #
    # Mirrors triage_verdicts exactly: a best-effort INSERT that logs a
    # WARNING + returns on failure (the verdict is the picker's idempotency
    # key -- a SQLite hiccup must not crash the tick; the next tick simply
    # re-judges the unchanged spec, no correctness loss), and a graceful-
    # degradation reader that returns None when the table is missing on a
    # pre-RG3 substrate state.db.
    #
    # IMPORTANT: these methods take PRIMITIVE fields, NOT a ReadinessVerdict
    # object. state.py must not import from void_furnace.readiness, which
    # would couple the state layer to the gate. The gate side passes the
    # verdict's scalar fields.
    # ------------------------------------------------------------------

    def record_readiness_verdict(
        self,
        issue_number: int,
        spec_hash: str,
        bucket: str,
        confidence: float,
        reasoning: str,
    ) -> None:
        """Persist one readiness verdict for ``issue_number`` at ``spec_hash``.

        The ``(issue_number, spec_hash)`` pair is the idempotency key the
        picker checks (via :meth:`get_readiness_verdict`) BEFORE returning a
        ``readiness`` action -- so a row recorded here makes the next tick
        dispatch the coder (``implement``) instead of re-running the gate. A
        new row per distinct spec-hash builds the per-issue verdict history
        (a re-edited spec re-judges).

        Best-effort: a SQLite failure (corrupt DB, disk full, closed
        connection) logs a WARNING and returns without raising -- mirrors
        :meth:`record_triage_verdict`. The full body sits under the broad try
        so a ``conn.cursor()`` failure on a closed connection is caught too.
        """
        now = _now_iso()
        cur: sqlite3.Cursor | None = None
        try:
            cur = self.conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            cur.execute(
                "INSERT INTO readiness_verdicts "
                "(issue_number, spec_hash, bucket, confidence, reasoning, recorded_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (issue_number, spec_hash, bucket, confidence, reasoning, now),
            )
            cur.execute("COMMIT")
        except Exception as exc:  # noqa: BLE001 -- best-effort recorder
            if cur is not None:
                try:
                    cur.execute("ROLLBACK")
                except Exception:  # noqa: BLE001
                    pass
            logger.warning(
                "state.record_readiness_verdict_failed",
                extra={
                    "issue_number": issue_number,
                    "spec_hash": spec_hash,
                    "bucket": bucket,
                    "error": str(exc),
                },
            )

    def get_readiness_verdict(self, issue_number: int) -> dict[str, Any] | None:
        """Return the MOST RECENT readiness verdict for ``issue_number``, or None.

        This is the picker's idempotency check: a non-None result carrying a
        ``spec_hash`` equal to the issue's CURRENT spec-hash means the gate
        already judged this exact spec, so the picker dispatches the coder
        instead of re-running the gate. Returns the newest row for the issue
        (``ORDER BY recorded_at DESC, id DESC``) so the caller compares the
        latest verdict's ``spec_hash`` against the live spec.

        Returns ``None`` when no row matches OR when the table is missing
        (substrate state.db from before RG3 shipped). Mirrors the graceful-
        degradation pattern in :meth:`get_triage_verdict`.
        """
        try:
            cur = self.conn.execute(
                "SELECT id, issue_number, spec_hash, bucket, confidence, reasoning, "
                "recorded_at "
                "FROM readiness_verdicts "
                "WHERE issue_number = ? "
                "ORDER BY recorded_at DESC, id DESC "
                "LIMIT 1",
                (issue_number,),
            )
        except sqlite3.OperationalError:
            return None
        row = cur.fetchone()
        return dict(row) if row is not None else None

    # ------------------------------------------------------------------
    # readiness_enrichments (Phase RG Step 4) -- spec-enrichment loop guard
    #
    # Mirrors record_readiness_verdict / get_readiness_verdict exactly: a
    # best-effort INSERT that logs a WARNING + returns on failure, and a
    # graceful-degradation reader that returns None when the table is missing
    # on a pre-RG4 substrate state.db. The gate records ONE row per enrichment
    # it performs and reads the marker BEFORE enriching to break a pathological
    # re-enrichment loop (see the schema comment).
    # ------------------------------------------------------------------

    def record_readiness_enrichment(
        self,
        issue_number: int,
        spec_hash: str,
        enrichment: str,
    ) -> None:
        """Persist a marker that the gate enriched ``issue_number``'s spec.

        ``spec_hash`` is the PRE-enrichment spec-hash (what triggered the
        enrichment); ``enrichment`` is the exact text appended. The gate reads
        this via :meth:`get_readiness_enrichment` BEFORE enriching -- a
        pre-existing marker on a still-ENRICHABLE issue means "enriched once,
        still infeasible" and the gate escalates instead of re-enriching.

        Best-effort: a SQLite failure (corrupt DB, disk full, closed
        connection) logs a WARNING and returns without raising -- mirrors
        :meth:`record_readiness_verdict`.
        """
        now = _now_iso()
        cur: sqlite3.Cursor | None = None
        try:
            cur = self.conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            cur.execute(
                "INSERT INTO readiness_enrichments "
                "(issue_number, spec_hash, enrichment, recorded_at) "
                "VALUES (?, ?, ?, ?)",
                (issue_number, spec_hash, enrichment, now),
            )
            cur.execute("COMMIT")
        except Exception as exc:  # noqa: BLE001 -- best-effort recorder
            if cur is not None:
                try:
                    cur.execute("ROLLBACK")
                except Exception:  # noqa: BLE001
                    pass
            logger.warning(
                "state.record_readiness_enrichment_failed",
                extra={
                    "issue_number": issue_number,
                    "spec_hash": spec_hash,
                    "error": str(exc),
                },
            )

    def get_readiness_enrichment(self, issue_number: int) -> dict[str, Any] | None:
        """Return the MOST RECENT enrichment marker for ``issue_number``, or None.

        A non-None result means the gate already enriched this issue's spec at
        least once. The gate consults this on the ENRICHABLE path: a marker
        present + the spec STILL ENRICHABLE -> escalate to needs-human (loop
        break) rather than re-enrich.

        Returns ``None`` when no row matches OR when the table is missing
        (substrate state.db from before RG4 shipped). Mirrors the
        graceful-degradation pattern in :meth:`get_readiness_verdict`.
        """
        try:
            cur = self.conn.execute(
                "SELECT id, issue_number, spec_hash, enrichment, recorded_at "
                "FROM readiness_enrichments "
                "WHERE issue_number = ? "
                "ORDER BY recorded_at DESC, id DESC "
                "LIMIT 1",
                (issue_number,),
            )
        except sqlite3.OperationalError:
            return None
        row = cur.fetchone()
        return dict(row) if row is not None else None

    # ------------------------------------------------------------------
    # readiness_enrichment_attempts (Phase RG Step 4, iter 2) -- edit-retry cap
    #
    # Bounds the enrichment edit-retry loop. `increment_readiness_enrichment_
    # attempts` is called on EVERY enrichment attempt (before gh.edit_issue_body),
    # so a PERSISTENT edit failure trips the gate's attempt cap and escalates to
    # needs-human instead of retrying + re-commenting forever. Keyed by
    # (issue_number, spec_hash), mirroring role_attempts' composite-key UPSERT.
    # The reader degrades gracefully (returns 0) when the table is missing on a
    # pre-iter-2 substrate state.db.
    # ------------------------------------------------------------------

    def get_readiness_enrichment_attempts(self, issue_number: int, spec_hash: str) -> int:
        """Return the enrichment-attempt count for ``(issue_number, spec_hash)``.

        The gate reads this BEFORE each enrichment attempt: a count that has
        reached the gate's cap means the body edit has failed to apply that many
        times, so the gate escalates to ``factory:needs-human`` rather than
        retrying indefinitely.

        Returns ``0`` when no row exists OR when the table is missing (substrate
        state.db from before this iteration shipped). Mirrors the
        graceful-degradation pattern in :meth:`get_readiness_enrichment`.
        """
        try:
            row = self.conn.execute(
                "SELECT count FROM readiness_enrichment_attempts "
                "WHERE issue_number = ? AND spec_hash = ?",
                (issue_number, spec_hash),
            ).fetchone()
        except sqlite3.OperationalError:
            return 0
        if row is None:
            return 0
        count: int = row["count"]
        return count

    def increment_readiness_enrichment_attempts(self, issue_number: int, spec_hash: str) -> int:
        """Atomic UPSERT: record one enrichment attempt for ``(issue, spec_hash)``.

        Inserts with ``count=1`` or increments the existing count + bumps the
        timestamp, then returns the new count. Called by the readiness gate on
        every enrichment attempt (including ones whose body edit later fails), so
        the count is the gate's per-spec retry budget.

        Best-effort: a SQLite failure (corrupt DB, disk full, closed connection)
        logs a WARNING and returns the last-known count (via a graceful read)
        rather than raising -- the gate must never crash the tick. Mirrors
        :meth:`record_readiness_enrichment`'s best-effort contract (unlike
        :meth:`increment_role_attempts`, which re-raises, because that path can
        tolerate a raise and this one cannot).
        """
        now = _now_iso()
        cur: sqlite3.Cursor | None = None
        try:
            cur = self.conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            cur.execute(
                """
                INSERT INTO readiness_enrichment_attempts
                    (issue_number, spec_hash, count, last_attempt_at)
                VALUES (?, ?, 1, ?)
                ON CONFLICT(issue_number, spec_hash) DO UPDATE SET
                    count = count + 1,
                    last_attempt_at = excluded.last_attempt_at
                """,
                (issue_number, spec_hash, now),
            )
            cur.execute("COMMIT")
        except Exception as exc:  # noqa: BLE001 -- best-effort recorder
            if cur is not None:
                try:
                    cur.execute("ROLLBACK")
                except Exception:  # noqa: BLE001
                    pass
            logger.warning(
                "state.increment_readiness_enrichment_attempts_failed",
                extra={
                    "issue_number": issue_number,
                    "spec_hash": spec_hash,
                    "error": str(exc),
                },
            )
        # Best-effort read-back. Guard against a closed/broken connection
        # (raises sqlite3.ProgrammingError, which the reader's OperationalError
        # guard does not catch) so the gate never crashes the tick.
        try:
            return self.get_readiness_enrichment_attempts(issue_number, spec_hash)
        except sqlite3.Error:
            return 0

    # ------------------------------------------------------------------
    # ui_verdicts (Phase OMR Step 10) -- VL UI-judge store
    #
    # Mirrors triage_verdicts: best-effort INSERT (logs WARNING, returns
    # on failure), graceful-degradation readers (return None/[] when the
    # table is missing on a pre-OMR10 substrate state.db).
    #
    # IMPORTANT: these methods take PRIMITIVE fields, NOT a UiVerdict
    # object. state.py must not import from void_furnace.judges (import
    # cycle). The judges side passes the verdict's scalar fields.
    # issues is stored as a JSON array string.
    # ------------------------------------------------------------------

    def record_ui_verdict(
        self,
        issue_number: int,
        head_sha: str,
        layout_ok: bool,
        usability_score: float,
        issues: Sequence[str],
        reasoning: str,
        confidence: float,
    ) -> None:
        """Persist one VL UI verdict for ``issue_number`` at ``head_sha``.

        The ``(issue_number, head_sha)`` pair is the idempotency key the
        sweep checks (via :meth:`get_ui_verdict`) BEFORE the expensive
        launch+capture+classify call. A new row per distinct head builds
        the per-issue verdict history.

        Best-effort: a SQLite failure logs a WARNING and returns without
        raising. Mirrors :meth:`record_triage_verdict`.
        """
        now = _now_iso()
        issues_json = json.dumps(issues)
        cur: sqlite3.Cursor | None = None
        try:
            cur = self.conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            cur.execute(
                "INSERT INTO ui_verdicts "
                "(issue_number, head_sha, layout_ok, usability_score, issues, "
                "reasoning, confidence, recorded_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    issue_number,
                    head_sha,
                    1 if layout_ok else 0,
                    usability_score,
                    issues_json,
                    reasoning,
                    confidence,
                    now,
                ),
            )
            cur.execute("COMMIT")
        except Exception as exc:  # noqa: BLE001 -- best-effort recorder
            if cur is not None:
                try:
                    cur.execute("ROLLBACK")
                except Exception:  # noqa: BLE001
                    pass
            logger.warning(
                "state.record_ui_verdict_failed",
                extra={
                    "issue_number": issue_number,
                    "head_sha": head_sha,
                    "error": str(exc),
                },
            )

    def get_ui_verdict(self, issue_number: int, head_sha: str) -> dict[str, Any] | None:
        """Return the MOST RECENT ui_verdict for ``(issue_number, head_sha)``, or None.

        Idempotency check: a non-None result means the issue was already
        judged at this exact PR head; the sweep skips the classify() call.

        Returns ``None`` when no row matches OR when the table is missing
        (substrate state.db from before OMR Step 10 shipped). Mirrors
        :meth:`get_triage_verdict`.
        """
        try:
            cur = self.conn.execute(
                "SELECT id, issue_number, head_sha, layout_ok, usability_score, "
                "issues, reasoning, confidence, recorded_at "
                "FROM ui_verdicts "
                "WHERE issue_number = ? AND head_sha = ? "
                "ORDER BY recorded_at DESC, id DESC "
                "LIMIT 1",
                (issue_number, head_sha),
            )
        except sqlite3.OperationalError:
            return None
        row = cur.fetchone()
        if row is None:
            return None
        d = dict(row)
        # Deserialize the JSON issues array; fall back to [] on corruption.
        try:
            d["issues"] = json.loads(d["issues"])
        except (json.JSONDecodeError, TypeError):
            d["issues"] = []
        # Convert SQLite 0/1 back to Python bool.
        d["layout_ok"] = bool(d["layout_ok"])
        return d

    def list_ui_verdicts(self, issue_number: int) -> list[dict[str, Any]]:
        """Return every ``ui_verdicts`` row for ``issue_number``, newest-first.

        Returns ``[]`` when no rows exist OR when the table is missing
        (pre-OMR10 substrate state.db). Mirrors
        :meth:`list_triage_verdicts`.
        """
        try:
            cur = self.conn.execute(
                "SELECT id, issue_number, head_sha, layout_ok, usability_score, "
                "issues, reasoning, confidence, recorded_at "
                "FROM ui_verdicts "
                "WHERE issue_number = ? "
                "ORDER BY recorded_at DESC, id DESC",
                (issue_number,),
            )
        except sqlite3.OperationalError:
            return []
        rows = []
        for r in cur.fetchall():
            d = dict(r)
            try:
                d["issues"] = json.loads(d["issues"])
            except (json.JSONDecodeError, TypeError):
                d["issues"] = []
            d["layout_ok"] = bool(d["layout_ok"])
            rows.append(d)
        return rows

    # ------------------------------------------------------------------
    # governance_verdicts (Phase OMR Step 11) -- governance-compliance judge store
    #
    # Mirrors ui_verdicts: best-effort INSERT (logs WARNING, returns
    # on failure), graceful-degradation readers (return None/[] when the
    # table is missing on a pre-OMR11 substrate state.db).
    #
    # IMPORTANT: these methods take PRIMITIVE fields, NOT a GovernanceVerdict
    # object. state.py must not import from void_furnace.judges (import
    # cycle). The judges side passes the verdict's scalar fields.
    # violations is stored as a JSON array string.
    # ------------------------------------------------------------------

    def record_governance_verdict(
        self,
        issue_number: int,
        head_sha: str,
        compliant: bool,
        violations: Sequence[str],
        reasoning: str,
        confidence: float,
    ) -> None:
        """Persist one governance verdict for ``issue_number`` at ``head_sha``.

        The ``(issue_number, head_sha)`` pair is the idempotency key the
        sweep checks (via :meth:`get_governance_verdict`) BEFORE the
        expensive classify call. A new row per distinct head builds the
        per-issue verdict history.

        Best-effort: a SQLite failure logs a WARNING and returns without
        raising. Mirrors :meth:`record_ui_verdict`.
        """
        now = _now_iso()
        violations_json = json.dumps(list(violations))
        cur: sqlite3.Cursor | None = None
        try:
            cur = self.conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            cur.execute(
                "INSERT INTO governance_verdicts "
                "(issue_number, head_sha, compliant, violations, "
                "reasoning, confidence, recorded_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    issue_number,
                    head_sha,
                    1 if compliant else 0,
                    violations_json,
                    reasoning,
                    confidence,
                    now,
                ),
            )
            cur.execute("COMMIT")
        except Exception as exc:  # noqa: BLE001 -- best-effort recorder
            if cur is not None:
                try:
                    cur.execute("ROLLBACK")
                except Exception:  # noqa: BLE001
                    pass
            logger.warning(
                "state.record_governance_verdict_failed",
                extra={
                    "issue_number": issue_number,
                    "head_sha": head_sha,
                    "error": str(exc),
                },
            )

    def get_governance_verdict(self, issue_number: int, head_sha: str) -> dict[str, Any] | None:
        """Return the MOST RECENT governance_verdict for ``(issue_number, head_sha)``, or None.

        Idempotency check: a non-None result means the issue was already
        judged at this exact PR head; the sweep skips the classify() call.

        Returns ``None`` when no row matches OR when the table is missing
        (substrate state.db from before OMR Step 11 shipped). Mirrors
        :meth:`get_ui_verdict`.
        """
        try:
            cur = self.conn.execute(
                "SELECT id, issue_number, head_sha, compliant, violations, "
                "reasoning, confidence, recorded_at "
                "FROM governance_verdicts "
                "WHERE issue_number = ? AND head_sha = ? "
                "ORDER BY recorded_at DESC, id DESC "
                "LIMIT 1",
                (issue_number, head_sha),
            )
        except sqlite3.OperationalError:
            return None
        row = cur.fetchone()
        if row is None:
            return None
        d = dict(row)
        # Deserialize the JSON violations array; fall back to [] on corruption.
        try:
            d["violations"] = json.loads(d["violations"])
        except (json.JSONDecodeError, TypeError):
            d["violations"] = []
        # Convert SQLite 0/1 back to Python bool.
        d["compliant"] = bool(d["compliant"])
        return d

    def list_governance_verdicts(self, issue_number: int) -> list[dict[str, Any]]:
        """Return every ``governance_verdicts`` row for ``issue_number``, newest-first.

        Returns ``[]`` when no rows exist OR when the table is missing
        (pre-OMR11 substrate state.db). Mirrors :meth:`list_ui_verdicts`.
        """
        try:
            cur = self.conn.execute(
                "SELECT id, issue_number, head_sha, compliant, violations, "
                "reasoning, confidence, recorded_at "
                "FROM governance_verdicts "
                "WHERE issue_number = ? "
                "ORDER BY recorded_at DESC, id DESC",
                (issue_number,),
            )
        except sqlite3.OperationalError:
            return []
        rows = []
        for r in cur.fetchall():
            d = dict(r)
            try:
                d["violations"] = json.loads(d["violations"])
            except (json.JSONDecodeError, TypeError):
                d["violations"] = []
            d["compliant"] = bool(d["compliant"])
            rows.append(d)
        return rows

    def iteration_get(self, iteration_id: int) -> dict[str, Any] | None:
        """Return a single iteration row by id, or ``None`` if missing.

        Used by `iteration aggregate <id>` CLI to fetch
        ``started_at``/``ended_at``/``seed_issues`` for wall-clock and
        seed-issue accounting. Shape matches ``iteration_list`` --
        including the V2 Phase A Step 2 captured-version columns
        (F3 in iter-2 review).
        """
        cur = self.conn.execute(
            "SELECT iteration_id, started_at, ended_at, seed_issues, notes, "
            "factory_version, target_version, governance_sha, parent_iteration_id, "
            "harness_version_id "
            "FROM iteration WHERE iteration_id = ?",
            (iteration_id,),
        )
        row = cur.fetchone()
        if row is None:
            return None
        d = dict(row)
        d["seed_issues"] = json.loads(d["seed_issues"])
        return d
