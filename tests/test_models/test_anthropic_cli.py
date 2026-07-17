"""Tests for AnthropicCliAdapter."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from void_furnace.models import AnthropicCliAdapter, RoleAssignment, anthropic_cli
from void_furnace.types import RoleResult


class _RecordingRunner:
    """Module-shaped stub: exposes `run_role` like subprocess_runner."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def run_role(
        self,
        role: str,
        prompt: str,
        cwd: Path,
        timeout_s: int,
        claude_bin: str = "/fake/claude",
        extra_args: list[str] | None = None,
        claude_args: list[str] | None = None,
        run_dir: Any = None,
    ) -> RoleResult:
        self.calls.append(
            {
                "role": role,
                "prompt": prompt,
                "cwd": cwd,
                "timeout_s": timeout_s,
                "claude_bin": claude_bin,
                "run_dir": run_dir,
            }
        )
        return RoleResult(
            stdout="VERDICT: ACCEPT",
            stderr="",
            exit_code=0,
            duration_s=0.5,
            token_usage={
                "input_tokens": 100,
                "output_tokens": 50,
                "cache_read_tokens": 0,
                "source": "claude_json",
            },
            killed=False,
        )


def test_invoke_delegates_to_default_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """invoke() must call _default_runner.run_role with the right args and
    return its RoleResult.

    Test seam (iter-2 H1): monkeypatch the module attribute
    ``anthropic_cli._default_runner`` instead of passing a
    ``runner_module=`` kwarg -- the latter leaked an Anthropic-specific
    parameter onto the :class:`ModelClient` Protocol and was removed.
    """
    runner = _RecordingRunner()
    monkeypatch.setattr(anthropic_cli, "_default_runner", runner)
    adapter = AnthropicCliAdapter(claude_bin="/fake/claude")
    assignment = RoleAssignment(provider="anthropic_cli", model_id="claude-sonnet-4-6")
    result = adapter.invoke(
        "triage",
        "prompt body",
        assignment=assignment,
        cwd=tmp_path,
        timeout_s=60,
    )
    assert len(runner.calls) == 1
    call = runner.calls[0]
    assert call["role"] == "triage"
    assert call["prompt"] == "prompt body"
    assert call["cwd"] == tmp_path
    assert call["timeout_s"] == 60
    assert call["claude_bin"] == "/fake/claude"
    # RoleResult propagates unchanged.
    assert result.stdout == "VERDICT: ACCEPT"
    assert result.token_usage is not None
    assert result.token_usage["source"] == "claude_json"


def test_resolves_claude_bin_precedence(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Precedence (iter-2 H2): invoke(claude_bin=...) > __init__(claude_bin=...)
    > VF_CLAUDE_BIN env > _FALLBACK_CLAUDE_BIN.

    Asserts each level beats the next-lower one.
    """
    monkeypatch.setenv("VF_CLAUDE_BIN", "/env/path/claude")
    runner = _RecordingRunner()
    monkeypatch.setattr(anthropic_cli, "_default_runner", runner)
    assignment = RoleAssignment(provider="anthropic_cli", model_id="claude-sonnet-4-6")

    # Level 4: fallback only (no env, no ctor, no invoke arg).
    monkeypatch.delenv("VF_CLAUDE_BIN", raising=False)
    adapter_bare = AnthropicCliAdapter()
    adapter_bare.invoke("triage", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    assert runner.calls[-1]["claude_bin"] == "/home/factory/.local/bin/claude"

    # Level 3: VF_CLAUDE_BIN env beats fallback.
    monkeypatch.setenv("VF_CLAUDE_BIN", "/env/path/claude")
    adapter_env = AnthropicCliAdapter()
    adapter_env.invoke("triage", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    assert runner.calls[-1]["claude_bin"] == "/env/path/claude"

    # Level 2: ctor claude_bin beats env.
    adapter_ctor = AnthropicCliAdapter(claude_bin="/ctor/path/claude")
    adapter_ctor.invoke("triage", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    assert runner.calls[-1]["claude_bin"] == "/ctor/path/claude"

    # Level 1: invoke(claude_bin=...) beats ctor.
    adapter_ctor.invoke(
        "triage",
        "p",
        assignment=assignment,
        cwd=tmp_path,
        timeout_s=10,
        claude_bin="/invoke/path/claude",
    )
    assert runner.calls[-1]["claude_bin"] == "/invoke/path/claude"


def test_does_not_read_anthropic_api_key(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """KDD-11 OAuth-wins: the adapter MUST NOT read ANTHROPIC_API_KEY.

    Regression guard: setting ANTHROPIC_API_KEY must not affect adapter
    behavior. The adapter resolves the claude binary from VF_CLAUDE_BIN
    only.
    """
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-this-must-not-be-read")
    monkeypatch.setenv("VF_CLAUDE_BIN", "/oauth/claude")
    runner = _RecordingRunner()
    monkeypatch.setattr(anthropic_cli, "_default_runner", runner)
    adapter = AnthropicCliAdapter()
    assignment = RoleAssignment(provider="anthropic_cli", model_id="claude-sonnet-4-6")
    adapter.invoke(
        "triage",
        "p",
        assignment=assignment,
        cwd=tmp_path,
        timeout_s=10,
    )
    # The only env var that influenced the call is VF_CLAUDE_BIN; no
    # ANTHROPIC_API_KEY leak into the runner call surface.
    call = runner.calls[0]
    assert call["claude_bin"] == "/oauth/claude"
    # And the adapter has no attribute/state holding ANTHROPIC_API_KEY.
    assert not any("ANTHROPIC_API_KEY" in str(v) for v in vars(adapter).values())
