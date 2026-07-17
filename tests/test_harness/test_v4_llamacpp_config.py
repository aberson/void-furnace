"""Tests for the all-llamacpp harness config (Phase OMR Step 7).

OMR7 adds ``harness/v4/`` -- the first config that routes EVERY role to
the LOCAL llama.cpp runtime (llamacpp / llamacpp_agentic), eliminating the
remaining Ollama and OAuth dependencies. Model assignments are the Phase OMR
Step 6 bake-off winners (diff-scored, zero-OAuth, judge=general-35b):

  coder               -> llamacpp_agentic / coder-30b
  triage              -> llamacpp          / general-35b
  validator_primary   -> llamacpp          / general-35b
  validator_adversarial -> llamacpp        / coder-30b  (family diversity)
  retro               -> llamacpp          / general-35b
  replay              -> llamacpp          / general-35b

``harness/CURRENT`` stays ``v1`` -- v4 is NOT live; the Step 16 substrate
soak is the gate that decides whether it is promoted.

This module proves the contract the plan's Step 7 "Done when" depends on:

  - v4 LOADS + validates via ``harness.loader`` (prompts + models + manifest).
  - EVERY role resolves to a llamacpp/llamacpp_agentic provider (zero OAuth).
  - ONLY the coder uses llamacpp_agentic; all others are single-shot llamacpp.
  - The two validator slots use different model_ids for critic diversity.
  - v4's fingerprint round-trips (manifest matches the on-disk files).
  - CURRENT stays v1 (production untouched).

Mirrors ``tests/test_harness/test_all_open_config.py`` (the v3 analogue):
the real ``harness/`` tree is copied into ``tmp_path`` so the test never
depends on or mutates the live ``CURRENT`` pointer.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from void_furnace.harness import loader

_REPO_ROOT = Path(__file__).resolve().parents[2]
_HARNESS_DIR = _REPO_ROOT / "harness"

# Providers that count as llamacpp-local for the all-llamacpp contract.
_LLAMACPP_PROVIDERS = {"llamacpp", "llamacpp_agentic"}

_ALL_ROLES = (
    "triage",
    "coder",
    "validator_primary",
    "validator_adversarial",
    "retro",
    "replay",
)


def _seed_v4(tmp_path: Path) -> Path:
    """Copy the whole ``harness/`` tree into ``tmp_path`` and point CURRENT at v4.

    Copies the entire harness dir so the loader's ``harness_root`` sees a
    realistic layout. The CURRENT pointer is overwritten ONLY in the tmp
    copy -- the real ``harness/CURRENT`` is never touched.
    """
    harness_dir = tmp_path / "harness"
    shutil.copytree(_HARNESS_DIR, harness_dir, ignore=shutil.ignore_patterns("_tmp"))
    (harness_dir / loader.CURRENT_POINTER).write_text("v4\n", encoding="utf-8")
    return harness_dir


def test_v4_loads_and_validates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """v4 loads via the loader: prompts + models + manifest all present."""
    harness_dir = _seed_v4(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    snap = loader.load("v4")
    assert snap.version == "v4"
    assert set(snap.prompts.keys()) == {"triage", "coder", "critic", "retro"}
    for role in ("triage", "coder", "critic", "retro"):
        assert snap.prompts[role], f"role {role} prompt is empty"
    assert set(snap.models.keys()) == set(_ALL_ROLES)
    assert snap.manifest["version"] == "v4"
    assert snap.manifest["parent"] == "v3"
    assert {"role_set_hash", "prompts_hash", "models_hash"} <= set(
        snap.manifest["fingerprint"].keys()
    )


def test_all_roles_resolve_to_llamacpp_providers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """EVERY role routes to a local llama.cpp provider (zero OAuth).

    This is the load-bearing assertion for OMR7: the all-llamacpp config
    must have ZERO roles on anthropic_cli or ollama so the Step 16 soak
    runs fully credential-free on the local llama-server runtime.
    """
    harness_dir = _seed_v4(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    snap = loader.load("v4")
    for role in _ALL_ROLES:
        provider = snap.models[role].provider
        assert provider in _LLAMACPP_PROVIDERS, (
            f"role {role!r} resolves to {provider!r}, expected a llamacpp provider "
            f"from {sorted(_LLAMACPP_PROVIDERS)} (all roles must run on the local "
            f"llama-server runtime -- no OAuth, no Ollama)"
        )


def test_only_coder_uses_agentic_provider(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The coder uses llamacpp_agentic; every other role uses single-shot llamacpp.

    Provider rule: only the coder runs the tool-use loop (llamacpp_agentic).
    All other roles emit verdict/text and must use the single-shot adapter.
    This mirrors the v3 shape where validator_adversarial is ollama (not
    ollama_agentic).
    """
    harness_dir = _seed_v4(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    snap = loader.load("v4")
    assert snap.models["coder"].provider == "llamacpp_agentic", (
        "v4's coder must run on the agentic adapter (llamacpp_agentic)"
    )
    for role in _ALL_ROLES:
        if role == "coder":
            continue
        assert snap.models[role].provider == "llamacpp", (
            f"role {role!r} must use single-shot llamacpp, not "
            f"{snap.models[role].provider!r} -- only the coder uses the agentic adapter"
        )


def test_coder_model_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The coder routes to coder-30b (the Step 6 bake-off winner)."""
    harness_dir = _seed_v4(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    snap = loader.load("v4")
    assert snap.models["coder"].model_id == "coder-30b", (
        "v4's coder must use the coder-30b llama-swap alias "
        "(bake-off mean 3.18 vs general-35b 1.67)"
    )


def test_validator_slots_use_different_model_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The two validator slots use different model_ids for critic diversity.

    v4 achieves diversity within the llamacpp family by assigning
    validator_primary to general-35b and validator_adversarial to
    coder-30b (different model families: VL MoE vs agentic coder).
    """
    harness_dir = _seed_v4(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    snap = loader.load("v4")
    primary = snap.models["validator_primary"]
    adversarial = snap.models["validator_adversarial"]
    assert primary.model_id != adversarial.model_id, (
        "the two validator slots should use different model_ids for critic diversity "
        f"(primary={primary.model_id!r}, adversarial={adversarial.model_id!r})"
    )


def test_v4_fingerprint_round_trips(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The on-disk manifest fingerprint matches a fresh recompute.

    Catches drift between manifest.json and the actual prompts/models on disk.
    """
    harness_dir = _seed_v4(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    snap = loader.load("v4")
    models_bytes = (harness_dir / "v4" / "models.toml").read_bytes()
    recomputed = loader.compute_fingerprint(snap.prompts, models_bytes)
    assert recomputed == snap.manifest["fingerprint"], (
        "harness/v4/manifest.json fingerprint drifted from the on-disk "
        "prompts/models -- regenerate the manifest"
    )


def test_current_pointer_stays_v1() -> None:
    """Production invariant: the LIVE harness/CURRENT must remain v1.

    v4 is the all-llamacpp soak candidate; it must NOT be live until the
    Step 16 soak proves the open loop on the substrate. Reads the REAL
    pointer (not the tmp copy) so a premature ``harness checkout v4`` is
    caught here.
    """
    assert (_HARNESS_DIR / "v4").is_dir(), "harness/v4 should exist (OMR7 deliverable)"
    current = (_HARNESS_DIR / loader.CURRENT_POINTER).read_text(encoding="utf-8").strip()
    assert current == "v1", (
        f"harness/CURRENT is {current!r}, expected 'v1' -- v4 must not be "
        f"checked out as live until the Step 16 substrate soak proves it"
    )
