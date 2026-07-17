"""Unit tests for ``harness.resolve_assignment`` (Phase OSS Step 12.5).

The M5 model-routing resolver is the seam that makes ``models.toml``
actually drive per-role model selection on the live tick. Before it,
every role workflow hardcoded its provider and the all-open ``v3``
config was inert (``harness checkout v3`` moved prompts but not models).

These tests pin three contracts:

  1. **Byte-identity under v1.** Each role's ``harness/v1/models.toml``
     row resolves to the SAME (provider, model_id) as the workflow's
     hardcoded constant -- so ``CURRENT=v1`` / OAuth production is
     unchanged until an operator runs ``harness checkout v3``. If anyone
     edits v1's models.toml or a constant and they drift, this fails.
  2. **v3 routes every role to an open provider.** The all-open config
     resolves each role off ``anthropic_cli`` / ``deepseek``.
  3. **Fallback semantics.** A role missing from the active config, and
     the entire R8 catastrophe-fallback snapshot, both resolve to the
     workflow constant -- the latter even though the synthesized fallback
     ``models.toml`` would otherwise re-route retro to ``anthropic_cli``.

Real-config tests copy the live ``harness/`` tree into ``tmp_path`` (like
``test_all_open_config.py``) so they never depend on or mutate the live
``CURRENT`` pointer; branch-logic tests monkeypatch ``loader.current``.
"""

from __future__ import annotations

import logging
import shutil
from pathlib import Path

import pytest

