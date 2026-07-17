"""Profile consistency guard (Phase FP Step 4).

``validate_profile`` asserts a harness's DECLARED ``profile`` block matches its
ASSEMBLED reality, raising a stable :class:`ProfileDriftError` on drift, and is
wired into the load path (``loader.load``). These tests assert:

- every real version (v0-v5) PASSES the guard (no false positives);
- a manifest whose declared ``judges`` / ``provider_class`` / ``name`` disagrees
  with ``models.toml`` RAISES ``ProfileDriftError`` at load time;
- an UNdeclared manifest (no ``profile`` block) is NOT treated as drift;
- on the live tick, ``current()`` degrades a drifted harness to the R8 safe
  fallback (fails safe) rather than crashing;
- the error is a ``ValueError`` carrying the stable ``VF_PROFILE_DRIFT`` code.
"""

from __future__ import annotations

import json
import logging
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from void_furnace.harness import loader
from void_furnace.harness.profile import (
    ProfileDriftError,
    assemble_profile,
    validate_profile,
)

_REPO_HARNESS = Path(__file__).resolve().parents[2] / "harness"
_ALL_VERSIONS = ("v0", "v1", "v2", "v3", "v4", "v5")


def _seed_version(tmp_path: Path, version: str) -> Path:
    """Copy the real ``harness/<version>`` into a tmp harness dir; CURRENT->it."""
    harness_dir = tmp_path / "harness"
    shutil.copytree(_REPO_HARNESS / version, harness_dir / version)
    (harness_dir / loader.CURRENT_POINTER).write_text(f"{version}\n", encoding="utf-8")
    return harness_dir


def _mutate_profile(
    harness_dir: Path, version: str, mutate: Callable[[dict[str, Any]], object]
) -> None:
    """Read <version>/manifest.json, apply ``mutate`` to its dict, write it back."""
    path = harness_dir / version / "manifest.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    mutate(data)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# No false positives: every shipped version passes.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("version", _ALL_VERSIONS)
def test_real_version_passes_the_guard(version: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """load() (which now validates) succeeds for every real v0-v5 harness."""
    monkeypatch.setenv("VF_HARNESS_DIR", str(_REPO_HARNESS))
    snapshot = loader.load(version)  # would raise ProfileDriftError on drift
    # validate_profile is idempotent and also passes when called directly.
    validate_profile(assemble_profile(snapshot), snapshot)


# ---------------------------------------------------------------------------
# Drift raises at load time.
# ---------------------------------------------------------------------------


def test_declared_judges_disagreement_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """v1 is dual-critic; declaring 1 judge must raise (the Done-when case)."""
    harness_dir = _seed_version(tmp_path, "v1")
    _mutate_profile(harness_dir, "v1", lambda d: d["profile"].__setitem__("judges", ["validator"]))
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    with pytest.raises(ProfileDriftError) as exc:
        loader.load("v1")
    assert "judges" in str(exc.value)
    assert ProfileDriftError.CODE in str(exc.value)


def test_declared_provider_class_disagreement_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """v5 is all-local; declaring it 'paid' must raise."""
    harness_dir = _seed_version(tmp_path, "v5")
    _mutate_profile(harness_dir, "v5", lambda d: d["profile"].__setitem__("provider_class", "paid"))
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    with pytest.raises(ProfileDriftError) as exc:
        loader.load("v5")
    assert "provider_class" in str(exc.value)


def test_missing_name_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness_dir = _seed_version(tmp_path, "v1")
    _mutate_profile(harness_dir, "v1", lambda d: d["profile"].__setitem__("name", ""))
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    with pytest.raises(ProfileDriftError) as exc:
        loader.load("v1")
    assert "name" in str(exc.value)


def test_multiple_disagreements_are_all_reported_in_one_raise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The guard accumulates every mismatch and reports them together.

    v1 is paid dual-critic; declaring it local single-critic disagrees on BOTH
    provider_class and judges -- one raise must name both (a future short-circuit
    that raised on the first problem would regress this).
    """
    harness_dir = _seed_version(tmp_path, "v1")

    def _wreck(d: dict[str, Any]) -> None:
        d["profile"]["provider_class"] = "local"
        d["profile"]["judges"] = ["validator"]

    _mutate_profile(harness_dir, "v1", _wreck)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    with pytest.raises(ProfileDriftError) as exc:
        loader.load("v1")
    message = str(exc.value)
    assert "provider_class" in message
    assert "judges" in message


# ---------------------------------------------------------------------------
# Undeclared / malformed is NOT a crash.
# ---------------------------------------------------------------------------


def test_undeclared_profile_block_is_not_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A manifest with no ``profile`` block loads fine (fork case)."""
    harness_dir = _seed_version(tmp_path, "v1")
    _mutate_profile(harness_dir, "v1", lambda d: d.pop("profile", None))
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    snapshot = loader.load("v1")  # no raise
    assert snapshot.profile.name is None
    # validate_profile is a no-op on an undeclared snapshot.
    validate_profile(assemble_profile(snapshot), snapshot)


def test_non_dict_profile_block_is_not_a_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shape-wrong (truthy non-dict) ``profile`` block degrades safely.

    A hand-edited / forked ``"profile": "oops"`` must NOT raise AttributeError
    (which ``current()`` does not catch → would crash the tick). Assembly treats
    a non-dict block as absent, so load() succeeds and current() does not crash.
    """
    harness_dir = _seed_version(tmp_path, "v1")
    _mutate_profile(harness_dir, "v1", lambda d: d.__setitem__("profile", "oops"))
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    snapshot = loader.load("v1")  # no AttributeError, no ProfileDriftError
    assert snapshot.profile.name is None
    assert loader.current().version == "v1"  # tick does not crash


# ---------------------------------------------------------------------------
# Fail-safe on the live tick: current() degrades to the R8 fallback.
# ---------------------------------------------------------------------------


def test_current_degrades_to_fallback_on_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A drifted CURRENT harness must NOT crash the tick -- current() falls back.

    ProfileDriftError subclasses ValueError, which current() already catches to
    synthesize the R8 catastrophe fallback (all-Claude single-critic), logging a
    warning. So a mis-described harness fails safe instead of running mis-described
    or crashing -- AND the warning carries the greppable code so the silent
    fallback is visible in journalctl (a silent degrade with no log is the
    operability regression this asserts against).
    """
    harness_dir = _seed_version(tmp_path, "v1")
    _mutate_profile(harness_dir, "v1", lambda d: d["profile"].__setitem__("judges", ["validator"]))
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    with caplog.at_level(logging.WARNING, logger="void_furnace.harness.loader"):
        snapshot = loader.current()
    assert snapshot.version == loader.FALLBACK_VERSION
    # The fallback WARNING names the drift + carries the stable code.
    assert "load_failed" in caplog.text
    assert ProfileDriftError.CODE in caplog.text


# ---------------------------------------------------------------------------
# Error contract.
# ---------------------------------------------------------------------------


def test_profile_drift_error_is_valueerror_with_stable_code() -> None:
    assert issubclass(ProfileDriftError, ValueError)
    assert ProfileDriftError.CODE == "VF_PROFILE_DRIFT"
