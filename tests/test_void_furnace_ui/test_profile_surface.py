"""``build_profile_summary`` data-builder tests (Phase FP Step 5).

The Flow-page profile caption is fed by
:func:`model_provenance.build_profile_summary`, which projects the assembled
``FactoryProfile`` down to the caption's fields (name + provider class + judge
count) and re-reads ``harness/CURRENT`` on every call. These tests point the
loader at a copy of the real v1 / v5 harness (so the declared blocks are the
shipped, consistent ones -- the Step 4 guard would otherwise raise on load) and
assert the summary for the two named profiles + the fallback path.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from void_furnace_ui.services.model_provenance import build_profile_summary

_REPO_HARNESS = Path(__file__).resolve().parents[2] / "harness"


def _seed_current(tmp_path: Path, version: str) -> Path:
    """Copy the real ``harness/<version>`` into a tmp harness dir; CURRENT->it."""
    harness_dir = tmp_path / "harness"
    shutil.copytree(_REPO_HARNESS / version, harness_dir / version)
    (harness_dir / "CURRENT").write_text(f"{version}\n", encoding="utf-8")
    return harness_dir


def test_summary_for_robust_v1(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VF_HARNESS_DIR", str(_seed_current(tmp_path, "v1")))
    summary = build_profile_summary()
    assert summary.version == "v1"
    assert summary.name == "robust"
    assert summary.provider_class == "paid"
    assert summary.judge_count == 2


def test_summary_for_local_only_v5(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VF_HARNESS_DIR", str(_seed_current(tmp_path, "v5")))
    summary = build_profile_summary()
    assert summary.version == "v5"
    assert summary.name == "local-only"
    assert summary.provider_class == "local"
    assert summary.judge_count == 1


def test_summary_falls_back_with_no_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing CURRENT degrades to the fallback snapshot (undeclared name)."""
    empty = tmp_path / "harness"
    empty.mkdir()
    monkeypatch.setenv("VF_HARNESS_DIR", str(empty))
    summary = build_profile_summary()
    assert summary.version == "fallback"
    assert summary.name is None  # rendered as "(undeclared)"
