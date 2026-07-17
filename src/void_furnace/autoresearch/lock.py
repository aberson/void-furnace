"""Autoresearch lock primitive (Phase N Step N2).

Single-row mutex on the `autoresearch_lock` SQLite table. Coordinates
between the systemd-spawned factory tick and the operator-spawned
autoresearch CLI subprocess. When held by anyone, the factory's
``orchestrator._tick_inner`` skips its tick cleanly with
``decision="autoresearch-held"``.

This lock is SEPARATE from KDD-9's per-tick lockfile (the on-disk
``tick.pid`` file that serializes overlapping factory ticks); the two
locks guard different shared resources and have no interaction
(plan §6.2).

Semantics:

- ``acquire(state, holder)`` is idempotent if the holder is the same;
  raises :class:`LockHeldError` if a DIFFERENT holder owns it.
- ``release(state, holder)`` is a no-op if no row exists OR if the row
  is held by a different holder; we do NOT raise on a foreign release
  because the other holder will detect that themselves on their next
  acquire attempt.
- ``is_held(state)`` returns the current holder name or ``None``.

No TTL at v1: the autoresearch loop's try/finally releases on exit. If
the operator's CLI subprocess crashes leaving a stale row, the operator
clears it via the autoresearch-pause / autoresearch-resume launcher
flow (wired in N8/N9).
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import UTC, datetime

from void_furnace.state import State

logger = logging.getLogger(__name__)


class LockHeldError(Exception):
    """Raised by :func:`acquire` when the lock is held by a DIFFERENT holder."""

    def __init__(self, holder: str) -> None:
        super().__init__(f"autoresearch lock already held by {holder!r}")
        self.holder = holder


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def acquire(state: State, holder: str) -> None:
    """Acquire the autoresearch lock for ``holder``.

    If the lock is unheld, inserts the single mutex row. If already
    held by the same ``holder``, this is idempotent (no-op). If held by
    a different holder, raises :class:`LockHeldError` carrying the
    current holder name.

    All mutations run under ``BEGIN IMMEDIATE`` so a concurrent acquire
    from another connection (e.g. operator CLI vs. the factory tick on
    the same substrate state.db) cannot both win.
    """
    cur = state.conn.cursor()
    try:
        cur.execute("BEGIN IMMEDIATE")
        row = cur.execute("SELECT holder FROM autoresearch_lock LIMIT 1").fetchone()
        if row is not None:
            current_holder: str = row["holder"]
            if current_holder == holder:
                cur.execute("COMMIT")
                return
            cur.execute("ROLLBACK")
            raise LockHeldError(current_holder)
        cur.execute(
            "INSERT INTO autoresearch_lock (holder, acquired_at) VALUES (?, ?)",
            (holder, _now_iso()),
        )
        cur.execute("COMMIT")
    except LockHeldError:
        raise
    except Exception:
        try:
            cur.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def release(state: State, holder: str) -> None:
    """Release the autoresearch lock if it is held by ``holder``.

    Idempotent: a missing row is a no-op, and a row owned by a different
    holder is also a no-op (we do NOT raise -- the other holder will
    detect the conflict themselves on their next :func:`acquire`).
    """
    cur = state.conn.cursor()
    try:
        cur.execute("BEGIN IMMEDIATE")
        cur.execute(
            "DELETE FROM autoresearch_lock WHERE holder = ?",
            (holder,),
        )
        cur.execute("COMMIT")
    except Exception:
        try:
            cur.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def is_held(state: State) -> str | None:
    """Return the current holder name, or ``None`` if the lock is not held."""
    row = state.conn.execute("SELECT holder FROM autoresearch_lock LIMIT 1").fetchone()
    if row is None:
        return None
    holder: str = row["holder"]
    return holder
