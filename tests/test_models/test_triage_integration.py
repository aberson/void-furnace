"""Integration test: triage.run() -> AnthropicCliAdapter.invoke() -> subprocess_runner.run_role().

Per ``dev/.claude/rules/code-quality.md`` § "New components require an
integration test through the production caller", this exercises the
full call chain end-to-end with the real :class:`AnthropicCliAdapter`
in place. Only the subprocess shell-out (``subprocess_runner.run_role``)
is stubbed; the ModelClient + factory + workflow are all production
code.

If a future refactor accidentally severs the wire (e.g. workflow stops
calling ``model_client.invoke``, or factory returns the wrong adapter
class), this test fails -- unit tests of the new module alone would
not catch it (the silent-wiring lesson: integration-test through the production caller).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from void_furnace.config import Config
from void_furnace.models import AnthropicCliAdapter
from void_furnace.models.factory import _reset_cache_for_tests
from void_furnace.models.protocol import RoleAssignment
from void_furnace.types import RoleResult
from void_furnace.workflows import triage

from ._m5_routing_helpers import (
    make_capturing_get_client,
    patch_fallback_snapshot,
    patch_resolver_snapshot,
)


@dataclass
class _FakeGh:
    body: str = "implement a calculator"

    def get_issue(self, repo: str, number: int) -> dict[str, Any]:
        return {"number": number, "title": "t", "body": self.body, "labels": [], "state": "open"}

    def add_label(self, repo: str, issue_number: int, label: str) -> None:
        pass

    def remove_label(self, repo: str, issue_number: int, label: str) -> None:
        pass

    def comment(self, repo: str, issue_number: int, body: str) -> None:
        pass

    def close_issue(self, repo: str, issue_number: int, comment_body: str | None = None) -> None:
        pass

    def fetch_repo_file(self, repo: str, path: str) -> str:
        if path == "MISSION.md":
            return "# Mission\nBuild a calculator."
        if path == "FACTORY_RULES.md":
            return "# Rules\nHI-1: never destroy data."
        raise KeyError(path)


class _RecordingSubprocessRunner:
    """Module-shaped stub: shape mirrors subprocess_runner.

    Returns a canned RoleResult so the integration test asserts the
    full chain reaches this point without invoking the real claude CLI.
    """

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
                "cwd": cwd,
                "claude_bin": claude_bin,
                "run_dir": run_dir,
            }
        )
        return RoleResult(
            stdout="VERDICT: ACCEPT\nREASON: derivable from mission",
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


def test_triage_full_chain_routes_through_anthropic_cli_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Full chain: triage.run -> get_client -> AnthropicCliAdapter.invoke -> runner.run_role.

    The factory must return a real AnthropicCliAdapter (no monkeypatch
    of get_client); the adapter must call into the stubbed
    subprocess_runner. We assert the stub WAS called, proving the wire
    is connected end-to-end.
    """
    # Reset the factory cache so each test sees a fresh adapter.
    _reset_cache_for_tests()

    config = Config(
        state_dir=tmp_path / "state",
        runs_dir=tmp_path / "runs",
        telemetry_dir=tmp_path / "telemetry",
        lock_dir=tmp_path / "lock",
        factory_repo="factory/repo",
        target_repo="target/repo",
        daily_budget_usd=10.0,
        claude_bin="/fake/claude",
    )
    config.ensure_dirs()
    gh = _FakeGh()
    runner = _RecordingSubprocessRunner()
    # Sanity: confirm the factory returns an AnthropicCliAdapter for
    # the workflow's hardcoded all-Claude assignment (M0 contract).
    from void_furnace.models import get_client

    client = get_client(triage._TRIAGE_ASSIGNMENT)
    assert isinstance(client, AnthropicCliAdapter)

    verdict = triage.run(
        config,
        42,
        "R_INTEG_M0",
        gh=gh,  # type: ignore[arg-type]
        runner=runner,  # type: ignore[arg-type]
    )

    # The stubbed runner WAS called -> the full
    # triage -> get_client -> adapter -> runner.run_role wire is alive.
    assert len(runner.calls) == 1
    assert runner.calls[0]["role"] == "triage"
    # Iter-2 H2 regression guard: Config.claude_bin must reach the
    # subprocess call, not get silently swallowed by the adapter's env-
    # var resolution path.
    assert runner.calls[0]["claude_bin"] == "/fake/claude"
    # Verdict parsed cleanly from the canned stdout.
    assert verdict.decision == "ACCEPT"


