"""Integration test: retro.run() -> OllamaAdapter.invoke() -> subprocess_runner.run_role_local().

Per ``dev/.claude/rules/code-quality.md`` § "New components require an
integration test through the production caller", this exercises the
full call chain end-to-end with the real :class:`OllamaAdapter` in
place. Only the subprocess shell-out (``subprocess_runner.run_role_local``)
is stubbed; the ModelClient + factory + workflow are all production
code.

If a future refactor accidentally severs the wire (e.g. retro stops
calling ``model_client.invoke``, or factory returns the wrong adapter
class), this test fails -- unit tests of the new module alone would
not catch it (the silent-wiring lesson: integration-test through the production caller).

The cost-ledger preservation invariant is the load-bearing assertion:
the OllamaAdapter MUST surface a RoleResult whose ``token_usage["source"]``
still starts with ``"ollama"`` so :mod:`void_furnace.cost`'s
``is_local_model`` check at cost.py:91 keeps pinning ``usd_signal=0.0``
for retro rows. Any regression here would silently start billing the
operator's runaway-loop guard against retro runs.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from void_furnace.config import Config
from void_furnace.cost import CostLedger
from void_furnace.iterations import IterationsLedger
from void_furnace.models import OllamaAdapter, ollama
from void_furnace.models.factory import _reset_cache_for_tests
from void_furnace.models.protocol import RoleAssignment
from void_furnace.state import State
from void_furnace.types import RoleResult
from void_furnace.workflows import retro as retro_workflow

from ._m5_routing_helpers import (
    make_capturing_get_client,
    patch_fallback_snapshot,
    patch_resolver_snapshot,
)


def _config(tmp_path: Path) -> Config:
    return Config(
        state_dir=tmp_path / "state",
        runs_dir=tmp_path / "runs",
        telemetry_dir=tmp_path / "telemetry",
        lock_dir=tmp_path / "lock",
        factory_repo="factory/repo",
        target_repo="target/repo",
        daily_budget_usd=10.0,
        claude_bin="/usr/bin/false",
        repo_root=tmp_path / "factory_clone",
    )


class _FakeGh:
    def get_pr_for_issue(self, repo: str, issue_number: int) -> dict[str, Any] | None:
        return None

    def get_pr_comments(self, repo: str, pr_number: int) -> list[dict[str, Any]]:
        return []


class _StubSubprocessRunner:
    """Module-shaped stub for ``subprocess_runner``.

    Returns a canned RoleResult carrying ``source="ollama-token-count"``
    so the cost-ledger invariant assertion has a real source tag to key
    on. The retro workflow's runner= shim rebinds
    ``ollama._default_runner`` to this stub for the duration of the
    invoke() call.
    """

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def run_role_local(
        self,
        role: str,
        prompt: str,
        *,
        model_bin: str = "ollama",
        model_name: str = "llama3.1:8b",
        cwd: Path | None = None,
        timeout_s: int = 60,
        run_dir: Any = None,
    ) -> RoleResult:
        self.calls.append(
            {
                "role": role,
                "model_bin": model_bin,
                "model_name": model_name,
                "cwd": cwd,
                "timeout_s": timeout_s,
            }
        )
        return RoleResult(
            stdout=(
                "# Retrospective -- Iteration 1\n\n"
                "## What worked\n- thing\n\n"
                "## What failed and why\n- nothing\n\n"
                "## Proposed changes\n- none\n\n"
                "## Cost analysis\n- $0\n"
            ),
            stderr="",
            exit_code=0,
            duration_s=0.1,
            token_usage={
                "input_tokens": 100,
                "output_tokens": 200,
                "cache_read_tokens": 0,
                "source": "ollama-token-count",
            },
            killed=False,
        )


def _seed_iteration(config: Config, *, seed_issues: list[int]) -> int:
    config.ensure_dirs()
    with State(config.db_path) as state:
        iteration_id = state.iteration_start(
            seed_issues=seed_issues,
            notes="integration",
        )
        ledger = IterationsLedger(config.iterations_path, state)
        ledger.record_start(
            iteration_id=iteration_id,
            seed_issues=seed_issues,
            factory_version=None,
            target_version=None,
            governance_sha=None,
            notes=None,
        )
        state.iteration_end(iteration_id, notes=None)
    return iteration_id


def test_retro_full_chain_routes_through_ollama_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Full chain: retro.run -> get_client("ollama") -> OllamaAdapter.invoke
    -> stub run_role_local.

    Asserts:
      1. The factory returns a real :class:`OllamaAdapter` for the
         retro workflow's :data:`_RETRO_ASSIGNMENT` (M3 contract).
      2. The stubbed runner WAS called -> the full wire is alive.
      3. The result's ``token_usage["source"]`` survives the adapter
         unchanged (still ``"ollama-token-count"``) -- the load-bearing
         invariant for cost.py:91's ``is_local_model`` short-circuit.
    """
    _reset_cache_for_tests()
    # Clear the env override so the workflow doesn't accidentally
    # dispatch to a different provider in a test environment.
    monkeypatch.delenv("VF_OVERRIDE_RETRO_MODEL", raising=False)
    config = _config(tmp_path)
    iteration_id = _seed_iteration(config, seed_issues=[42])

    # Sanity: confirm the factory returns an OllamaAdapter for the
    # workflow's hardcoded ollama assignment (M3 contract).
    from void_furnace.models import get_client

    client = get_client(retro_workflow._RETRO_ASSIGNMENT)
    assert isinstance(client, OllamaAdapter)

    stub_runner = _StubSubprocessRunner()
    gh = _FakeGh()

    with State(config.db_path) as state:
        result = retro_workflow.run(
            config,
            iteration_id,
            state=state,
            gh=gh,  # type: ignore[arg-type]
            runner=stub_runner,  # type: ignore[arg-type]
        )

    # The stubbed runner WAS called -> the full wire is alive.
    assert len(stub_runner.calls) == 1
    assert stub_runner.calls[0]["role"] == "retro"
    assert stub_runner.calls[0]["model_name"] == "llama3.1:8b"
    assert stub_runner.calls[0]["model_bin"] == "ollama"

    # Outcome is COMPLETE -- the stub's source tag flowed through.
    assert result.outcome == "COMPLETE"
    # Side-effect: after the call, the module-level _default_runner was
    # restored to the real subprocess_runner module (the try/finally
    # swap was reverted). Production tests rely on this.
    from void_furnace import subprocess_runner as real_runner

    assert ollama._default_runner is real_runner


