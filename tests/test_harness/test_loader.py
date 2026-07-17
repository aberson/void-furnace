"""Tests for void_furnace.harness.loader (Phase M Step M5).

The loader is the source of truth for "what prompts + models is the
active harness running?" Every prompt-loading site in the factory
(triage / coder / critic / retro) calls ``harness.current().prompt(role)``
on the hot path; this module asserts the behaviours those callers
depend on:

  - load a real on-disk snapshot
  - fall back gracefully when CURRENT is missing or broken
  - never cache across calls (per D12 -- checkout takes effect next tick)
  - prompts on disk under harness/v1/prompts/ are byte-identical to
    the bundled src/void_furnace/prompts/ catastrophe-fallback copies
    (R8 mitigation -- drift fails CI)
"""

from __future__ import annotations

import importlib.resources as resources
import shutil
from pathlib import Path

import pytest

from void_furnace import harness
from void_furnace.harness import loader

# Repo root resolved at import time so tests don't rely on cwd. The
# byte-identity regression test pins the source of truth.
_REPO_ROOT = Path(__file__).resolve().parents[2]
_HARNESS_V1 = _REPO_ROOT / "harness" / "v1"
_SRC_PROMPTS = _REPO_ROOT / "src" / "void_furnace" / "prompts"


def _seed_v1(tmp_path: Path) -> Path:
    """Copy harness/v1/ into ``tmp_path / "harness"`` and point CURRENT at it.

    Mirrors what the substrate ships post-M5 so loader.current() resolves
    a real on-disk snapshot.
    """
    harness_dir = tmp_path / "harness"
    target = harness_dir / "v1"
    shutil.copytree(_HARNESS_V1, target)
    (harness_dir / loader.CURRENT_POINTER).write_text("v1\n", encoding="utf-8")
    return harness_dir


# ---------------------------------------------------------------------
# load()
# ---------------------------------------------------------------------


def test_load_v1_reads_prompts_models_and_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness_dir = _seed_v1(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    snap = loader.load("v1")
    assert snap.version == "v1"
    # All four prompt roles loaded with non-empty bodies.
    assert set(snap.prompts.keys()) == {"triage", "coder", "critic", "retro"}
    for role in ("triage", "coder", "critic", "retro"):
        assert snap.prompts[role], f"role {role} prompt is empty"
    # All six model assignments loaded.
    assert set(snap.models.keys()) == {
        "triage",
        "coder",
        "validator_primary",
        "validator_adversarial",
        "retro",
        "replay",
    }
    assert snap.models["validator_adversarial"].provider == "deepseek"
    assert snap.models["coder"].params == {"temperature": 0.0, "max_tokens": 8192}
    # Manifest fields present.
    assert snap.manifest["version"] == "v1"
    assert snap.manifest["parent"] == "v0"
    assert "fingerprint" in snap.manifest
    assert {"role_set_hash", "prompts_hash", "models_hash"} <= set(
        snap.manifest["fingerprint"].keys()
    )


def test_snapshot_prompt_unknown_role_raises_keyerror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness_dir = _seed_v1(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))
    snap = loader.load("v1")
    with pytest.raises(KeyError) as exc_info:
        snap.prompt("validator_primary")  # role has no prompt file
    assert "no prompt for role 'validator_primary'" in str(exc_info.value)


def test_load_unknown_version_raises_filenotfound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness_dir = _seed_v1(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))
    with pytest.raises(FileNotFoundError) as exc_info:
        loader.load("vNOPE")
    assert "vNOPE" in str(exc_info.value)


# ---------------------------------------------------------------------
# current() -- happy path + fallbacks
# ---------------------------------------------------------------------


