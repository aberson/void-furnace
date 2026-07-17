"""Tests for the all-open harness config (Phase OSS Step 12).

OSS12 adds ``harness/v3/`` -- the first config that routes *every* role,
**including the coder**, to an OPEN provider, pinned from the Step 11
per-role benchmark (``documentation/investigations/open-model-benchmark.md``).
v3 is the config the Step 13 substrate soak runs with
``CLAUDE_CODE_OAUTH_TOKEN`` unset to prove the loop runs entirely on open
models. ``harness/CURRENT`` stays ``v1`` -- v3 is NOT live; the soak is the
gate that decides whether it is ever promoted.

This module proves the contract the plan's Step 12 "Done when" depends on:

  - v3 LOADS + validates via ``harness.loader`` (prompts + models + manifest).
  - EVERY role -- including the coder -- resolves to an OPEN provider
    (ollama / ollama_agentic / deepseek / openrouter -- NOT anthropic_cli).
  - the CODER resolves specifically to ``ollama_agentic`` (the Step 9 open
    agentic adapter) -- the load-bearing Step 12 flip away from the v2
    dev/test bridge.
  - the two validator slots use different model_ids for critic diversity.
  - v3's fingerprint round-trips (manifest matches the on-disk files) -- the
    regression guard for "edited models.toml but forgot to regenerate the
    manifest".
  - CURRENT stays v1 (production untouched).

Mirrors ``tests/test_harness/test_open_model_config.py`` (the v2 analogue):
the real ``harness/`` tree is copied into ``tmp_path`` so the test never
depends on or mutates the live ``CURRENT`` pointer.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from void_furnace.harness import loader

# Repo root resolved at import time so the test does not rely on cwd.
_REPO_ROOT = Path(__file__).resolve().parents[2]
_HARNESS_DIR = _REPO_ROOT / "harness"

# Providers that count as OPEN (open-weight / local) for the all-open
# contract. anthropic_cli (subscription OAuth) is the dev/test bridge and is
# deliberately EXCLUDED -- ANY role landing on it would defeat the all-open
# posture v3 exists to prove. ollama_agentic is the Step 9 open agentic coder.
_OPEN_PROVIDERS = {"ollama", "ollama_agentic", "deepseek", "openrouter"}

# Every role v3 assigns. Unlike v2, the coder is in the open set too.
_ALL_ROLES = (
    "triage",
    "coder",
    "validator_primary",
    "validator_adversarial",
    "retro",
    "replay",
)


def _seed_v3(tmp_path: Path) -> Path:
    """Copy the whole ``harness/`` tree into ``tmp_path`` and point CURRENT at v3.

    Copies the entire harness dir (not just v3) so the loader's
    ``harness_root`` resolution sees a realistic layout. The CURRENT pointer
    is overwritten to ``v3`` ONLY in the tmp copy -- the real
    ``harness/CURRENT`` is never touched (a separate test asserts it stays
    ``v1``).
    """
    harness_dir = tmp_path / "harness"
    shutil.copytree(_HARNESS_DIR, harness_dir)
    (harness_dir / loader.CURRENT_POINTER).write_text("v3\n", encoding="utf-8")
    return harness_dir


def test_v3_loads_and_validates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """v3 loads via the loader: prompts + models + manifest all present."""
    harness_dir = _seed_v3(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    snap = loader.load("v3")
    assert snap.version == "v3"
    # All four prompt roles loaded with non-empty bodies (verbatim copies of
    # v1/v2 -- v3 changes model assignments, not prompts).
    assert set(snap.prompts.keys()) == {"triage", "coder", "critic", "retro"}
    for role in ("triage", "coder", "critic", "retro"):
        assert snap.prompts[role], f"role {role} prompt is empty"
    # All six model assignments loaded (split-validator form, like v1/v2).
    assert set(snap.models.keys()) == set(_ALL_ROLES)
    assert snap.manifest["version"] == "v3"
    assert snap.manifest["parent"] == "v2"
    assert {"role_set_hash", "prompts_hash", "models_hash"} <= set(
        snap.manifest["fingerprint"].keys()
    )


def test_all_roles_resolve_to_open_providers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """EVERY role -- including the coder -- resolves to an OPEN provider.

    This is the load-bearing assertion for OSS12: the all-open config must
    have ZERO roles on anthropic_cli so the Step 13 soak can run with
    ``CLAUDE_CODE_OAUTH_TOKEN`` unset and no role falls back to OAuth.
    """
    harness_dir = _seed_v3(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    snap = loader.load("v3")
    for role in _ALL_ROLES:
        provider = snap.models[role].provider
        assert provider in _OPEN_PROVIDERS, (
            f"role {role!r} resolves to {provider!r}, expected an open provider "
            f"from {sorted(_OPEN_PROVIDERS)} (the all-open v3 config must not "
            f"run any role on anthropic_cli)"
        )


def test_coder_resolves_to_ollama_agentic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The coder flips to ``ollama_agentic`` -- the Step 9 open agentic adapter.

    Inverse of the v2 guard (``test_coder_resolves_to_anthropic_cli``): v3 is
    where the coder leaves the OAuth dev/test bridge. Fails loudly if a future
    edit reverts the coder to a non-agentic or closed provider.
    """
    harness_dir = _seed_v3(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    snap = loader.load("v3")
    assert snap.models["coder"].provider == "ollama_agentic", (
        "v3's coder must run on the open agentic adapter (ollama_agentic), "
        "not the anthropic_cli bridge -- that flip is the point of Step 12"
    )


def test_validator_slots_use_different_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The two validator slots use different (provider, model_id) for diversity.

    v1 achieved critic diversity via different providers (anthropic_cli vs
    deepseek). In the all-open v3 both are local ollama, so diversity is by
    model family/id (qwen vs llama) -- still a genuinely different critic.
    """
    harness_dir = _seed_v3(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    snap = loader.load("v3")
    primary = snap.models["validator_primary"]
    adversarial = snap.models["validator_adversarial"]
    assert (primary.provider, primary.model_id) != (
        adversarial.provider,
        adversarial.model_id,
    ), "the two validator slots should use different models for critic diversity"


def test_v3_fingerprint_round_trips(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The on-disk manifest fingerprint matches a fresh recompute.

    Catches drift between manifest.json and the actual prompts/models on disk
    -- exactly the "edited models.toml but forgot to regenerate the manifest"
    failure mode that v3's construction had to handle.
    """
    harness_dir = _seed_v3(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    snap = loader.load("v3")
    models_bytes = (harness_dir / "v3" / "models.toml").read_bytes()
    recomputed = loader.compute_fingerprint(snap.prompts, models_bytes)
    assert recomputed == snap.manifest["fingerprint"], (
        "harness/v3/manifest.json fingerprint drifted from the on-disk "
        "prompts/models -- regenerate the manifest"
    )


def test_current_pointer_stays_v1() -> None:
    """Production invariant: the LIVE harness/CURRENT must remain v1.

    v3 is the all-open soak candidate; it must NOT be live until the Step 13
    soak proves the open loop. Reads the REAL pointer (not the tmp copy) so a
    premature ``harness checkout v3`` is caught here.
    """
    current = (_HARNESS_DIR / loader.CURRENT_POINTER).read_text(encoding="utf-8").strip()
    assert current == "v1", (
        f"harness/CURRENT is {current!r}, expected 'v1' -- v3 must not be "
        f"checked out as live until the Step 13 substrate soak proves it"
    )
