"""Tests for void_furnace.models.protocol -- RoleAssignment + ModelClient."""

from __future__ import annotations

import inspect
from pathlib import Path

import pytest

from void_furnace.models import ModelClient, RoleAssignment
from void_furnace.run_dir import RunDir
from void_furnace.types import RoleResult


def test_role_assignment_is_frozen() -> None:
    """RoleAssignment is @dataclass(frozen=True, slots=True) -- attribute
    rebinding must raise ``AttributeError`` (FrozenInstanceError subclasses
    AttributeError)."""
    ra = RoleAssignment(provider="anthropic_cli", model_id="claude-sonnet-4-6")
    with pytest.raises(AttributeError):
        ra.provider = "deepseek"  # type: ignore[misc]


def test_role_assignment_default_params_independent_per_instance() -> None:
    """default_factory=dict -- not a shared mutable default. Iter-2 M2:
    each instance's params is a separate MappingProxyType wrapping its own
    underlying dict, so identity differs."""
    a = RoleAssignment(provider="anthropic_cli", model_id="m")
    b = RoleAssignment(provider="anthropic_cli", model_id="m")
    assert a.params is not b.params


def test_role_assignment_params_is_immutable() -> None:
    """Iter-2 M2: ``ra.params["foo"] = "bar"`` must raise TypeError.

    ``@dataclass(frozen=True)`` only freezes ATTRIBUTE rebinding; it does
    NOT freeze the contents of the params dict. Without the
    :class:`types.MappingProxyType` wrap in ``__post_init__``, a module-
    level constant like ``_TRIAGE_ASSIGNMENT.params["foo"] = "bar"``
    would silently mutate the constant for every subsequent reader.
    """
    ra = RoleAssignment(
        provider="ollama",
        model_id="llama3.1:8b",
        params={"temperature": 0.0},
    )
    with pytest.raises(TypeError):
        ra.params["temperature"] = 0.5  # type: ignore[index]
    with pytest.raises(TypeError):
        ra.params["new_key"] = "x"  # type: ignore[index]


def test_protocol_invoke_signature_has_no_anthropic_specific_kwargs() -> None:
    """Iter-2 H1 regression guard: the ``ModelClient.invoke`` Protocol
    MUST NOT accept ``runner_module``.

    ``runner_module`` was an Anthropic-CLI-specific test seam that
    leaked onto the Protocol; a future :class:`DeepSeekAdapter` would
    TypeError on the workflow's call site if production passed
    ``runner_module=...``. Future Protocol violations of the same shape
    fail at test time, not at M1 dispatch time.
    """
    sig = inspect.signature(ModelClient.invoke)
    params = set(sig.parameters)
    assert "runner_module" not in params
    # Defense-in-depth: also reject any other Anthropic-CLI knob that
    # might tempt a future contributor to leak it onto the Protocol.
    forbidden = {"runner_module", "subprocess_runner", "claude_args"}
    leaked = forbidden & params
    assert not leaked, f"Anthropic-specific kwargs leaked onto Protocol: {sorted(leaked)}"


class _StubClient:
    provider = "stub"

    def invoke(
        self,
        role: str,
        prompt: str,
        *,
        assignment: RoleAssignment,
        cwd: Path,
        timeout_s: int,
        run_dir: RunDir | None = None,
        claude_bin: str | None = None,
    ) -> RoleResult:
        return RoleResult(
            stdout="ok",
            stderr="",
            exit_code=0,
            duration_s=0.0,
            token_usage=None,
            killed=False,
        )


def test_stub_client_satisfies_model_client_runtime_check() -> None:
    """@runtime_checkable lets isinstance see the Protocol structurally."""
    assert isinstance(_StubClient(), ModelClient)


def test_non_client_fails_runtime_check() -> None:
    class _NotAClient:
        provider = "stub"

    assert not isinstance(_NotAClient(), ModelClient)
