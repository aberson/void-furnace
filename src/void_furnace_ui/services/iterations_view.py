"""Read-only iterations view for the Phase A Step 3 UI.

Joins three tables (``iteration`` + ``iteration_aggregates`` +
``iteration_score``) into the shape the Iterations page renders:

- :class:`IterationRow` — one summary row per iteration, sorted by
  ``iteration_id`` DESC. ``score_status`` is the cell label used by
  the page: ``"PROVISIONAL"`` while Day-3 hasn't landed (or the
  scorer says provisional + gates passed), ``"INVALID"`` when the
  scorer says gates failed, ``"FINAL"`` if/when Day-3 ever marks a
  non-provisional iteration. The plan spec only lists PROVISIONAL +
  INVALID for Step 3, but we surface "FINAL" preemptively so a
  Step-5 row that flips ``provisional=0`` after gates pass renders
  without UI changes.

- :class:`IterationDetail` — single iteration's full detail bundle for
  the expanded row view: the iteration row's version columns, the
  aggregates row (or ``None`` if not yet seeded), and the score row
  (or ``None`` if Day-3 hasn't computed one). ``hi_breakdown`` /
  ``gate_failures`` / ``diagnostics`` are JSON-parsed best-effort;
  malformed JSON falls back to ``None`` rather than raising.

Mirrors :mod:`flow_state` patterns: ``sqlite3.connect`` URI
``mode=ro``, partial-state tolerant (missing DB file → empty list),
frozen dataclasses. Does not import ``holdout`` or ``critic`` (KDD-2;
asserted by the existing ``test_no_streamlit_in_services`` /
``test_pages_lockdown`` regression guards plus a holdout-prompt
import check in ``test_iterations_view.py``).
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class IterationRow:
    """One summary row for the Iterations table.

    Field set is the union of (a) the ``iteration`` row's identity +
    version columns and (b) the ``iteration_aggregates`` cache's key
    metrics. The ``score_status`` cell is the page-rendered string,
    pre-computed here so the page doesn't need to know the score row
    schema.
    """

    iteration_id: int
    started_at: str
    ended_at: str | None
    seed_issues: tuple[int, ...]
    factory_version: str | None
    target_version: str | None
    governance_sha: str | None
    parent_iteration_id: int | None
    # aggregates -- all default to zero when the row is missing
    issues_processed: int
    prs_merged: int
    prs_opened: int
    escalations_needs_human: int
    total_usd_signal: float
    total_input_tokens: int
    total_output_tokens: int
    total_cache_read_tokens: int
    wall_clock_s: float
    # score status string surfaced as a single cell
    score_status: str


@dataclass(frozen=True)
class IterationScore:
    """A row from ``iteration_score`` with JSON fields pre-parsed.

    Distinguishes "no row" (caller gets ``IterationDetail.score is
    None``) from "row exists but JSON malformed" (caller gets the row
    with the affected field set to ``None``). The page renders both
    cases as an empty table.
    """

    iteration_id: int
    computed_at: str
    provisional: bool
    gates_passed: bool
    gate_failures: list[Any] | dict[str, Any] | None
    hi_compliance_ratio: float | None
    hi_breakdown: list[Any] | dict[str, Any] | None
    diagnostics: list[Any] | dict[str, Any] | None
    notes: str | None


@dataclass(frozen=True)
class IterationDetail:
    """Full detail bundle for a single iteration_id.

    ``aggregates`` is ``None`` when no row exists in
    ``iteration_aggregates`` yet (a freshly-started iteration that
    Step 2's ``record_start`` did not seed -- shouldn't happen on the
    happy path but the dataclass tolerates it). ``score`` is ``None``
    when Day-3 has not produced a row for this iteration.
    """

    iteration_id: int
    started_at: str
    ended_at: str | None
    seed_issues: tuple[int, ...]
    notes: str | None
    factory_version: str | None
    target_version: str | None
    governance_sha: str | None
    parent_iteration_id: int | None
    aggregates: dict[str, Any] | None
    score: IterationScore | None


def _open_state_db_readonly(db_path: Path) -> sqlite3.Connection | None:
    """Open ``db_path`` in read-only URI mode, or return ``None``.

    Mirrors :func:`flow_state._open_state_db_readonly` -- a duplicated
    helper is acceptable here because the two services are
    independently importable and the function is 12 lines. Keeping
    them duplicated avoids a circular shape-dependency between sibling
    services if either grows more responsibilities later.

    Returns ``None`` when the file doesn't exist OR when ``connect``
    raises (corrupt file, permission denied). Caller substitutes a
    safe empty default in either case.
    """
    if not db_path.exists():
        return None
    uri = f"file:{db_path}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:
        logger.warning(
            "iterations_view.db_open_failed",
            extra={"db_path": str(db_path), "error": str(exc)},
        )
        return None
    conn.row_factory = sqlite3.Row
    return conn


def _parse_seed_issues(raw: Any) -> tuple[int, ...]:
    """Parse the JSON-encoded ``seed_issues`` column into a tuple of ints.

    Tolerates absent / malformed JSON by returning an empty tuple --
    the page renders an empty list rather than crashing on a hand-
    edited DB.
    """
    if not isinstance(raw, str) or not raw:
        return ()
    try:
        decoded = json.loads(raw)
    except json.JSONDecodeError:
        return ()
    if not isinstance(decoded, list):
        return ()
    out: list[int] = []
    for item in decoded:
        if isinstance(item, int) and not isinstance(item, bool):
            out.append(item)
    return tuple(out)


def _parse_json_field(raw: Any) -> list[Any] | dict[str, Any] | None:
    """Best-effort JSON-parse one of the score table's three JSON columns.

    Returns ``None`` on absent / malformed JSON / non-collection
    payloads. The page uses ``None`` as the "render an empty table"
    signal.
    """
    if not isinstance(raw, str) or not raw:
        return None
    try:
        decoded = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if isinstance(decoded, list | dict):
        return decoded
    return None


def _score_status_from_pair(provisional: Any, gates_passed: Any) -> str:
    """Map an ``iteration_score`` (provisional, gates_passed) pair to the page cell label.

    The pair is sourced from a LEFT JOIN on ``iteration_score``; when
    no score row exists, both are SQLite ``NULL`` (Python ``None``)
    and the page renders ``"PROVISIONAL"``.

    Precedence (revised in Phase A Step 3 iter-2 F3): the
    ``provisional`` flag wins over a failing-gates verdict so the
    label matches plan §7 wording ("PROVISIONAL while Day-3 hasn't
    landed or the scorer says provisional"). Truth table:

      ===================  ===================  ============
      provisional          gates_passed         label
      ===================  ===================  ============
      None                 None                 PROVISIONAL
      ``1``                anything             PROVISIONAL  *(F3)*
      ``0``                ``1``                FINAL
      ``0``                ``0``                INVALID
      ``0``                None                 PROVISIONAL  *(partial row)*
      None                 ``0`` / ``1``        PROVISIONAL  *(F4: partial)*
      ===================  ===================  ============

    ``bool`` is filtered defensively by the ``not isinstance(..., bool)``
    guard so a hand-corrupted DB doesn't coerce ``True``/``False`` into
    a numeric branch (``isinstance(True, int)`` is True in Python).
    """
    # 1. "No score row" sentinel: both columns NULL after LEFT JOIN.
    if provisional is None and gates_passed is None:
        return "PROVISIONAL"

    # 2. F3 -- provisional=1 wins over a failing-gates verdict; matches
    #    plan §7's wording that PROVISIONAL is the "scorer says
    #    provisional" label, independent of gates.
    if isinstance(provisional, int) and not isinstance(provisional, bool) and provisional == 1:
        return "PROVISIONAL"

    # 3. Gates explicitly failed (and not overridden by provisional=1).
    if isinstance(gates_passed, int) and not isinstance(gates_passed, bool) and gates_passed == 0:
        return "INVALID"

    # 4. F4 -- FINAL requires BOTH columns to be definitively set:
    #    provisional explicitly 0 AND gates_passed explicitly 1. A
    #    NULL provisional with gates_passed=1 (hand-corrupted DB) is
    #    NOT promoted to FINAL; treat as still-provisional.
    if (
        isinstance(provisional, int)
        and not isinstance(provisional, bool)
        and provisional == 0
        and isinstance(gates_passed, int)
        and not isinstance(gates_passed, bool)
        and gates_passed == 1
    ):
        return "FINAL"

    # 5. Any other shape (e.g. provisional=NULL with gates_passed=1,
    #    or provisional=0 with gates_passed=NULL) is treated as not-
    #    yet-final -- the page errs on the PROVISIONAL side rather
    #    than promote a partially-written row.
    return "PROVISIONAL"


def list_iterations(db_path: Path, limit: int = 50) -> tuple[IterationRow, ...]:
    """Return up to ``limit`` iterations sorted by ``iteration_id`` DESC.

    Joins ``iteration`` LEFT JOIN ``iteration_aggregates`` LEFT JOIN
    ``iteration_score`` so an iteration that has no aggregates row
    yet (rare) and no score row yet (common, until Day-3 lands)
    still renders. Returns ``()`` if the DB file is missing or the
    join errors (e.g. ``iteration_score`` table missing on a
    pre-Phase-A state.db -- the migration in ``state.py`` creates it
    on ``State.__init__`` so this only happens against a truly
    fossilized snapshot).
    """
    if limit < 1:
        return ()
    conn = _open_state_db_readonly(db_path)
    if conn is None:
        return ()
    try:
        try:
            cur = conn.execute(
                """
                SELECT
                    i.iteration_id            AS iteration_id,
                    i.started_at              AS started_at,
                    i.ended_at                AS ended_at,
                    i.seed_issues             AS seed_issues,
                    i.factory_version         AS factory_version,
                    i.target_version          AS target_version,
                    i.governance_sha          AS governance_sha,
                    i.parent_iteration_id     AS parent_iteration_id,
                    a.issues_processed        AS issues_processed,
                    a.prs_merged              AS prs_merged,
                    a.prs_opened              AS prs_opened,
                    a.escalations_needs_human AS escalations_needs_human,
                    a.total_usd_signal        AS total_usd_signal,
                    a.total_input_tokens      AS total_input_tokens,
                    a.total_output_tokens     AS total_output_tokens,
                    a.total_cache_read_tokens AS total_cache_read_tokens,
                    a.wall_clock_s            AS wall_clock_s,
                    s.provisional             AS provisional,
                    s.gates_passed            AS gates_passed
                FROM iteration AS i
                LEFT JOIN iteration_aggregates AS a
                    ON a.iteration_id = i.iteration_id
                LEFT JOIN iteration_score AS s
                    ON s.iteration_id = i.iteration_id
                ORDER BY i.iteration_id DESC
                LIMIT ?
                """,
                (limit,),
            )
            rows = cur.fetchall()
        except sqlite3.Error as exc:
            logger.warning(
                "iterations_view.list_failed",
                extra={"db_path": str(db_path), "error": str(exc)},
            )
            return ()

        out: list[IterationRow] = []
        for row in rows:
            iteration_id = row["iteration_id"]
            if not isinstance(iteration_id, int):
                continue
            score_status = _score_status_from_pair(row["provisional"], row["gates_passed"])
            out.append(
                IterationRow(
                    iteration_id=iteration_id,
                    started_at=str(row["started_at"] or ""),
                    ended_at=row["ended_at"] if isinstance(row["ended_at"], str) else None,
                    seed_issues=_parse_seed_issues(row["seed_issues"]),
                    factory_version=(
                        row["factory_version"] if isinstance(row["factory_version"], str) else None
                    ),
                    target_version=(
                        row["target_version"] if isinstance(row["target_version"], str) else None
                    ),
                    governance_sha=(
                        row["governance_sha"] if isinstance(row["governance_sha"], str) else None
                    ),
                    parent_iteration_id=(
                        row["parent_iteration_id"]
                        if isinstance(row["parent_iteration_id"], int)
                        and not isinstance(row["parent_iteration_id"], bool)
                        else None
                    ),
                    issues_processed=_coerce_int(row["issues_processed"]),
                    prs_merged=_coerce_int(row["prs_merged"]),
                    prs_opened=_coerce_int(row["prs_opened"]),
                    escalations_needs_human=_coerce_int(row["escalations_needs_human"]),
                    total_usd_signal=_coerce_float(row["total_usd_signal"]),
                    total_input_tokens=_coerce_int(row["total_input_tokens"]),
                    total_output_tokens=_coerce_int(row["total_output_tokens"]),
                    total_cache_read_tokens=_coerce_int(row["total_cache_read_tokens"]),
                    wall_clock_s=_coerce_float(row["wall_clock_s"]),
                    score_status=score_status,
                )
            )
        return tuple(out)
    finally:
        conn.close()


def get_iteration_detail(db_path: Path, iteration_id: int) -> IterationDetail | None:
    """Return one iteration's full detail bundle, or ``None`` if missing.

    Queries ``iteration`` for the identity row first; if absent,
    returns ``None``. Then enriches with the aggregates + score rows
    (each independently optional).
    """
    conn = _open_state_db_readonly(db_path)
    if conn is None:
        return None
    try:
        try:
            iter_row = conn.execute(
                """
                SELECT
                    iteration_id, started_at, ended_at, seed_issues, notes,
                    factory_version, target_version, governance_sha,
                    parent_iteration_id
                FROM iteration
                WHERE iteration_id = ?
                """,
                (iteration_id,),
            ).fetchone()
        except sqlite3.Error as exc:
            logger.warning(
                "iterations_view.detail_iter_failed",
                extra={"db_path": str(db_path), "error": str(exc)},
            )
            return None
        if iter_row is None:
            return None

        # Aggregates is optional but the seed row should exist for any
        # iteration that went through `record_start`.
        aggregates: dict[str, Any] | None = None
        try:
            agg_row = conn.execute(
                "SELECT * FROM iteration_aggregates WHERE iteration_id = ?",
                (iteration_id,),
            ).fetchone()
        except sqlite3.Error as exc:
            logger.warning(
                "iterations_view.detail_agg_failed",
                extra={"db_path": str(db_path), "error": str(exc)},
            )
            agg_row = None
        if agg_row is not None:
            aggregates = {k: agg_row[k] for k in agg_row.keys()}

        score: IterationScore | None = None
        try:
            score_row = conn.execute(
                "SELECT * FROM iteration_score WHERE iteration_id = ?",
                (iteration_id,),
            ).fetchone()
        except sqlite3.Error as exc:
            logger.warning(
                "iterations_view.detail_score_failed",
                extra={"db_path": str(db_path), "error": str(exc)},
            )
            score_row = None
        if score_row is not None:
            score = IterationScore(
                iteration_id=int(score_row["iteration_id"]),
                computed_at=str(score_row["computed_at"] or ""),
                provisional=_coerce_int(score_row["provisional"]) == 1,
                gates_passed=_coerce_int(score_row["gates_passed"]) == 1,
                gate_failures=_parse_json_field(score_row["gate_failures"]),
                hi_compliance_ratio=(
                    float(score_row["hi_compliance_ratio"])
                    if isinstance(score_row["hi_compliance_ratio"], int | float)
                    and not isinstance(score_row["hi_compliance_ratio"], bool)
                    else None
                ),
                hi_breakdown=_parse_json_field(score_row["hi_breakdown"]),
                diagnostics=_parse_json_field(score_row["diagnostics"]),
                notes=(str(score_row["notes"]) if isinstance(score_row["notes"], str) else None),
            )

        return IterationDetail(
            iteration_id=int(iter_row["iteration_id"]),
            started_at=str(iter_row["started_at"] or ""),
            ended_at=(iter_row["ended_at"] if isinstance(iter_row["ended_at"], str) else None),
            seed_issues=_parse_seed_issues(iter_row["seed_issues"]),
            notes=iter_row["notes"] if isinstance(iter_row["notes"], str) else None,
            factory_version=(
                iter_row["factory_version"]
                if isinstance(iter_row["factory_version"], str)
                else None
            ),
            target_version=(
                iter_row["target_version"] if isinstance(iter_row["target_version"], str) else None
            ),
            governance_sha=(
                iter_row["governance_sha"] if isinstance(iter_row["governance_sha"], str) else None
            ),
            parent_iteration_id=(
                iter_row["parent_iteration_id"]
                if isinstance(iter_row["parent_iteration_id"], int)
                and not isinstance(iter_row["parent_iteration_id"], bool)
                else None
            ),
            aggregates=aggregates,
            score=score,
        )
    finally:
        conn.close()


def _coerce_int(v: Any) -> int:
    """Return ``v`` as int if it's a plain int (not bool), else 0."""
    if isinstance(v, int) and not isinstance(v, bool):
        return v
    return 0


def _coerce_float(v: Any) -> float:
    """Return ``v`` as float if it's a plain int/float, else 0.0."""
    if isinstance(v, int | float) and not isinstance(v, bool):
        return float(v)
    return 0.0
