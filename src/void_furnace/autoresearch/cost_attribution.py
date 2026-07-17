"""Cost-attribution telemetry for autoresearch cycles (Phase N Step N3).

Each operator-triggered ``autoresearch-propose`` cycle inserts one
``autoresearch_iteration`` row via :func:`start` (status='active',
ended_at=NULL); on cycle exit :func:`end` finalizes the row with
``ended_at`` + ``status`` + ``total_usd``. The integer id returned by
:func:`start` is threaded into :meth:`void_furnace.cost.CostLedger.record`
via the ``autoresearch_iteration_id`` kwarg so per-call cost rows in
``cost_ledger.jsonl`` carry the cycle attribution.

:func:`daily_spent` reads the JSONL ledger directly (not the SQLite
table). The SQLite row tracks per-cycle lifecycle + summary; the JSONL
file is the source of truth for the rolling 24h sum that the N5
promotion gate consults to enforce the $5/day cap.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

from void_furnace.state import State

logger = logging.getLogger(__name__)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def start(state: State) -> int:
    """Insert a fresh autoresearch_iteration row; return its id.

    Initial shape: ``started_at=now``, ``ended_at=NULL``,
    ``status='active'``, ``total_usd=0``. SQLite auto-assigns the
    INTEGER PRIMARY KEY via ROWID semantics so successive calls return
    monotonically-increasing ids.
    """
    cur = state.conn.cursor()
    try:
        cur.execute("BEGIN IMMEDIATE")
        cur.execute(
            "INSERT INTO autoresearch_iteration (started_at, ended_at, status, total_usd) "
            "VALUES (?, NULL, 'active', 0)",
            (_now_iso(),),
        )
        rowid = cur.lastrowid
        cur.execute("COMMIT")
    except Exception:
        cur.execute("ROLLBACK")
        raise
    if rowid is None:  # pragma: no cover -- sqlite always returns lastrowid here
        raise RuntimeError("INSERT did not produce a rowid")
    return int(rowid)


def end(
    state: State,
    autoresearch_iteration_id: int,
    status: str,
    total_usd: float,
) -> None:
    """Finalize an autoresearch_iteration row.

    Sets ``ended_at=now``, ``status=status``, ``total_usd=total_usd``.
    Canonical ``status`` values are ``'completed'``, ``'rejected'``,
    ``'failed'`` (free-form ``str`` rather than ``Literal`` so the v1
    proposer can evolve the taxonomy without a schema change).

    Idempotent overwrite semantics: calling :func:`end` on an already-
    ended row UPDATES the row in place (ended_at is re-stamped,
    status/total_usd replaced). Raises :class:`ValueError` if no row
    matches ``autoresearch_iteration_id``.
    """
    cur = state.conn.cursor()
    try:
        cur.execute("BEGIN IMMEDIATE")
        cur.execute(
            "UPDATE autoresearch_iteration "
            "SET ended_at = ?, status = ?, total_usd = ? "
            "WHERE id = ?",
            (_now_iso(), status, total_usd, autoresearch_iteration_id),
        )
        updated = cur.rowcount
        cur.execute("COMMIT")
    except Exception:
        cur.execute("ROLLBACK")
        raise
    if updated == 0:
        raise ValueError(f"no such autoresearch_iteration: {autoresearch_iteration_id}")


def daily_spent(state: State, ledger_path: Path) -> float:
    """Sum ``usd_signal`` from autoresearch rows in the last 24h.

    Walks ``ledger_path`` JSONL, filtering for rows whose
    ``autoresearch_iteration_id`` is present (non-null) AND whose
    ``ts`` is within ``now - 24h``. Tolerates:

    - missing file (returns 0.0),
    - malformed JSON lines (skips + logs WARNING),
    - rows without the ``autoresearch_iteration_id`` field (treated as
      factory rows, not zero-attributed autoresearch rows),
    - rows with an unparseable ``ts`` field (skipped).

    The ``state`` arg is accepted for API symmetry with :func:`start` /
    :func:`end` and to allow a future SQLite-backed implementation
    without breaking callers; the v1 body reads only the JSONL file.
    """
    del state  # reserved for future SQLite-backed sum; see docstring.
    if not ledger_path.exists():
        return 0.0
    cutoff = datetime.now(UTC) - timedelta(hours=24)
    total = 0.0
    with ledger_path.open("r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError as exc:
                logger.warning(
                    "cost_attribution.daily_spent_malformed_line",
                    extra={"error": str(exc)},
                )
                continue
            if not isinstance(obj, dict):
                continue
            ar_id = obj.get("autoresearch_iteration_id")
            if ar_id is None:
                continue
            ts = obj.get("ts")
            if not isinstance(ts, str):
                continue
            try:
                dt = datetime.fromisoformat(ts)
            except ValueError:
                continue
            if dt.astimezone(UTC) <= cutoff:
                continue
            signal = obj.get("usd_signal")
            if isinstance(signal, int | float) and not isinstance(signal, bool):
                total += float(signal)
    return total
