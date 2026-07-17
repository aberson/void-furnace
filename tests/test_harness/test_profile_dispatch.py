"""Profile-driven dispatch (Phase FP Step 7 / Phase 2).

Step 7 flips ``resolve_validator_slots`` + ``resolve_assignment`` to read the
assembled ``FactoryProfile`` as the dispatch authority. These tests assert the
dispatch MATCHES the profile's declared panel:

- v1 (robust) → the validator slots resolve to the dual-critic panel
  (``validator_primary`` + ``validator_adversarial``);
- v5 (local-only) → the single-critic unified ``validator`` (adversarial None);
- ``resolve_assignment`` returns the profile's per-role assignment WITH params
  intact (byte-identical to ``snapshot.models``, the pre-Step-7 source);
- the R8 fallback path is unchanged (split constants; ``resolve_assignment`` →
  the workflow constant).

Byte-identicality across the two shipped profiles is otherwise guarded by the
untouched ``test_m5_resolver.py`` suite; this file pins the profile-panel↔dispatch
correspondence Step 7 introduces.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from void_furnace.harness import loader
from void_furnace.models.protocol import RoleAssignment

_REPO_HARNESS = Path(__file__).resolve().parents[2] / "harness"

# Arbitrary workflow-constant fallbacks (distinct from any real slot) so a test
# failure that fell through to the fallback would be visible, not masked.
_PRIMARY_FALLBACK = RoleAssignment("anthropic_cli", "fallback-primary")
_ADVERSARIAL_FALLBACK = RoleAssignment("deepseek", "fallback-adversarial")


def _seed_current(tmp_path: Path, version: str) -> Path:
    """Copy the real ``harness/<version>`` into a tmp harness dir; CURRENT->it."""
    harness_dir = tmp_path / "harness"
    shutil.copytree(_REPO_HARNESS / version, harness_dir / version)
    (harness_dir / loader.CURRENT_POINTER).write_text(f"{version}\n", encoding="utf-8")
    return harness_dir


def test_v1_dispatch_is_dual_critic_matching_the_profile_panel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VF_HARNESS_DIR", str(_seed_current(tmp_path, "v1")))
    profile = loader.current_profile()
    assert {j.role for j in profile.judge_panel} == {"validator_primary", "validator_adversarial"}

    primary, adversarial = loader.resolve_validator_slots(_PRIMARY_FALLBACK, _ADVERSARIAL_FALLBACK)
    assert adversarial is not None  # dual-critic
    # Each resolved slot matches the profile's per-role assignment (NOT the fallback).
    assert (primary.provider, primary.model_id) == ("anthropic_cli", "claude-sonnet-4-6")
    assert (adversarial.provider, adversarial.model_id) == ("deepseek", "deepseek-chat")
    assert primary == profile.role_assignments["validator_primary"]
    assert adversarial == profile.role_assignments["validator_adversarial"]


def test_v5_dispatch_is_single_critic_matching_the_profile_panel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VF_HARNESS_DIR", str(_seed_current(tmp_path, "v5")))
    profile = loader.current_profile()
    assert {j.role for j in profile.judge_panel} == {"validator"}

    primary, adversarial = loader.resolve_validator_slots(_PRIMARY_FALLBACK, _ADVERSARIAL_FALLBACK)
    assert adversarial is None  # single-critic
    assert (primary.provider, primary.model_id) == ("llamacpp", "coder-30b")
    assert primary == profile.role_assignments["validator"]


def test_v0_dispatch_is_single_critic_matching_the_profile_panel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """v0 (the all-Claude / DeepSeek-outage rollback) routes single-critic.

    v0 ships the unified ``validator`` slot on ``anthropic_cli``. This is the
    critical rollback path (``harness checkout v0`` when DeepSeek is down), so the
    profile-panel↔dispatch correspondence must hold for it too, not just v5.
    """
    monkeypatch.setenv("VF_HARNESS_DIR", str(_seed_current(tmp_path, "v0")))
    profile = loader.current_profile()
    assert {j.role for j in profile.judge_panel} == {"validator"}

    primary, adversarial = loader.resolve_validator_slots(_PRIMARY_FALLBACK, _ADVERSARIAL_FALLBACK)
    assert adversarial is None  # single-critic, no DeepSeek adversarial
    assert primary.provider == "anthropic_cli"
    assert primary == profile.role_assignments["validator"]


def test_resolve_assignment_reads_the_profile_with_params_intact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """resolve_assignment returns the profile's assignment, params included.

    The whole reason ``role_assignments`` carries the full ``RoleAssignment``
    (not the trimmed ResolvedRole): v5's coder declares tuning params
    (temperature / max_tokens / num_ctx / batch). Dropping them would be a
    behaviour change, so this pins that resolve_assignment preserves them.
    """
    monkeypatch.setenv("VF_HARNESS_DIR", str(_seed_current(tmp_path, "v5")))
    profile = loader.current_profile()

    coder = loader.resolve_assignment("coder", _PRIMARY_FALLBACK)
    assert coder == profile.role_assignments["coder"]
    assert (coder.provider, coder.model_id) == ("llamacpp_agentic", "coder-30b")
    # Params survive the profile round-trip (byte-identical to snapshot.models).
    assert coder.params.get("temperature") == 0.0
    assert coder.params.get("max_tokens") == 8192


def test_resolve_assignment_missing_role_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A role absent from the profile's assignments resolves to the constant."""
    monkeypatch.setenv("VF_HARNESS_DIR", str(_seed_current(tmp_path, "v1")))
    sentinel = RoleAssignment("openrouter", "no-such-role-model")
    assert loader.resolve_assignment("no_such_role", sentinel) == sentinel


def test_fallback_dispatch_is_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing CURRENT (R8 fallback) keeps the split-constants dispatch path."""
    empty = tmp_path / "harness"
    empty.mkdir()
    monkeypatch.setenv("VF_HARNESS_DIR", str(empty))

    # resolve_validator_slots returns the workflow constants (split), not None.
    primary, adversarial = loader.resolve_validator_slots(_PRIMARY_FALLBACK, _ADVERSARIAL_FALLBACK)
    assert primary == _PRIMARY_FALLBACK
    assert adversarial == _ADVERSARIAL_FALLBACK
    # resolve_assignment returns the constant unconditionally on the fallback.
    sentinel = RoleAssignment("ollama", "sentinel")
    assert loader.resolve_assignment("coder", sentinel) == sentinel
