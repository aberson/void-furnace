"""Integration test through the production caller ``main()``.

The workspace code-quality rule requires a new component be exercised end-to-end
through its production entry point, not only via unit tests of its parts. This
drives the whole harness -- build the labeled set, run the deterministic judge,
score, and print the report -- exactly as ``python -m scripts.readiness_bench``
does.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.readiness_bench.__main__ import main
from scripts.readiness_bench.labeled_set import STATE_DB_ENV


def test_main_deterministic_returns_zero_and_prints_accuracy(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # Force NO history cases regardless of run host: the substrate has a real
    # state DB at the default path, so point VF_STATE_DB at a nonexistent file
    # to pin the labeled set to the 8 offline cases (4 canonical + 4 authored).
    monkeypatch.setenv(STATE_DB_ENV, str(tmp_path / "nonexistent-state.db"))

    rc = main(["--judge", "deterministic"])

    assert rc == 0
    out = capsys.readouterr().out
    assert "judge=deterministic" in out
    # The deterministic judge scores every offline case correctly.
    assert "Accuracy: 8 / 8 = 1.00" in out
    assert "Confusion: none" in out
