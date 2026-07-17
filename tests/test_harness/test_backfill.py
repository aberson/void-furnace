"""Tests for the M6 harness/v0/ backfill snapshot.

M6 ships a `harness/v0/` directory holding:
- byte-identical copies of the four src/void_furnace/prompts/<role>.md
  files (same as harness/v1/prompts/ -- v0 vs v1 differ only in
  models.toml shape)
- a single-critic models.toml using the unified `[roles.validator]`
  slot (instead of v1's split `validator_primary`/`validator_adversarial`)
- a manifest.json with parent=null, harness_origin="backfill", and a
  fingerprint block computed via `loader.compute_fingerprint`
"""

from __future__ import annotations

from pathlib import Path

import pytest

from void_furnace.harness import loader

_REPO_ROOT = Path(__file__).resolve().parents[2]
_HARNESS_V0 = _REPO_ROOT / "harness" / "v0"
_HARNESS_V1 = _REPO_ROOT / "harness" / "v1"
_SRC_PROMPTS = _REPO_ROOT / "src" / "void_furnace" / "prompts"


# ---------------------------------------------------------------------
# v0 directory shape
# ---------------------------------------------------------------------
#
# D-1 (iter-2 trim): test_v0_directory_exists_with_all_artifacts was
# subsumed by test_v0_loads_via_harness_loader -- the loader cannot
# succeed if the directory / prompts / models.toml / manifest are
# missing. Drop the cheaper, less-meaningful assertion.


