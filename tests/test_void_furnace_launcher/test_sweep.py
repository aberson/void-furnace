"""Tempfile sweep helper + module-load bootstrap integration test.

Covers bug #92 — orphan ``vf-launcher-*.md`` tempfiles accumulate in
``%TEMP%`` when the operator force-kills the spawned PowerShell window
before the catalog template's ``Remove-Item`` finally block runs. The
sweep at launcher module-load time bounds the leak.
"""

from __future__ import annotations

import ast
import os
import sys
import time
from pathlib import Path

import pytest


def _set_mtime(path: Path, seconds_ago: float) -> None:
    """Backdate ``path``'s mtime by ``seconds_ago``."""
    target = time.time() - seconds_ago
    os.utime(path, (target, target))


def test_sweep_keeps_fresh_file(tmp_path: Path) -> None:
    """Fresh ``vf-launcher-*.md`` (mtime: now) is NOT deleted."""
    from void_furnace_launcher.app import _sweep_stale_tempfiles

    fresh = tmp_path / "vf-launcher-fresh.md"
    fresh.write_text("fresh body", encoding="utf-8")

    unlinked = _sweep_stale_tempfiles(tmp_path, max_age_seconds=3600)

    assert unlinked == 0
    assert fresh.exists()


def test_sweep_deletes_stale_file(tmp_path: Path) -> None:
    """Stale ``vf-launcher-*.md`` (mtime: 2h ago) IS deleted."""
    from void_furnace_launcher.app import _sweep_stale_tempfiles

    stale = tmp_path / "vf-launcher-stale.md"
    stale.write_text("stale body", encoding="utf-8")
    _set_mtime(stale, seconds_ago=7200)

    unlinked = _sweep_stale_tempfiles(tmp_path, max_age_seconds=3600)

    assert unlinked == 1
    assert not stale.exists()


def test_sweep_ignores_non_matching_file(tmp_path: Path) -> None:
    """Non-matching ``other-file.md`` (any mtime) is kept."""
    from void_furnace_launcher.app import _sweep_stale_tempfiles

    other = tmp_path / "other-file.md"
    other.write_text("body", encoding="utf-8")
    _set_mtime(other, seconds_ago=999_999)

    unlinked = _sweep_stale_tempfiles(tmp_path, max_age_seconds=3600)

    assert unlinked == 0
    assert other.exists()


def test_sweep_returns_zero_for_missing_dir(tmp_path: Path) -> None:
    """Missing ``temp_dir`` returns 0, no exception raised."""
    from void_furnace_launcher.app import _sweep_stale_tempfiles

    missing = tmp_path / "does-not-exist"

    unlinked = _sweep_stale_tempfiles(missing)

    assert unlinked == 0


def test_sweep_mixed_returns_only_unlinked_count(tmp_path: Path) -> None:
    """Mixed fresh/stale/non-matching: count only successfully unlinked."""
    from void_furnace_launcher.app import _sweep_stale_tempfiles

    fresh = tmp_path / "vf-launcher-fresh.md"
    fresh.write_text("x", encoding="utf-8")

    stale1 = tmp_path / "vf-launcher-stale-1.md"
    stale1.write_text("x", encoding="utf-8")
    _set_mtime(stale1, seconds_ago=7200)

    stale2 = tmp_path / "vf-launcher-stale-2.md"
    stale2.write_text("x", encoding="utf-8")
    _set_mtime(stale2, seconds_ago=99_999)

    other = tmp_path / "unrelated.txt"
    other.write_text("x", encoding="utf-8")
    _set_mtime(other, seconds_ago=99_999)

    unlinked = _sweep_stale_tempfiles(tmp_path, max_age_seconds=3600)

    assert unlinked == 2
    assert fresh.exists()
    assert not stale1.exists()
    assert not stale2.exists()
    assert other.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only file perms")
def test_sweep_swallows_permission_denied(tmp_path: Path) -> None:
    """Permission-denied unlink: returns count of successful unlinks, no raise.

    On POSIX, clear write+execute on the parent dir so unlink fails. The
    sweep helper must swallow the per-file ``OSError`` and continue.
    """
    from void_furnace_launcher.app import _sweep_stale_tempfiles

    subdir = tmp_path / "locked"
    subdir.mkdir()

    stale = subdir / "vf-launcher-stale.md"
    stale.write_text("x", encoding="utf-8")
    _set_mtime(stale, seconds_ago=7200)

    # Read-only parent: glob still works (read bit on); unlink fails (no write).
    os.chmod(subdir, 0o500)
    try:
        unlinked = _sweep_stale_tempfiles(subdir, max_age_seconds=3600)
    finally:
        # Restore so pytest tmp_path teardown can clean up.
        os.chmod(subdir, 0o700)

    # Either 0 (unlink raised, swallowed) — we just assert no exception
    # propagated and the count is sane (<= 1).
    assert unlinked == 0
    assert stale.exists()


def test_sweep_skips_directory_matching_glob(tmp_path: Path) -> None:
    """A directory named like ``vf-launcher-*.md`` survives the sweep.

    ``Path.glob`` returns directories alongside files when the pattern
    matches a dir name. ``Path.unlink`` on a directory raises
    ``IsADirectoryError`` on POSIX / ``PermissionError`` on Windows —
    both ``OSError`` subclasses. The per-file ``try``/``except OSError``
    must swallow the error so the dir persists and the unlinked count
    does not include it.
    """
    from void_furnace_launcher.app import _sweep_stale_tempfiles

    as_dir = tmp_path / "vf-launcher-as-dir.md"
    as_dir.mkdir()
    _set_mtime(as_dir, seconds_ago=7200)

    unlinked = _sweep_stale_tempfiles(tmp_path, max_age_seconds=3600)

    assert unlinked == 0
    assert as_dir.exists()
    assert as_dir.is_dir()


def test_bootstrap_swallows_oserror(monkeypatch: pytest.MonkeyPatch) -> None:
    """``_bootstrap()`` must never raise — startup-blocking errors are
    worse than a leaked tempfile.
    """
    import void_furnace_launcher.app as app_module

    def explode(*args: object, **kwargs: object) -> int:
        raise OSError("simulated permission failure")

    monkeypatch.setattr(app_module, "_sweep_stale_tempfiles", explode)

    # Must not raise.
    app_module._bootstrap()


def test_module_top_calls_bootstrap() -> None:
    """``app.py``'s module top must invoke ``_bootstrap()`` so the sweep
    runs at launcher startup.

    AST walk so the assertion is reload-safe (importlib.reload would
    overwrite any monkeypatch on the module).
    """
    import void_furnace_launcher.app as app_module

    source = Path(app_module.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)

    top_level_calls = [
        node.value.func.id
        for node in tree.body
        if isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Name)
    ]

    assert "_bootstrap" in top_level_calls, (
        "Expected void_furnace_launcher/app.py module top to call _bootstrap() "
        "so the tempfile sweep runs at launcher startup. "
        f"Found top-level calls: {top_level_calls!r}"
    )
