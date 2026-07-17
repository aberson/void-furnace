"""Tests for the provisional open-model harness config (Phase OSS Step 7).

OSS7 adds ``harness/v2/`` -- a PROVISIONAL config that routes the
non-coder roles (triage / validator_primary / validator_adversarial /
retro / replay) to OPEN providers, keeping the coder on ``anthropic_cli``
as the documented dev/test bridge until the open agentic coder lands
(Steps 8-12). ``harness/CURRENT`` stays ``v1`` -- v2 is NOT live; the
soak (Step 13) is the gate that promotes the all-open config.

This module proves the contract the plan's "Done when" depends on:

  - v2 LOADS + validates via ``harness.loader`` (prompts + models +
    manifest), exactly as the substrate would load it.
  - every NON-coder role resolves to an OPEN provider
    (ollama / deepseek / openrouter -- NOT anthropic_cli).
  - the CODER resolves to anthropic_cli (the dev/test bridge).
  - v2's fingerprint round-trips (the manifest matches the on-disk files).
  - CURRENT stays v1 (production untouched).

Model IDs are deliberately NOT asserted -- they are provisional
candidates, pinned only after the Step 11 benchmark. Asserting them here
would codify a guess and break the moment the benchmark picks a winner.

Mirrors the temp-harness setup in ``tests/test_harness/test_loader.py``
(``_seed_v1``): the real ``harness/`` tree is the source of truth, copied
into ``tmp_path`` so the test never depends on or mutates the live
``CURRENT`` pointer.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from void_furnace.harness import loader

# Repo root resolved at import time so the test does not rely on cwd.
_REPO_ROOT = Path(__file__).resolve().parents[2]
_HARNESS_DIR = _REPO_ROOT / "harness"
_HARNESS_V2 = _HARNESS_DIR / "v2"

# Providers that count as OPEN (open-weight / local) for the auth-posture
# contract. anthropic_cli (subscription OAuth) is the dev/test bridge and
# is deliberately EXCLUDED -- a non-coder role landing on it would defeat
# the open-model posture this config exists to advance.
_OPEN_PROVIDERS = {"ollama", "deepseek", "openrouter"}

# Every role in v2 EXCEPT the coder must be on an open provider.
_NON_CODER_ROLES = (
    "triage",
    "validator_primary",
    "validator_adversarial",
    "retro",
    "replay",
)


def _seed_v2(tmp_path: Path) -> Path:
    """Copy the whole ``harness/`` tree into ``tmp_path`` and point CURRENT at v2.

    Copies the entire harness dir (not just v2) so the loader's
    ``harness_root`` resolution and any version-listing error path see a
    realistic layout. The CURRENT pointer is overwritten to ``v2`` ONLY
    in the tmp copy -- the real ``harness/CURRENT`` is never touched (a
    separate test asserts it stays ``v1``).
    """
    harness_dir = tmp_path / "harness"
    shutil.copytree(_HARNESS_DIR, harness_dir)
    (harness_dir / loader.CURRENT_POINTER).write_text("v2\n", encoding="utf-8")
    return harness_dir


def test_v2_loads_and_validates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """v2 loads via the loader: prompts + models + manifest all present.

    Asserts the full snapshot is well-formed the way the substrate would
    consume it (load() raises on a missing prompt or malformed manifest).
    """
    harness_dir = _seed_v2(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    snap = loader.load("v2")
    assert snap.version == "v2"
    # All four prompt roles loaded with non-empty bodies (verbatim copies
    # of v1 -- the public snapshot stubs them later via the Step 3 glob).
    assert set(snap.prompts.keys()) == {"triage", "coder", "critic", "retro"}
    for role in ("triage", "coder", "critic", "retro"):
        assert snap.prompts[role], f"role {role} prompt is empty"
    # All six model assignments loaded (split-validator form, like v1).
    assert set(snap.models.keys()) == {
        "triage",
        "coder",
        "validator_primary",
        "validator_adversarial",
        "retro",
        "replay",
    }
    # Manifest is well-formed with a fingerprint block.
    assert snap.manifest["version"] == "v2"
    assert snap.manifest["parent"] == "v1"
    assert {"role_set_hash", "prompts_hash", "models_hash"} <= set(
        snap.manifest["fingerprint"].keys()
    )


def test_non_coder_roles_resolve_to_open_providers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every non-coder role resolves to an OPEN provider (NOT anthropic_cli).

    This is the load-bearing assertion for OSS7: the auth re-posture moves
    the non-coder roles off subscription OAuth onto open providers. Model
    IDs are intentionally NOT checked -- they are provisional candidates
    pinned after the Step 11 benchmark.
    """
    harness_dir = _seed_v2(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    snap = loader.load("v2")
    for role in _NON_CODER_ROLES:
        provider = snap.models[role].provider
        assert provider in _OPEN_PROVIDERS, (
            f"role {role!r} resolves to {provider!r}, expected an open provider "
            f"from {sorted(_OPEN_PROVIDERS)} (non-coder roles must not run on "
            f"anthropic_cli per the Phase OSS auth posture)"
        )
    # validator_adversarial must be on a DIFFERENT open provider than
    # validator_primary, for critic diversity (plan §7 OSS7).
    assert (
        snap.models["validator_adversarial"].provider != snap.models["validator_primary"].provider
    ), "the two validator slots should use different providers for diversity"


def test_coder_resolves_to_anthropic_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The coder stays on anthropic_cli -- the documented dev/test bridge.

    The open agentic coder lands in Steps 8-12; until then the coder runs
    on OAuth. This guard fails loudly if a future edit prematurely flips
    the coder to an open provider in v2 (which would be a Step-12 change,
    not an OSS7 one).
    """
    harness_dir = _seed_v2(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    snap = loader.load("v2")
    assert snap.models["coder"].provider == "anthropic_cli"


def test_v2_fingerprint_round_trips(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The on-disk manifest fingerprint matches a fresh recompute.

    Catches drift between manifest.json and the actual prompts/models on
    disk (e.g. someone edits models.toml but forgets to regenerate the
    manifest). Mirrors how a future autoresearch fork compares fingerprints.
    """
    harness_dir = _seed_v2(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    snap = loader.load("v2")
    models_bytes = (harness_dir / "v2" / "models.toml").read_bytes()
    recomputed = loader.compute_fingerprint(snap.prompts, models_bytes)
    assert recomputed == snap.manifest["fingerprint"], (
        "harness/v2/manifest.json fingerprint drifted from the on-disk "
        "prompts/models -- regenerate the manifest"
    )


def test_current_pointer_stays_v1() -> None:
    """Production invariant: the LIVE harness/CURRENT must remain v1.

    v2 is a provisional config; it must NOT be live until the Step 13 soak
    proves the open loop. Reads the REAL pointer (not the tmp copy) so an
    accidental ``checkout v2`` in this step is caught.
    """
    assert _HARNESS_V2.is_dir(), "harness/v2 should exist (OSS7 deliverable)"
    current = loader.read_current_pointer(_HARNESS_DIR)
    assert current == "v1", (
        f"harness/CURRENT is {current!r}, expected 'v1' -- v2 is provisional and "
        f"MUST NOT be live until the Step 13 soak (production untouched)"
    )