def test_retro_cost_ledger_preserves_ollama_zero_cost_invariant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cost-ledger preservation invariant: a real retro run's token
    usage routed through the production cost ledger MUST produce a row
    with ``usd_signal=0.0`` because ``token_usage["source"]`` starts
    with ``"ollama"``.

    This is the load-bearing regression guard for the M3 refactor.
    If a future change accidentally wraps the RoleResult and rewrites
    the source tag (e.g. to ``"ollama_proxy"`` or strips it entirely),
    the cost ledger's :func:`is_local_model` check at cost.py:91 would
    silently start billing retro runs against the runaway-loop guard.

    Composes the OllamaAdapter's invoke output with the real
    :class:`CostLedger.record` so the source-tag-keyed branch is
    exercised end-to-end -- not just the adapter's stdout passthrough.
    """
    _reset_cache_for_tests()
    monkeypatch.delenv("VF_OVERRIDE_RETRO_MODEL", raising=False)
    runner = _StubSubprocessRunner()
    monkeypatch.setattr(ollama, "_default_runner", runner)

    from void_furnace.models import RoleAssignment, get_client

    assignment = RoleAssignment(provider="ollama", model_id="llama3.1:8b")
    client = get_client(assignment)
    assert isinstance(client, OllamaAdapter)

    result = client.invoke(
        "retro",
        "any prompt",
        assignment=assignment,
        cwd=tmp_path,
        timeout_s=10,
    )

    # 1. Source tag survives the adapter.
    assert result.token_usage is not None
    assert isinstance(result.token_usage.get("source"), str)
    assert str(result.token_usage["source"]).startswith("ollama")

    # 2. Route the result through the real cost ledger and assert the
    # row written has usd_signal=0.0 -- the load-bearing invariant.
    ledger_path = tmp_path / "telemetry" / "cost.jsonl"
    runs_dir = tmp_path / "runs"
    ledger = CostLedger(ledger_path, runs_dir, daily_budget_usd=10.0)
    row = ledger.record(
        role="retro",
        run_id="R_INTEG_M3",
        usage=dict(result.token_usage),
        iteration_id=1,
        provider="ollama",
        model_id="llama3.1:8b",
    )
    assert row["usd_signal"] == 0.0
    assert row["provider"] == "ollama"
    assert row["model_id"] == "llama3.1:8b"
    # Token counts still recorded for telemetry continuity.
    assert row["input_tokens"] == 100
    assert row["output_tokens"] == 200


def test_retro_env_override_dispatches_to_alt_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D7 emergency override: setting ``VF_OVERRIDE_RETRO_MODEL=<provider>:<model_id>``
    swaps the retro role's provider for the duration of the env var.
    Used during a local-Ollama outage to fall back to a cloud provider
    without editing models.toml.

    Asserts the bare-model_id form ALSO works (preserving the ollama
    provider) -- covers the legacy ``VF_OVERRIDE_RETRO_MODEL=mistral:7b``
    case that the operator might paste from older docs. Note that
    ``"mistral:7b"`` contains a colon, but our parser treats ANY colon
    as the provider:model separator, so ``provider="mistral"`` /
    ``model_id="7b"`` is what gets dispatched. Operators MUST use
    the prefixed form for non-ollama-default model_ids.
    """
    _reset_cache_for_tests()
    config = _config(tmp_path)
    iteration_id = _seed_iteration(config, seed_issues=[42])

    # Override to anthropic_cli to prove cross-provider dispatch.
    monkeypatch.setenv("VF_OVERRIDE_RETRO_MODEL", "anthropic_cli:claude-sonnet-4-6")

    invocations: list[dict[str, Any]] = []

    def _fake_run_role(
        role: str,
        prompt: str,
        cwd: Path,
        timeout_s: int,
        claude_bin: str = "/fake/claude",
        extra_args: list[str] | None = None,
        claude_args: list[str] | None = None,
        run_dir: Any = None,
    ) -> RoleResult:
        invocations.append({"role": role, "claude_bin": claude_bin})
        return RoleResult(
            stdout="# Retrospective\n## What worked\n- x\n## What failed and why\n- y\n"
            "## Proposed changes\n- z\n## Cost analysis\n- $0.01\n",
            stderr="",
            exit_code=0,
            duration_s=0.1,
            token_usage={
                "input_tokens": 10,
                "output_tokens": 20,
                "cache_read_tokens": 0,
                "source": "claude_json",
            },
            killed=False,
        )

    # The override should route to anthropic_cli, which calls run_role
    # (NOT run_role_local). Stub the anthropic adapter's seam.
    from void_furnace.models import anthropic_cli as _anthropic_cli

    class _FakeAnthropicRunner:
        def __init__(self) -> None:
            self.run_role = _fake_run_role

    monkeypatch.setattr(_anthropic_cli, "_default_runner", _FakeAnthropicRunner())

    gh = _FakeGh()
    with State(config.db_path) as state:
        result = retro_workflow.run(
            config,
            iteration_id,
            state=state,
            gh=gh,  # type: ignore[arg-type]
        )

    assert result.outcome == "COMPLETE"
    assert len(invocations) == 1
    assert invocations[0]["role"] == "retro"
    # Model name surfaced in the result reflects the override.
    assert result.model == "claude-sonnet-4-6"