def test_v0_loads_via_harness_loader(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """loader.load('v0') must return a fully populated snapshot.

    Drives via VF_HARNESS_DIR pointed at the real repo's harness/ so the
    test exercises the production path with the production artifacts.
    """
    monkeypatch.setenv("VF_HARNESS_DIR", str(_REPO_ROOT / "harness"))
    snap = loader.load("v0")
    assert snap.version == "v0"
    # All four prompts loaded with non-empty bodies.
    assert set(snap.prompts.keys()) == {"triage", "coder", "critic", "retro"}
    for role in snap.prompts:
        assert snap.prompts[role], f"role {role} prompt empty"
    # Single-critic mode: 'validator' is present; the split slots are NOT.
    assert "validator" in snap.models
    assert "validator_primary" not in snap.models
    assert "validator_adversarial" not in snap.models
    # The expected five model roles for v0.
    assert set(snap.models.keys()) == {"triage", "coder", "validator", "retro", "replay"}
    # retro pins ollama / llama3.1:8b -- mirrors V1 behavior.
    assert snap.models["retro"].provider == "ollama"
    assert snap.models["retro"].model_id == "llama3.1:8b"
    # Triage / coder / validator / replay all pin anthropic_cli Sonnet.
    for role in ("triage", "coder", "validator", "replay"):
        assert snap.models[role].provider == "anthropic_cli"
        assert snap.models[role].model_id == "claude-sonnet-4-6"
    # No params block (V1 behavior: adapter defaults).
    for role in snap.models:
        assert snap.models[role].params == {}


# ---------------------------------------------------------------------
# v0 models.toml validates cleanly
# ---------------------------------------------------------------------
#
# D-2 (iter-2 trim): test_v0_models_toml_parses_via_config_helper was a
# duplicate of model-role assertions inside test_v0_loads_via_harness_loader
# (which already calls load() -> load_models_toml() -> _parse_models_toml_str
# and verifies the same key set + shape).


# ---------------------------------------------------------------------
# manifest shape
# ---------------------------------------------------------------------


def test_v0_manifest_has_parent_null_and_backfill_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """parent=null + harness_origin='backfill' are the two manifest
    fields that distinguish v0 from a forked child."""
    monkeypatch.setenv("VF_HARNESS_DIR", str(_REPO_ROOT / "harness"))
    snap = loader.load("v0")
    assert snap.manifest["version"] == "v0"
    assert snap.manifest["parent"] is None
    assert snap.manifest["harness_origin"] == "backfill"
    # git_sha + timestamp captured at backfill time -- presence checked,
    # not content (the SHA changes every commit and the timestamp is
    # frozen at write time).
    assert "git_sha" in snap.manifest
    assert "timestamp" in snap.manifest


def test_v0_manifest_fingerprint_matches_compute_fingerprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The manifest's fingerprint must equal compute_fingerprint() over
    the same files -- a drift here means the manifest was hand-edited
    without recomputing the digest."""
    monkeypatch.setenv("VF_HARNESS_DIR", str(_REPO_ROOT / "harness"))
    snap = loader.load("v0")
    models_bytes = (_HARNESS_V0 / "models.toml").read_bytes()
    computed = loader.compute_fingerprint(snap.prompts, models_bytes)
    assert snap.manifest["fingerprint"] == computed


# ---------------------------------------------------------------------
# R8 byte-identity extension: v0 prompts == src bundled prompts
# ---------------------------------------------------------------------


@pytest.mark.parametrize("role", ["triage", "coder", "critic", "retro"])
def test_v0_prompts_byte_identical_to_src_bundled_copy(role: str) -> None:
    """R8 mitigation extended to v0: harness/v0/prompts/<role>.md MUST
    equal src/void_furnace/prompts/<role>.md byte-for-byte. Same shape
    as the v1 byte-identity test in test_loader.py; without this,
    backfilling v0 from src then editing src would silently de-sync.
    """
    on_disk = (_HARNESS_V0 / "prompts" / f"{role}.md").read_bytes()
    bundled = (_SRC_PROMPTS / f"{role}.md").read_bytes()
    assert on_disk == bundled, (
        f"harness/v0/prompts/{role}.md drifted from src/void_furnace/prompts/{role}.md"
    )


@pytest.mark.parametrize("role", ["triage", "coder", "critic", "retro"])
def test_v0_prompts_byte_identical_to_v1_prompts(role: str) -> None:
    """v0 vs v1 differ in models.toml only -- prompts are byte-identical.
    A drift here means a future edit hit one but not the other; the
    fixture would benefit from making this assertion impossible to
    forget."""
    v0_bytes = (_HARNESS_V0 / "prompts" / f"{role}.md").read_bytes()
    v1_bytes = (_HARNESS_V1 / "prompts" / f"{role}.md").read_bytes()
    assert v0_bytes == v1_bytes, (
        f"harness/v0/prompts/{role}.md drifted from harness/v1/prompts/{role}.md"
    )


# ---------------------------------------------------------------------
# fingerprint determinism (helper-level)
# ---------------------------------------------------------------------


def test_compute_fingerprint_is_stable_across_dict_insertion_order() -> None:
    """role iteration order MUST be sorted alphabetically, not insertion
    order. A Python 3.7+ dict gotcha hides easily otherwise."""
    prompts_a = {"triage": "T", "coder": "C", "critic": "X", "retro": "R"}
    prompts_b = {"retro": "R", "coder": "C", "triage": "T", "critic": "X"}
    models = b"""
[roles.triage]
provider = "anthropic_cli"
model_id = "claude-sonnet-4-6"
"""
    fp_a = loader.compute_fingerprint(prompts_a, models)
    fp_b = loader.compute_fingerprint(prompts_b, models)
    assert fp_a == fp_b


def test_compute_fingerprint_distinguishes_model_role_sets() -> None:
    """Same prompts + same models.toml bytes EXCEPT a different role
    set -> different role_set_hash. v0 (validator) vs v1 (validator_*)
    is the canonical example."""
    prompts = {"triage": "T", "coder": "C", "critic": "X", "retro": "R"}
    v0_models = b"""
[roles.triage]
provider = "anthropic_cli"
model_id = "claude-sonnet-4-6"
[roles.validator]
provider = "anthropic_cli"
model_id = "claude-sonnet-4-6"
"""
    v1_models = b"""
[roles.triage]
provider = "anthropic_cli"
model_id = "claude-sonnet-4-6"
[roles.validator_primary]
provider = "anthropic_cli"
model_id = "claude-sonnet-4-6"
[roles.validator_adversarial]
provider = "anthropic_cli"
model_id = "claude-sonnet-4-6"
"""
    fp_v0 = loader.compute_fingerprint(prompts, v0_models)
    fp_v1 = loader.compute_fingerprint(prompts, v1_models)
    # prompts_hash should match -- prompts are identical.
    assert fp_v0["prompts_hash"] == fp_v1["prompts_hash"]
    # role_set_hash + models_hash should differ.
    assert fp_v0["role_set_hash"] != fp_v1["role_set_hash"]
    assert fp_v0["models_hash"] != fp_v1["models_hash"]
