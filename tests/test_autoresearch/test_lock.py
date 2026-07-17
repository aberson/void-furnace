"""Tests for void_furnace.autoresearch.lock (Phase N Step N2)."""

from __future__ import annotations

from pathlib import Path

import pytest

from void_furnace.autoresearch import lock as ar_lock
from void_furnace.autoresearch.lock import LockHeldError
from void_furnace.state import State


def test_acquire_happy_path(tmp_path: Path) -> None:
    """A single acquire claims the lock; is_held returns the holder."""
    with State(tmp_path / "state.db") as state:
        assert ar_lock.is_held(state) is None
        ar_lock.acquire(state, "autoresearch")
        assert ar_lock.is_held(state) == "autoresearch"


def test_acquire_same_holder_is_idempotent(tmp_path: Path) -> None:
    """Re-acquiring with the same holder is a no-op, not an error."""
    with State(tmp_path / "state.db") as state:
        ar_lock.acquire(state, "autoresearch")
        # Second call must not raise.
        ar_lock.acquire(state, "autoresearch")
        assert ar_lock.is_held(state) == "autoresearch"
        # And only one row exists (single-row mutex invariant).
        rows = state.conn.execute("SELECT COUNT(*) FROM autoresearch_lock").fetchone()
        assert rows[0] == 1


def test_acquire_different_holder_raises_lock_held_error(tmp_path: Path) -> None:
    """A different holder attempting acquire raises LockHeldError with current holder attached."""
    with State(tmp_path / "state.db") as state:
        ar_lock.acquire(state, "autoresearch")
        with pytest.raises(LockHeldError) as excinfo:
            ar_lock.acquire(state, "operator-paused")
        assert excinfo.value.holder == "autoresearch"
        # Lock still held by original holder.
        assert ar_lock.is_held(state) == "autoresearch"


def test_release_clears_lock(tmp_path: Path) -> None:
    """acquire then release leaves is_held() returning None."""
    with State(tmp_path / "state.db") as state:
        ar_lock.acquire(state, "autoresearch")
        ar_lock.release(state, "autoresearch")
        assert ar_lock.is_held(state) is None


def test_release_by_non_holder_is_noop(tmp_path: Path) -> None:
    """release(B) when A holds the lock leaves A's row intact."""
    with State(tmp_path / "state.db") as state:
        ar_lock.acquire(state, "A")
        # Foreign release: must NOT raise; lock remains held by A.
        ar_lock.release(state, "B")
        assert ar_lock.is_held(state) == "A"


def test_release_when_not_held_is_noop(tmp_path: Path) -> None:
    """release() with no prior acquire is a clean no-op."""
    with State(tmp_path / "state.db") as state:
        # No acquire. release must not raise.
        ar_lock.release(state, "autoresearch")
        assert ar_lock.is_held(state) is None


def test_is_held_returns_none_on_empty(tmp_path: Path) -> None:
    """Fresh State has no lock row; is_held returns None."""
    with State(tmp_path / "state.db") as state:
        assert ar_lock.is_held(state) is None


def test_lock_held_error_carries_holder_message(tmp_path: Path) -> None:
    """LockHeldError stringifies with the current holder for operator UX."""
    with State(tmp_path / "state.db") as state:
        ar_lock.acquire(state, "autoresearch")
        with pytest.raises(LockHeldError) as excinfo:
            ar_lock.acquire(state, "operator-paused")
        assert "autoresearch" in str(excinfo.value)