# ===========================================================================
# Phase OSS Step 12.5 (M5 model-routing wiring): triage.run resolves its
# model from the ACTIVE HARNESS (harness.resolve_assignment), not the
# hardcoded constant. These exercise the production caller (triage.run) and
# capture which RoleAssignment it dispatches on -- the silent-wiring guard
# for the M5 seam (the Step 13 soak proved the config was inert before).
# ===========================================================================

_M5_CANNED_TRIAGE = RoleResult(
    stdout="VERDICT: ACCEPT\nREASON: derivable from mission",
    stderr="",
    exit_code=0,
    duration_s=0.1,
    token_usage={
        "input_tokens": 10,
        "output_tokens": 5,
        "cache_read_tokens": 0,
        "source": "claude_json",
    },
    killed=False,
)


def _m5_config(tmp_path: Path) -> Config:
    config = Config(
        state_dir=tmp_path / "state",
        runs_dir=tmp_path / "runs",
        telemetry_dir=tmp_path / "telemetry",
        lock_dir=tmp_path / "lock",
        factory_repo="factory/repo",
        target_repo="target/repo",
        daily_budget_usd=10.0,
        claude_bin="/fake/claude",
    )
    config.ensure_dirs()
    return config


def test_triage_run_consumes_harness_model_assignment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """triage.run dispatches on the harness-configured assignment, not the
    constant. With the active harness routing triage to a sentinel ollama
    model, the assignment passed to get_client is that sentinel -- proving
    the production tick CONSUMES models.toml (the M5 wire the soak found
    missing)."""
    _reset_cache_for_tests()
    sentinel = RoleAssignment(provider="ollama", model_id="sentinel-triage")
    patch_resolver_snapshot(monkeypatch, {"triage": sentinel})

    captured: list[RoleAssignment] = []
    monkeypatch.setattr(
        triage, "get_client", make_capturing_get_client(captured, _M5_CANNED_TRIAGE)
    )

    triage.run(_m5_config(tmp_path), 42, "R_M5_TRIAGE", gh=_FakeGh())  # type: ignore[arg-type]

    assert len(captured) == 1
    assert (captured[0].provider, captured[0].model_id) == ("ollama", "sentinel-triage")
    # And specifically NOT the hardcoded all-Claude constant.
    assert captured[0].provider != triage._TRIAGE_ASSIGNMENT.provider


def test_triage_run_falls_back_to_constant_on_r8_catastrophe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On the R8 catastrophe path (CURRENT missing/broken), triage.run falls
    back to the hardcoded constant -- byte-identical to pre-M5 behaviour, so
    a broken CURRENT cannot brick the substrate onto an unintended provider."""
    _reset_cache_for_tests()
    patch_fallback_snapshot(monkeypatch)

    captured: list[RoleAssignment] = []
    monkeypatch.setattr(
        triage, "get_client", make_capturing_get_client(captured, _M5_CANNED_TRIAGE)
    )

    triage.run(_m5_config(tmp_path), 42, "R_M5_TRIAGE_FB", gh=_FakeGh())  # type: ignore[arg-type]

    assert len(captured) == 1
    assert (captured[0].provider, captured[0].model_id) == (
        triage._TRIAGE_ASSIGNMENT.provider,
        triage._TRIAGE_ASSIGNMENT.model_id,
    )