from void_furnace.harness import loader, resolve_assignment, resolve_validator_slots
from void_furnace.models.protocol import RoleAssignment
from void_furnace.replay import _REPLAY_ASSIGNMENT
from void_furnace.workflows.coder import _CODER_ASSIGNMENT
from void_furnace.workflows.retro import _RETRO_ASSIGNMENT
from void_furnace.workflows.triage import _TRIAGE_ASSIGNMENT
from void_furnace.workflows.validator import (
    _VALIDATOR_ADVERSARIAL_ASSIGNMENT,
    _VALIDATOR_PRIMARY_ASSIGNMENT,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_HARNESS_DIR = _REPO_ROOT / "harness"

# (role key in models.toml, the workflow's hardcoded fallback constant).
# This is the exact set Step 12.5 wires; the byte-identity test walks it.
_ROLE_FALLBACKS: tuple[tuple[str, RoleAssignment], ...] = (
    ("triage", _TRIAGE_ASSIGNMENT),
    ("coder", _CODER_ASSIGNMENT),
    ("validator_primary", _VALIDATOR_PRIMARY_ASSIGNMENT),
    ("validator_adversarial", _VALIDATOR_ADVERSARIAL_ASSIGNMENT),
    ("retro", _RETRO_ASSIGNMENT),
    ("replay", _REPLAY_ASSIGNMENT),
)

# v3's expected open provider per role (from harness/v3/models.toml; the
# Step 11 benchmark winners). The point of the all-open config is that NONE
# of these is anthropic_cli / deepseek.
_V3_EXPECTED_PROVIDER: dict[str, str] = {
    "triage": "ollama",
    "coder": "ollama_agentic",
    "validator_primary": "ollama",
    "validator_adversarial": "ollama",
    "retro": "ollama",
    "replay": "ollama",
}

_OPEN_PROVIDERS = {"ollama", "ollama_agentic", "deepseek", "openrouter"}


def _seed_harness(tmp_path: Path, current: str) -> Path:
    """Copy the live ``harness/`` tree into ``tmp_path`` and point CURRENT at it.

    Returns the tmp harness dir. The real ``harness/CURRENT`` is never
    touched -- only the tmp copy's pointer is rewritten.
    """
    harness_dir = tmp_path / "harness"
    shutil.copytree(_HARNESS_DIR, harness_dir)
    (harness_dir / loader.CURRENT_POINTER).write_text(f"{current}\n", encoding="utf-8")
    return harness_dir


# ---------------------------------------------------------------------------
# 1. Byte-identity under v1 (the production-unchanged contract).
# ---------------------------------------------------------------------------


def test_v1_resolves_byte_identical_to_workflow_constants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With CURRENT=v1, every role resolves to its workflow constant's
    (provider, model_id).

    This is the load-bearing "production stays byte-identical until
    ``harness checkout v3``" guard. v1's ``models.toml`` and the hardcoded
    constants are two sources for the same truth; if they drift, the live
    tick would silently change model on a v1 substrate.
    """
    harness_dir = _seed_harness(tmp_path, "v1")
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    for role, fallback in _ROLE_FALLBACKS:
        resolved = resolve_assignment(role, fallback)
        assert (resolved.provider, resolved.model_id) == (
            fallback.provider,
            fallback.model_id,
        ), (
            f"harness/v1 role {role!r} resolved to "
            f"{resolved.provider}/{resolved.model_id} but the workflow constant is "
            f"{fallback.provider}/{fallback.model_id} -- v1 and the constants have "
            f"drifted; CURRENT=v1 production would no longer be byte-identical"
        )


# ---------------------------------------------------------------------------
# 2. v3 routes every role to an open provider (the all-open contract).
# ---------------------------------------------------------------------------


def test_v3_routes_every_role_to_its_open_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With CURRENT=v3, every role resolves OFF anthropic_cli/deepseek to its
    benchmark-pinned open provider -- the whole point of Step 12.5 (so
    ``harness checkout v3`` actually moves the loop to open models)."""
    harness_dir = _seed_harness(tmp_path, "v3")
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    for role, fallback in _ROLE_FALLBACKS:
        resolved = resolve_assignment(role, fallback)
        assert resolved.provider == _V3_EXPECTED_PROVIDER[role], (
            f"v3 role {role!r} resolved to {resolved.provider!r}, "
            f"expected {_V3_EXPECTED_PROVIDER[role]!r}"
        )
        assert resolved.provider in _OPEN_PROVIDERS


def test_v3_flips_load_bearing_roles_off_the_closed_constant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The roles whose v1 constant is closed (anthropic_cli / deepseek) MUST
    differ under v3 -- proving the resolver returned the harness row, not the
    constant. (retro is excluded: its v1 constant is already ollama/llama3.1,
    identical to v3, so 'differs' is not a meaningful signal there.)"""
    harness_dir = _seed_harness(tmp_path, "v3")
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    for role, fallback in _ROLE_FALLBACKS:
        if role == "retro":
            continue
        resolved = resolve_assignment(role, fallback)
        assert (resolved.provider, resolved.model_id) != (
            fallback.provider,
            fallback.model_id,
        ), f"v3 role {role!r} did not move off its closed constant {fallback.provider!r}"


# ---------------------------------------------------------------------------
# 3. Fallback semantics (branch logic, monkeypatched snapshots).
# ---------------------------------------------------------------------------


def test_present_role_returns_snapshot_assignment(monkeypatch: pytest.MonkeyPatch) -> None:
    """A role present in the active snapshot resolves to the snapshot's row."""
    sentinel = RoleAssignment(provider="ollama", model_id="sentinel-7b")
    snap = loader.HarnessSnapshot(version="vtest", prompts={}, models={"triage": sentinel})
    monkeypatch.setattr(loader, "current", lambda: snap)

    resolved = resolve_assignment("triage", _TRIAGE_ASSIGNMENT)
    assert resolved is sentinel


def test_missing_role_falls_back_to_constant(monkeypatch: pytest.MonkeyPatch) -> None:
    """A role absent from the active ``models.toml`` resolves to the constant."""
    snap = loader.HarnessSnapshot(version="vtest", prompts={}, models={})
    monkeypatch.setattr(loader, "current", lambda: snap)

    resolved = resolve_assignment("replay", _REPLAY_ASSIGNMENT)
    assert resolved is _REPLAY_ASSIGNMENT


def test_fallback_snapshot_returns_constant_not_fallback_models_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The R8 catastrophe path returns the workflow constant, NOT the
    synthesized fallback ``models.toml`` row.

    This is the load-bearing byte-identity guard: the fallback config
    assigns ``retro`` to ``anthropic_cli`` (so a catastrophe runs on the
    one known-good OAuth provider), but the live retro workflow has always
    run ``ollama``. Honoring the fallback row would silently change the
    catastrophe path. The resolver must return ``_RETRO_ASSIGNMENT``
    (ollama) instead -- keeping a broken ``CURRENT`` byte-identical to
    today.
    """
    # Sanity: the fallback config really does diverge from the retro
    # constant -- otherwise this test would pass vacuously.
    fallback_snap = loader._fallback_snapshot()
    assert fallback_snap.version == loader.FALLBACK_VERSION
    assert fallback_snap.models["retro"].provider == "anthropic_cli"
    assert _RETRO_ASSIGNMENT.provider == "ollama"

    monkeypatch.setattr(loader, "current", loader._fallback_snapshot)

    resolved = resolve_assignment("retro", _RETRO_ASSIGNMENT)
    assert resolved is _RETRO_ASSIGNMENT
    assert resolved.provider == "ollama"

    # Every other role's catastrophe path is the constant too.
    for role, fallback in _ROLE_FALLBACKS:
        assert resolve_assignment(role, fallback) is fallback


# ---------------------------------------------------------------------------
# 4. Observability: the resolver logs when the harness overrides the default.
# ---------------------------------------------------------------------------


def test_resolve_logs_when_harness_overrides_default(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """When the active harness routes a role to a provider/model that differs
    from the workflow default, the resolver emits one INFO line so the
    substrate soak can see (in journalctl) which provider the tick really
    used. Under a no-op resolution it stays silent (no per-tick spam)."""
    sentinel = RoleAssignment(provider="ollama", model_id="qwen2.5:7b-instruct-q4_K_M")
    snap = loader.HarnessSnapshot(version="vtest", prompts={}, models={"triage": sentinel})
    monkeypatch.setattr(loader, "current", lambda: snap)

    with caplog.at_level(logging.INFO, logger="void_furnace.harness.loader"):
        resolve_assignment("triage", _TRIAGE_ASSIGNMENT)
    assert any("harness.model_resolved" in r.message for r in caplog.records)
    assert any("role=triage" in r.getMessage() for r in caplog.records)


def test_resolve_silent_when_resolution_matches_default(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """No override -> no log line (avoids per-role-per-tick spam under v1)."""
    same = RoleAssignment(
        provider=_TRIAGE_ASSIGNMENT.provider, model_id=_TRIAGE_ASSIGNMENT.model_id
    )
    snap = loader.HarnessSnapshot(version="vtest", prompts={}, models={"triage": same})
    monkeypatch.setattr(loader, "current", lambda: snap)

    with caplog.at_level(logging.INFO, logger="void_furnace.harness.loader"):
        resolve_assignment("triage", _TRIAGE_ASSIGNMENT)
    assert not any("harness.model_resolved" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# resolve_validator_slots -- unified (single-critic) vs split (dual-critic)
# ---------------------------------------------------------------------------


def test_resolve_validator_slots_unified_is_single_critic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A unified ``validator`` slot (v0's shape -- the all-Claude DeepSeek-
    outage rollback) resolves to single-critic mode: primary from the unified
    slot, adversarial ``None``. Before the fix, ``harness checkout v0``
    silently ran the adversarial critic on the deepseek fallback constant."""
    unified = RoleAssignment(provider="anthropic_cli", model_id="claude-sonnet-4-6")
    snap = loader.HarnessSnapshot(version="v0", prompts={}, models={"validator": unified})
    monkeypatch.setattr(loader, "current", lambda: snap)

    primary, adversarial = resolve_validator_slots(
        _VALIDATOR_PRIMARY_ASSIGNMENT, _VALIDATOR_ADVERSARIAL_ASSIGNMENT
    )
    assert (primary.provider, primary.model_id) == ("anthropic_cli", "claude-sonnet-4-6")
    assert adversarial is None


def test_resolve_validator_slots_split_is_dual(monkeypatch: pytest.MonkeyPatch) -> None:
    """Split slots (v1/v3/v4 shape) resolve to dual-critic: both come back,
    each from its own slot."""
    prim = RoleAssignment(provider="anthropic_cli", model_id="claude-x")
    adv = RoleAssignment(provider="deepseek", model_id="deepseek-chat")
    snap = loader.HarnessSnapshot(
        version="v1",
        prompts={},
        models={"validator_primary": prim, "validator_adversarial": adv},
    )
    monkeypatch.setattr(loader, "current", lambda: snap)

    primary, adversarial = resolve_validator_slots(
        _VALIDATOR_PRIMARY_ASSIGNMENT, _VALIDATOR_ADVERSARIAL_ASSIGNMENT
    )
    assert (primary.provider, primary.model_id) == ("anthropic_cli", "claude-x")
    assert adversarial is not None
    assert (adversarial.provider, adversarial.model_id) == ("deepseek", "deepseek-chat")


def test_resolve_validator_slots_fallback_returns_constants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The R8 catastrophe fallback resolves BOTH slots to the workflow
    constants (dual-critic, byte-identical to pre-M5). The synthesized
    fallback snapshot carries a ``validator`` key, so the version-check MUST
    gate the unified-slot detection -- otherwise the fallback path would
    silently flip to single-critic."""
    monkeypatch.setattr(loader, "current", loader._fallback_snapshot)

    primary, adversarial = resolve_validator_slots(
        _VALIDATOR_PRIMARY_ASSIGNMENT, _VALIDATOR_ADVERSARIAL_ASSIGNMENT
    )
    assert (primary.provider, primary.model_id) == (
        _VALIDATOR_PRIMARY_ASSIGNMENT.provider,
        _VALIDATOR_PRIMARY_ASSIGNMENT.model_id,
    )
    assert adversarial is not None
    assert (adversarial.provider, adversarial.model_id) == (
        _VALIDATOR_ADVERSARIAL_ASSIGNMENT.provider,
        _VALIDATOR_ADVERSARIAL_ASSIGNMENT.model_id,
    )