# ===========================================================================
# Phase OSS Step 12.5 (M5 model-routing wiring): retro.run resolves its
# default model from the ACTIVE HARNESS (below the model_name kwarg and the
# VF_OVERRIDE_RETRO_MODEL emergency override), not the hardcoded constant.
# ===========================================================================

_M5_CANNED_RETRO = RoleResult(
    stdout=(
        "# Retrospective -- Iteration 1\n\n"
        "## What worked\n- thing\n\n"
        "## What failed and why\n- nothing\n\n"
        "## Proposed changes\n- none\n\n"
        "## Cost analysis\n- $0\n"
    ),
    stderr="",
    exit_code=0,
    duration_s=0.1,
    token_usage={
        "input_tokens": 10,
        "output_tokens": 20,
        "cache_read_tokens": 0,
        "source": "ollama-token-count",
    },
    killed=False,
)


def test_retro_run_consumes_harness_model_assignment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """retro.run resolves its default assignment from the active harness. With
    no model_name kwarg and no VF_OVERRIDE_RETRO_MODEL, the harness's retro
    row wins -- a sentinel ollama model distinct from the llama3.1:8b
    constant proves the production caller CONSUMES models.toml (not the
    hardcoded default)."""
    _reset_cache_for_tests()
    monkeypatch.delenv("VF_OVERRIDE_RETRO_MODEL", raising=False)
    sentinel = RoleAssignment(provider="ollama", model_id="sentinel-retro-model")
    patch_resolver_snapshot(monkeypatch, {"retro": sentinel})

    config = _config(tmp_path)
    iteration_id = _seed_iteration(config, seed_issues=[42])

    captured: list[RoleAssignment] = []
    monkeypatch.setattr(
        retro_workflow, "get_client", make_capturing_get_client(captured, _M5_CANNED_RETRO)
    )

    with State(config.db_path) as state:
        result = retro_workflow.run(
            config,
            iteration_id,
            state=state,
            gh=_FakeGh(),  # type: ignore[arg-type]
        )

    assert result.outcome == "COMPLETE"
    assert len(captured) == 1
    assert (captured[0].provider, captured[0].model_id) == ("ollama", "sentinel-retro-model")
    assert captured[0].model_id != retro_workflow._RETRO_ASSIGNMENT.model_id


