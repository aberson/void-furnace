"""Declared profile blocks + loader accessors (Phase FP Step 3).

Step 3 adds a ``profile`` block (``name`` + ``provider_class`` + ``judges``) to
every ``harness/v*/manifest.json`` and the ``current_profile()`` /
``HarnessSnapshot.profile`` accessors. These tests assert:

- every real version (v0-v5) declares a well-formed block;
- the DECLARED block agrees with the ASSEMBLED reality (name populated,
  ``declared_provider_class == provider_class``, declared judges == assembled
  panel roles) -- this both validates the hand-classified blocks AND previews the
  Step 4 consistency guard;
- the loader accessors (``current_profile`` + the ``profile`` property) work and
  re-read CURRENT;
- the public exports resolve from ``void_furnace.harness``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from void_furnace.harness import (
    FactoryProfile,
    assemble_profile,
    current_profile,
    load,
)

# The six real on-disk versions and their EXPECTED declared classification.
_EXPECTED: dict[str, tuple[str, str, int]] = {
    # version: (name, provider_class, judge_count)
    "v0": ("claude-solo", "paid", 1),
    "v1": ("robust", "paid", 2),
    "v2": ("open-noncoder", "paid", 2),
    "v3": ("all-ollama", "local", 2),
    "v4": ("all-llamacpp", "local", 2),
    "v5": ("local-only", "local", 1),
}


def _repo_harness_dir() -> Path:
    """Resolve ``<repo>/harness`` relative to this test file."""
    # tests/test_harness/test_profile_declared.py -> parents[2] == <repo>/.
    return Path(__file__).resolve().parents[2] / "harness"


@pytest.fixture(autouse=True)
def _point_at_repo_harness(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VF_HARNESS_DIR", str(_repo_harness_dir()))


@pytest.mark.parametrize("version", sorted(_EXPECTED))
def test_declared_block_agrees_with_assembled_reality(version: str) -> None:
    """Each version's declared profile block matches what the loader assembles."""
    name, provider_class, judge_count = _EXPECTED[version]
    snapshot = load(version)

    # The manifest carries the declared block.
    declared = snapshot.manifest["profile"]
    assert declared["name"] == name
    assert declared["provider_class"] == provider_class
    assert set(declared["judges"]) == {j.role for j in assemble_profile(snapshot).judge_panel}

    # The assembled profile surfaces the declared name + agreeing classes.
    profile = snapshot.profile
    assert profile.name == name
    assert profile.provider_class == provider_class
    assert profile.declared_provider_class == provider_class  # declared agrees
    assert profile.judge_count == judge_count


def test_snapshot_profile_property_round_trips() -> None:
    """``HarnessSnapshot.profile`` assembles the same object shape as the helper."""
    snapshot = load("v1")
    via_property = snapshot.profile
    via_helper = assemble_profile(snapshot)
    assert isinstance(via_property, FactoryProfile)
    assert via_property.name == via_helper.name == "robust"
    assert via_property.judge_count == via_helper.judge_count == 2


def test_current_profile_reads_the_active_version() -> None:
    """``current_profile()`` assembles whatever version ``CURRENT`` points at.

    Asserts against the live pointer (not a hardcoded ``"v1"``) so a local
    ``harness checkout`` doesn't make this brittle -- the guarantee under test is
    "reads CURRENT", not "is v1". The declared name is then cross-checked against
    that version's expected classification.
    """
    from void_furnace.harness import loader

    active = loader.read_current_pointer(loader.harness_root())
    assert active is not None, "harness/CURRENT must resolve a version"

    profile = current_profile()
    assert profile.version == active
    expected_name, expected_class, _ = _EXPECTED[active]
    assert profile.name == expected_name
    assert profile.provider_class == expected_class


def test_harness_package_exports_profile_surface() -> None:
    """The Step 3 public surface is importable from ``void_furnace.harness``."""
    import void_furnace.harness as harness

    for name in ("FactoryProfile", "assemble_profile", "current_profile"):
        assert name in harness.__all__
        assert hasattr(harness, name)
