"""Tests for the assembled :class:`FactoryProfile` (Phase FP Step 2).

Covers the Step 2 Done-when (``assemble_profile`` yields the right judge panel
for a v1-shaped and a v5-shaped snapshot -- 2 judges vs 1) plus the load-bearing
invariants: provider-class derivation, total step/topology assembly, the
provider-classification drift guard, the no-factory->UI layering guard, and
profile immutability.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from void_furnace.factory_spec import STEP_PROVENANCE, build_state_graph
from void_furnace.harness import loader
from void_furnace.harness.loader import HarnessSnapshot
from void_furnace.harness.profile import (
    _LOCAL_PROVIDERS,
    _PAID_PROVIDERS,
    assemble_profile,
)
from void_furnace.models.protocol import KNOWN_PROVIDERS, RoleAssignment


def _repo_harness_dir() -> Path:
    """Resolve ``<repo>/harness`` relative to this test file."""
    here = Path(__file__).resolve()
    # tests/test_harness/test_profile.py -> ascend three to <repo>/.
    return here.parent.parent.parent / "harness"


def _profile_module_path() -> Path:
    here = Path(__file__).resolve()
    return here.parent.parent.parent / "src" / "void_furnace" / "harness" / "profile.py"


# ---------------------------------------------------------------------------
# Real-version loads -- the Step 2 Done-when (v1 dual-critic, v5 single-critic).
# ---------------------------------------------------------------------------


def test_v1_profile_is_robust_dual_critic(monkeypatch: pytest.MonkeyPatch) -> None:
    """harness/v1 -> paid provider class + a 2-judge validate panel."""
    monkeypatch.setenv("VF_HARNESS_DIR", str(_repo_harness_dir()))
    profile = assemble_profile(loader.load("v1"))

    assert profile.version == "v1"
    assert profile.provider_class == "paid"
    assert profile.judge_count == 2
    assert {j.role for j in profile.judge_panel} == {
        "validator_primary",
        "validator_adversarial",
    }
    # The dual-critic split is Claude primary + DeepSeek adversarial.
    by_role = {j.role: j for j in profile.judge_panel}
    assert by_role["validator_primary"].provider == "anthropic_cli"
    assert by_role["validator_adversarial"].provider == "deepseek"


def test_v5_profile_is_local_single_critic(monkeypatch: pytest.MonkeyPatch) -> None:
    """harness/v5 (Config B) -> local provider class + a 1-judge validate panel."""
    monkeypatch.setenv("VF_HARNESS_DIR", str(_repo_harness_dir()))
    profile = assemble_profile(loader.load("v5"))

    assert profile.version == "v5"
    assert profile.provider_class == "local"
    assert profile.judge_count == 1
    (judge,) = profile.judge_panel
    assert judge.role == "validator"
    assert judge.provider == "llamacpp"
    assert judge.model_id == "coder-30b"


# ---------------------------------------------------------------------------
# Total assembly: every dispatched action becomes a step; topology mirrors the
# canonical state machine.
# ---------------------------------------------------------------------------


def test_profile_steps_cover_every_provenance_action(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VF_HARNESS_DIR", str(_repo_harness_dir()))
    profile = assemble_profile(loader.load("v1"))

    assert {s.action for s in profile.steps} == set(STEP_PROVENANCE)
    # auto-merge is mechanical -- no model role on it.
    auto = profile.step("auto-merge")
    assert auto is not None and auto.roles == ()
    # coder runs implement + fix-pr in v1 (anthropic_cli).
    impl = profile.step("implement")
    assert impl is not None
    assert [r.role for r in impl.roles] == ["coder"]


def test_profile_topology_carries_the_lifecycle_edges(monkeypatch: pytest.MonkeyPatch) -> None:
    """Topology is the canonical lifecycle, in graph order, with concrete edges.

    Asserts concrete invariants (specific edges present, the 9-edge count, order
    preserved) rather than only re-deriving the same comprehension against the
    same graph -- so a dropped or reordered edge is caught, not just a fully
    empty topology.
    """
    monkeypatch.setenv("VF_HARNESS_DIR", str(_repo_harness_dir()))
    profile = assemble_profile(loader.load("v1"))

    # The 9 canonical lifecycle edges (no render-layer escalation affordances).
    assert len(profile.topology) == 9
    assert ("triaging", "accepted", "triage") in profile.topology
    assert ("triaging", "rejected", "triage") in profile.topology
    assert ("needs-review", "approved", "validate") in profile.topology
    assert ("approved", "merged", "auto-merge") in profile.topology
    # Order is preserved from build_state_graph (UI trail rendering depends on it).
    expected = tuple((e.from_state, e.to_state, e.decision_tag) for e in build_state_graph().edges)
    assert profile.topology == expected


# ---------------------------------------------------------------------------
# Hermetic single-vs-dual derivation (no disk dependency).
# ---------------------------------------------------------------------------


def _snapshot(version: str, models: dict[str, RoleAssignment]) -> HarnessSnapshot:
    return HarnessSnapshot(version=version, prompts={}, models=models, manifest={})


def test_single_vs_dual_critic_panel_falls_out_of_the_join() -> None:
    """The validate panel is exactly ``candidate_roles ∩ snapshot.models``."""
    dual = _snapshot(
        "dual",
        {
            "validator_primary": RoleAssignment("anthropic_cli", "claude-sonnet-4-6"),
            "validator_adversarial": RoleAssignment("deepseek", "deepseek-chat"),
        },
    )
    single = _snapshot(
        "single",
        {"validator": RoleAssignment("llamacpp", "coder-30b")},
    )
    assert assemble_profile(dual).judge_count == 2
    assert assemble_profile(single).judge_count == 1


def test_provider_class_local_only_when_all_roles_local() -> None:
    mixed = _snapshot(
        "mixed",
        {
            "coder": RoleAssignment("llamacpp_agentic", "coder-30b"),
            "validator": RoleAssignment("anthropic_cli", "claude-sonnet-4-6"),
        },
    )
    all_local = _snapshot(
        "local",
        {
            "coder": RoleAssignment("llamacpp_agentic", "coder-30b"),
            "validator": RoleAssignment("llamacpp", "coder-30b"),
        },
    )
    assert assemble_profile(mixed).provider_class == "paid"
    assert assemble_profile(all_local).provider_class == "local"


# ---------------------------------------------------------------------------
# Drift guard: every registered provider is classified exactly once.
# ---------------------------------------------------------------------------


def test_every_registered_provider_is_classified_exactly_once() -> None:
    """``_PAID_PROVIDERS`` and ``_LOCAL_PROVIDERS`` partition KNOWN_PROVIDERS.

    Pins the classification to the single source of truth
    (``protocol.KNOWN_PROVIDERS``) so a newly-registered provider forces an
    explicit paid/local decision instead of silently defaulting to ``paid``.
    """
    assert _PAID_PROVIDERS.isdisjoint(_LOCAL_PROVIDERS)
    assert _PAID_PROVIDERS | _LOCAL_PROVIDERS == set(KNOWN_PROVIDERS)


# ---------------------------------------------------------------------------
# Layering + immutability guards.
# ---------------------------------------------------------------------------


def test_profile_module_does_not_import_void_furnace_ui() -> None:
    """``harness.profile`` MUST NOT import ``void_furnace_ui`` (no factory->UI)."""
    tree = ast.parse(_profile_module_path().read_text(encoding="utf-8"))
    offenders: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] == "void_furnace_ui":
                    offenders.append((node.lineno, f"import {alias.name}"))
        elif isinstance(node, ast.ImportFrom):
            if (node.module or "").split(".")[0] == "void_furnace_ui":
                offenders.append((node.lineno, f"from {node.module} import ..."))
    assert offenders == [], f"harness.profile must not import void_furnace_ui; {offenders}"


def test_profile_is_immutable() -> None:
    profile = assemble_profile(_snapshot("x", {"coder": RoleAssignment("llamacpp", "coder-30b")}))
    with pytest.raises((AttributeError, TypeError)):
        profile.version = "y"  # type: ignore[misc]
    with pytest.raises(TypeError):
        profile.prompt_hashes["x"] = "y"  # type: ignore[index]


def test_empty_snapshot_assembles_to_conservative_empty_profile() -> None:
    """An empty snapshot is degenerate but assembly stays total (no raise)."""
    profile = assemble_profile(_snapshot("x", {}))
    assert profile.judge_count == 0
    assert profile.steps  # every STEP_PROVENANCE action still becomes a (role-less) step
    assert all(s.roles == () for s in profile.steps)
    assert profile.provider_class == "paid"  # empty -> conservative paid


def test_manifest_profile_block_and_fingerprint_round_trip() -> None:
    """The DECLARED block + fingerprint flow through assembly (Step 3/4 wiring).

    Step 3 adds a ``profile`` block to each manifest; the assembler already reads
    it (``name`` / ``declared_provider_class``) and the ``fingerprint`` block
    (``prompt_hashes``). Lock that path now so Step 3 is purely additive.
    """
    snap = HarnessSnapshot(
        version="vX",
        prompts={},
        models={"validator": RoleAssignment("llamacpp", "coder-30b")},
        manifest={
            "profile": {"name": "local-only", "provider_class": "local"},
            "fingerprint": {"prompts_hash": "abc", "models_hash": "def"},
        },
    )
    profile = assemble_profile(snap)
    assert profile.name == "local-only"
    assert profile.declared_provider_class == "local"
    # declared agrees with assembled here (the Step 4 guard's happy path).
    assert profile.provider_class == "local"
    assert dict(profile.prompt_hashes) == {"prompts_hash": "abc", "models_hash": "def"}