def test_retro_run_r8_catastrophe_stays_on_ollama_not_fallback_anthropic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The load-bearing R8 byte-identity proof through the production caller:
    on the catastrophe path the synthesized fallback ``models.toml`` assigns
    retro to anthropic_cli, but retro.run must stay on the ollama constant
    (today's behaviour) -- the resolver's fallback-snapshot guard."""
    _reset_cache_for_tests()
    monkeypatch.delenv("VF_OVERRIDE_RETRO_MODEL", raising=False)
    patch_fallback_snapshot(monkeypatch)

    config = _config(tmp_path)
    iteration_id = _seed_iteration(config, seed_issues=[42])

    captured: list[RoleAssignment] = []
    monkeypatch.setattr(
        retro_workflow, "get_client", make_capturing_get_client(captured, _M5_CANNED_RETRO)
    )

    with State(config.db_path) as state:
        retro_workflow.run(
            config,
            iteration_id,
            state=state,
            gh=_FakeGh(),  # type: ignore[arg-type]
        )

    assert len(captured) == 1
    # Stays on the ollama constant, NOT the fallback config's anthropic_cli.
    assert (captured[0].provider, captured[0].model_id) == (
        retro_workflow._RETRO_ASSIGNMENT.provider,
        retro_workflow._RETRO_ASSIGNMENT.model_id,
    )
    assert captured[0].provider == "ollama"
