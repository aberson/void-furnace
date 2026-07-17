"""Tests that the harness loader FUNCTIONS against the public stub prompts.

Phase OSS Step 4 (OSS4). The public snapshot ships clearly-marked STUB
prompts in place of the real prompt IP (see ``PROMPTS.md``). The canonical
stub sources live at ``snapshot-stubs/prompts/<role>.md`` and the builder
(``scripts/build-public-snapshot.py``) writes them into the snapshot.

A cloner of the public repo runs the factory with these stubs (or their own
replacements). This module proves the harness loader accepts the stub set:
it builds a temp harness directory whose ``prompts/`` ARE the canonical stub
files, points ``VF_HARNESS_DIR`` at it, and asserts ``loader.load`` /
``harness.current`` load all four ``PROMPT_ROLES`` without error and the
loaded bodies carry the stub marker.

Mirrors the temp-harness setup in ``tests/test_harness/test_loader.py``
(``_seed_v1``) but seeds prompts from the stub sources instead of v1.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from void_furnace import harness
from void_furnace.harness import loader

# Repo root resolved at import time so the test does not rely on cwd.
_REPO_ROOT = Path(__file__).resolve().parents[2]
_STUB_PROMPTS_DIR = _REPO_ROOT / "snapshot-stubs" / "prompts"

# The exact marker every stub carries. Kept in sync with
# scripts/build-public-snapshot.py STUB_PROMPT_MARKER (the canonical stub
# files begin with this line). Contains an em-dash -- this source file is
# UTF-8 without BOM.
_STUB_MARKER = "<!-- STUB PROMPT — real prompt lives in the private origin. See PROMPTS.md. -->"

# A minimal single-critic models.toml (mirrors loader._FALLBACK_MODELS_TOML):
# all-Claude, unified ``validator`` slot so no DeepSeek/OpenRouter credential
# is required. load() passes validate_env=False, so no env var is needed.
_STUB_MODELS_TOML = """
[roles.triage]
provider = "anthropic_cli"
model_id = "claude-sonnet-4-6"

[roles.coder]
provider = "anthropic_cli"
model_id = "claude-sonnet-4-6"

[roles.validator]
provider = "anthropic_cli"
model_id = "claude-sonnet-4-6"

[roles.retro]
provider = "anthropic_cli"
model_id = "claude-sonnet-4-6"

[roles.replay]
provider = "anthropic_cli"
model_id = "claude-sonnet-4-6"
"""


def _seed_stub_harness(tmp_path: Path) -> Path:
    """Build ``tmp_path/harness/vstub`` from the canonical stub prompts.

    Lays out a valid harness version the loader accepts: a ``prompts/``
    dir copied from ``snapshot-stubs/prompts/`` (the four PROMPT_ROLES) +
    a minimal ``models.toml``. Points CURRENT at it. (No manifest.json --
    the loader tolerates its absence per ``_load_manifest``.)
    """
    harness_dir = tmp_path / "harness"
    version_dir = harness_dir / "vstub"
    prompts_dir = version_dir / "prompts"
    prompts_dir.mkdir(parents=True)
    for role in loader.PROMPT_ROLES:
        shutil.copy2(_STUB_PROMPTS_DIR / f"{role}.md", prompts_dir / f"{role}.md")
    (version_dir / "models.toml").write_text(_STUB_MODELS_TOML, encoding="utf-8")
    (harness_dir / loader.CURRENT_POINTER).write_text("vstub\n", encoding="utf-8")
    return harness_dir


def test_canonical_stub_files_exist_for_every_role() -> None:
    """All four PROMPT_ROLES have a canonical stub file starting with the marker."""
    for role in loader.PROMPT_ROLES:
        stub = _STUB_PROMPTS_DIR / f"{role}.md"
        assert stub.is_file(), f"missing canonical stub for role {role!r}: {stub}"
        body = stub.read_text(encoding="utf-8")
        assert body.startswith(_STUB_MARKER), f"stub {role!r} does not start with the marker"


def test_loader_load_accepts_stub_prompts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """loader.load() loads all four roles from a stub harness without error,
    and every loaded body carries the stub marker."""
    harness_dir = _seed_stub_harness(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    snap = loader.load("vstub")
    assert snap.version == "vstub"
    assert set(snap.prompts.keys()) == set(loader.PROMPT_ROLES)
    for role in loader.PROMPT_ROLES:
        body = snap.prompt(role)
        assert body, f"stub prompt for role {role!r} is empty"
        assert _STUB_MARKER in body, f"stub prompt for role {role!r} lost the marker"


def test_current_loads_stub_harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """harness.current() resolves the CURRENT pointer to the stub harness
    and returns functional (marker-bearing) prompt bodies for every role."""
    harness_dir = _seed_stub_harness(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    snap = harness.current()
    assert snap.version == "vstub"
    for role in loader.PROMPT_ROLES:
        assert _STUB_MARKER in snap.prompt(role)


def test_r8_fallback_with_stub_bundled_prompts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """R8 catastrophe fallback functions with stub bundled prompts.

    The R8 fallback reads ``src/void_furnace/prompts/<role>.md`` via
    ``importlib.resources`` -- a FIXED package path the test cannot
    redirect with an env var without monkeypatching importlib internals
    (risky: it would change behavior for the real package under test). So
    rather than swap the real bundled prompts for stubs, this test asserts
    the fallback CODE PATH still loads all four PROMPT_ROLES when CURRENT
    is missing -- the path a stubbed snapshot exercises. In the public
    snapshot those bundled files are themselves stubs (excluded + re-stubbed
    by the builder), so the same code path returns marker-bearing bodies
    there; here it returns the private repo's real bundled prompts, which
    is the safe thing to assert without mutating the installed package.
    """
    harness_dir = tmp_path / "harness"
    harness_dir.mkdir()
    # NO CURRENT pointer -> catastrophe fallback (reads bundled prompts).
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    with caplog.at_level("WARNING", logger="void_furnace.harness.loader"):
        snap = harness.current()
    assert snap.version == "fallback"
    # The R8 path loads all four prompt roles from the bundled package.
    assert set(snap.prompts.keys()) == set(loader.PROMPT_ROLES)
    for role in loader.PROMPT_ROLES:
        assert snap.prompt(role), f"R8 fallback prompt for role {role!r} is empty"
    assert any("fallback" in r.message for r in caplog.records)