def test_current_loads_pointer_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness_dir = _seed_v1(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    snap = harness.current()
    assert snap.version == "v1"
    assert "triage" in snap.prompts


def test_current_re_reads_pointer_on_every_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D12: checkout takes effect on next tick. The loader MUST re-read
    CURRENT on every current() call -- no in-process cache.
    """
    harness_dir = _seed_v1(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    snap_v1 = harness.current()
    assert snap_v1.version == "v1"

    # Synthesize a v2 directory (copy of v1) and flip CURRENT.
    shutil.copytree(harness_dir / "v1", harness_dir / "v2")
    (harness_dir / loader.CURRENT_POINTER).write_text("v2\n", encoding="utf-8")

    snap_v2 = harness.current()
    assert snap_v2.version == "v2"


def test_current_falls_back_when_pointer_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Catastrophe fallback: CURRENT missing -> bundled prompts +
    synthesized all-Claude models.toml. The substrate gets a WARNING
    in journalctl so the operator can spot the degraded state.
    """
    harness_dir = tmp_path / "harness"
    harness_dir.mkdir()
    # NO CURRENT file written.
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    with caplog.at_level("WARNING", logger="void_furnace.harness.loader"):
        snap = harness.current()
    assert snap.version == "fallback"
    # Bundled prompts loaded from importlib.resources.
    assert set(snap.prompts.keys()) == {"triage", "coder", "critic", "retro"}
    # Synthesized models.toml: single-critic 'validator' slot (NOT split).
    assert "validator" in snap.models
    assert "validator_primary" not in snap.models
    assert "validator_adversarial" not in snap.models
    # WARNING surfaced.
    assert any("fallback" in r.message for r in caplog.records)


def test_current_falls_back_when_pointer_target_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """CURRENT names a version with no directory -> fallback."""
    harness_dir = tmp_path / "harness"
    harness_dir.mkdir()
    (harness_dir / loader.CURRENT_POINTER).write_text("vGHOST\n", encoding="utf-8")
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    with caplog.at_level("WARNING", logger="void_furnace.harness.loader"):
        snap = harness.current()
    assert snap.version == "fallback"
    assert "validator" in snap.models


def test_current_falls_back_on_malformed_models_toml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A hand-edited / malformed checked-out ``models.toml`` must DEGRADE to
    the R8 fallback snapshot, not crash the tick. ``load_models_toml`` raises
    ``ConfigValidationError`` (a ``ModelsConfigError(RuntimeError)``, NOT a
    ``ValueError``) on a bad config; ``current()`` must catch it like a
    missing/absent CURRENT (the catastrophe-safety contract)."""
    harness_dir = _seed_v1(tmp_path)
    # Corrupt the live v1 config with an unknown provider (passes TOML parse,
    # fails models-config validation -> ConfigValidationError).
    (harness_dir / "v1" / "models.toml").write_text(
        '[roles.triage]\nprovider = "nonsense_provider"\nmodel_id = "x"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    with caplog.at_level("WARNING", logger="void_furnace.harness.loader"):
        snap = harness.current()  # must NOT raise
    assert snap.version == "fallback"
    assert any("load_failed" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------
# R8 byte-identity regression
# ---------------------------------------------------------------------


@pytest.mark.parametrize("role", ["triage", "coder", "critic", "retro"])
def test_v1_prompts_byte_identical_to_src_bundled_copy(role: str) -> None:
    """R8 mitigation: harness/v1/prompts/<role>.md MUST equal
    src/void_furnace/prompts/<role>.md byte-for-byte. The bundled copy
    is the catastrophe fallback; drift between the two would let an
    operator edit one and silently see the other in production.
    """
    on_disk = (_HARNESS_V1 / "prompts" / f"{role}.md").read_bytes()
    bundled = (_SRC_PROMPTS / f"{role}.md").read_bytes()
    # Also assert against the importlib path the fallback actually uses.
    via_resources = resources.files("void_furnace.prompts").joinpath(f"{role}.md").read_bytes()
    assert on_disk == bundled, (
        f"harness/v1/prompts/{role}.md drifted from src/void_furnace/prompts/{role}.md "
        f"-- copy one to match the other"
    )
    assert on_disk == via_resources, (
        f"harness/v1/prompts/{role}.md drifted from the importlib-resources "
        f"view of src/void_furnace/prompts/{role}.md"
    )
