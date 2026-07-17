"""Integration test for validator -> AnthropicCliAdapter -> subprocess_runner.

Per ``dev/.claude/rules/code-quality.md`` § "New components require an
integration test through the production caller", this exercises the
full call chain end-to-end with the real :class:`AnthropicCliAdapter`
in place. Only the subprocess shell-out (``subprocess_runner.run_role``),
the gate-runner subprocess, and the ``gh`` + ``git`` modules are
stubbed; the ModelClient + factory + workflow are all production
code.

Additionally: the critic prompt construction is asserted to remain
byte-identical at the dispatch seam (KDD-2 holdout regression guard) --
the validator workflow must call ``holdout.build_critic_prompt`` with
the same six (and only six) inputs it always has, and the prompt the
adapter receives must be exactly that rendered string.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from void_furnace import holdout
from void_furnace.config import Config
from void_furnace.models import AnthropicCliAdapter
from void_furnace.models.factory import _reset_cache_for_tests
from void_furnace.models.protocol import RoleAssignment
from void_furnace.types import RoleResult
from void_furnace.workflows import validator

from ._m5_routing_helpers import (
    make_capturing_get_client,
    patch_fallback_snapshot,
    patch_resolver_snapshot,
)

_GATE_CLAUDE_MD = """\
# CLAUDE.md

## Gate commands

1. `uv sync`
2. `uv run pytest -q`
3. `uv run ruff check .`
4. `uv run ruff format --check .`
5. `uv run mypy src`
6. `bash scripts/ui-smoke.sh`
"""


def _governance_layout() -> dict[str, str]:
    return {
        "MISSION.md": "# Mission\nBuild a calculator.",
        "FACTORY_RULES.md": "# Rules\nHI-1.",
        "CLAUDE.md": _GATE_CLAUDE_MD,
    }


@dataclass
class _FakeGh:
    pr_views: dict[int, dict[str, Any]] = field(default_factory=dict)
    pr_comments_map: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    pr_checks_map: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    pr_diffs: dict[int, str] = field(default_factory=dict)
    issues: dict[int, dict[str, Any]] = field(default_factory=dict)
    comments_posted: list[tuple[str, int, str]] = field(default_factory=list)

    @classmethod
    def make(cls) -> _FakeGh:
        gh = cls()
        gh.pr_views[50] = {
            "number": 50,
            "headRefOid": "deadbeefcafebabe1234567890abcdef12345678",
            "headRefName": "factory/issue-42-RUN",
            "body": "## Dark Factory PR\n\nCloses #42",
            "closingIssuesReferences": [{"number": 42}],
            "labels": [{"name": "factory:needs-review"}],
        }
        gh.pr_comments_map[50] = []
        gh.pr_checks_map[50] = [
            {"name": "ci", "status": "completed", "conclusion": "success"},
        ]
        gh.pr_diffs[50] = "diff --git a/src/calc/add.py ..."
        gh.issues[42] = {
            "number": 42,
            "title": "add",
            "body": "Implement add(a, b) returning a+b.",
            "labels": [],
            "state": "open",
        }
        return gh

    def get_pr_view(self, repo: str, pr_number: int) -> dict[str, Any]:
        return dict(self.pr_views[pr_number])

    def get_pr_comments(self, repo: str, pr_number: int) -> list[dict[str, Any]]:
        return list(self.pr_comments_map.get(pr_number, []))

    def get_pr_checks(self, repo: str, pr_number: int) -> list[dict[str, Any]]:
        return list(self.pr_checks_map.get(pr_number, []))

    def get_pr_diff(self, repo: str, pr_number: int) -> str:
        return self.pr_diffs.get(pr_number, "")

    def get_issue(self, repo: str, number: int) -> dict[str, Any]:
        return dict(self.issues[number])

    def add_label(self, repo: str, issue_number: int, label: str) -> None:
        pass

    def remove_label(self, repo: str, issue_number: int, label: str) -> None:
        pass

    def comment(self, repo: str, issue_number: int, body: str) -> None:
        self.comments_posted.append((repo, issue_number, body))


@dataclass
class _FakeGit:
    clone_layout: dict[str, str] = field(default_factory=_governance_layout)

    GitError = type(
        "GitError",
        (RuntimeError,),
        {
            "__init__": lambda self, args, returncode, stderr: (
                RuntimeError.__init__(self, f"{args} -> {returncode}: {stderr}"),
                setattr(self, "args_list", args),
                setattr(self, "returncode", returncode),
                setattr(self, "stderr", stderr),
            )[0],
        },
    )

    def clone_repo(self, repo: str, dest: Path, *, timeout_s: int = 300) -> None:
        dest.mkdir(parents=True, exist_ok=True)
        for rel, content in self.clone_layout.items():
            t = dest / rel
            t.parent.mkdir(parents=True, exist_ok=True)
            t.write_text(content, encoding="utf-8")

    def tree_files(self, clone: Path, *, timeout_s: int = 30) -> list[str]:
        return []

    def merge_base(
        self,
        clone: Path,
        ref_a: str,
        ref_b: str,
        *,
        timeout_s: int = 30,
    ) -> str:
        return "fakebase"

    def diff_name_only(
        self,
        clone: Path,
        base_sha: str,
        *,
        timeout_s: int = 30,
    ) -> list[str]:
        return []


@dataclass
class _FakeCompleted:
    returncode: int = 0
    stdout: str = ""
    stderr: str = ""


@dataclass
class _FakeSubprocess:
    calls: list[list[str]] = field(default_factory=list)

    def run(
        self,
        args: list[str],
        capture_output: bool = False,
        text: bool = False,
        shell: bool = False,
        cwd: str | None = None,
        timeout: int | None = None,
    ) -> _FakeCompleted:
        assert shell is False
        self.calls.append(list(args))
        return _FakeCompleted(returncode=0, stdout="", stderr="")


class _RecordingSubprocessRunner:
    """Records run_role calls so we can assert the chain is alive."""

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
        self.calls.append({"role": role, "prompt": prompt, "claude_bin": claude_bin})
        return RoleResult(
            stdout="VERDICT: PASS\nREASON: gates green and diff implements spec\n",
            stderr="",
            exit_code=0,
            duration_s=0.5,
            token_usage={
                "input_tokens": 200,
                "output_tokens": 60,
                "cache_read_tokens": 0,
                "source": "claude_json",
            },
            killed=False,
        )


def test_validator_full_chain_routes_through_anthropic_cli_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Full chain: validator.run -> get_client -> AnthropicCliAdapter.invoke
    -> runner.run_role.

    Asserts (a) the factory returns a real AnthropicCliAdapter for the
    validator's hardcoded assignment, (b) the stubbed runner WAS called
    (the wire is alive), (c) Config.claude_bin reaches the subprocess
    call (iter-2 H2 regression guard), and (d) the prompt the adapter
    receives is BYTE-IDENTICAL to what
    :func:`holdout.build_critic_prompt` produces for the same six inputs
    -- the KDD-2 holdout dispatch-seam regression guard.
    """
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

    gh = _FakeGh.make()
    git = _FakeGit()
    sp = _FakeSubprocess()
    runner = _RecordingSubprocessRunner()

    from void_furnace.models import get_client

    client = get_client(validator._VALIDATOR_ASSIGNMENT)
    assert isinstance(client, AnthropicCliAdapter)

    result = validator.run(
        config,
        50,
        "R_INTEG_VAL",
        gh=gh,  # type: ignore[arg-type]
        runner=runner,  # type: ignore[arg-type]
        git=git,  # type: ignore[arg-type]
        subprocess_mod=sp,  # type: ignore[arg-type]
    )

    # Wire alive.
    # Phase M Step M4: primary slot tag is ``validator_primary`` post
    # split-critic dispatch. Adversarial slot is gated behind
    # DEEPSEEK_API_KEY (absent in test env) so only the primary call
    # lands on the recording runner.
    assert len(runner.calls) == 1
    assert runner.calls[0]["role"] == "validator_primary"
    # Iter-2 H2: Config.claude_bin must reach the subprocess call.
    assert runner.calls[0]["claude_bin"] == "/fake/claude"
    # Happy path posted a verdict.
    assert result.outcome == "VERDICT_POSTED"

    # KDD-2 holdout regression guard: the prompt the adapter received
    # MUST be byte-identical to what holdout.build_critic_prompt yields
    # for the same six inputs. Any drift here means the dispatch seam
    # has begun forwarding extra fields to the critic, which is exactly
    # the silent holdout-violation mode we engineer against.
    expected_prompt = holdout.build_critic_prompt(
        issue_body=gh.issues[42]["body"],
        diff=gh.pr_diffs[50],
        # Gate outputs from sp's empty stdout/stderr: validator combines
        # them through _combine() with an exit_code annotation. The
        # validator's pytest/ui-smoke selection uses substring matching;
        # the gate strings in _GATE_CLAUDE_MD include "pytest" and
        # "ui-smoke" so the same _combine() output flows in.
        pytest_output="\n[exit_code=0]\n",
        ui_smoke_output="\n[exit_code=0]\n",
        ci_status="ci: status=completed conclusion=success",
        gates=[
            "uv sync",
            "uv run pytest -q",
            "uv run ruff check .",
            "uv run ruff format --check .",
            "uv run mypy src",
            "bash scripts/ui-smoke.sh",
        ],
    )
    assert runner.calls[0]["prompt"] == expected_prompt


# ===========================================================================
# Phase OSS Step 12.5 (M5 model-routing wiring): validator.run resolves BOTH
# critic slots from the ACTIVE HARNESS, not the hardcoded constants. The v3
# soak proved the config was inert; these guard the wire end-to-end.
# ===========================================================================

_M5_CANNED_PASS = RoleResult(
    stdout="VERDICT: PASS\nREASON: gates green and diff implements spec\n",
    stderr="",
    exit_code=0,
    duration_s=0.1,
    token_usage={
        "input_tokens": 20,
        "output_tokens": 6,
        "cache_read_tokens": 0,
        "source": "claude_json",
    },
    killed=False,
)


def _m5_val_config(tmp_path: Path) -> Config:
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


def test_validator_run_consumes_harness_model_assignments_both_slots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """validator.run dispatches BOTH critic slots on the harness-configured
    assignments. With the active harness routing both slots to sentinel
    OPEN (ollama) models, the assignments passed to get_client are those
    sentinels -- and the adversarial slot RUNS without DEEPSEEK_API_KEY,
    proving the Step 12.5 credential check follows the resolved provider
    (v3's family-diverse open critic actually fires)."""
    _reset_cache_for_tests()
    # No DeepSeek key, no single-critic override: under the OLD hardcoded
    # gate the adversarial would be skipped; under M5 an open adversarial
    # still runs.
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("VF_OVERRIDE_VALIDATOR_MODE", raising=False)

    primary_sentinel = RoleAssignment(provider="ollama", model_id="sentinel-primary")
    adversarial_sentinel = RoleAssignment(provider="ollama", model_id="sentinel-adversarial")
    patch_resolver_snapshot(
        monkeypatch,
        {
            "validator_primary": primary_sentinel,
            "validator_adversarial": adversarial_sentinel,
        },
    )

    captured: list[RoleAssignment] = []
    monkeypatch.setattr(
        validator, "get_client", make_capturing_get_client(captured, _M5_CANNED_PASS)
    )

    validator.run(
        _m5_val_config(tmp_path),
        50,
        "R_M5_VAL",
        gh=_FakeGh.make(),  # type: ignore[arg-type]
        git=_FakeGit(),  # type: ignore[arg-type]
        subprocess_mod=_FakeSubprocess(),  # type: ignore[arg-type]
    )

    assert len(captured) == 2, "both critic slots must dispatch on an open adversarial"
    assert (captured[0].provider, captured[0].model_id) == ("ollama", "sentinel-primary")
    assert (captured[1].provider, captured[1].model_id) == ("ollama", "sentinel-adversarial")
    # Neither slot is the hardcoded closed constant.
    assert captured[0].provider != validator._VALIDATOR_PRIMARY_ASSIGNMENT.provider
    assert captured[1].provider != validator._VALIDATOR_ADVERSARIAL_ASSIGNMENT.provider


def test_validator_run_falls_back_to_constants_on_r8_catastrophe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On the R8 catastrophe path, validator.run falls back to the hardcoded
    constants -- primary anthropic_cli, and (without DEEPSEEK_API_KEY) the
    deepseek adversarial is gated off, so only the primary dispatches.
    Byte-identical to pre-M5 behaviour."""
    _reset_cache_for_tests()
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("VF_OVERRIDE_VALIDATOR_MODE", raising=False)
    patch_fallback_snapshot(monkeypatch)

    captured: list[RoleAssignment] = []
    monkeypatch.setattr(
        validator, "get_client", make_capturing_get_client(captured, _M5_CANNED_PASS)
    )

    validator.run(
        _m5_val_config(tmp_path),
        50,
        "R_M5_VAL_FB",
        gh=_FakeGh.make(),  # type: ignore[arg-type]
        git=_FakeGit(),  # type: ignore[arg-type]
        subprocess_mod=_FakeSubprocess(),  # type: ignore[arg-type]
    )

    # Primary falls back to the anthropic_cli constant; adversarial gated
    # off (deepseek constant, no key) -> single dispatch, as today.
    assert len(captured) == 1
    assert (captured[0].provider, captured[0].model_id) == (
        validator._VALIDATOR_PRIMARY_ASSIGNMENT.provider,
        validator._VALIDATOR_PRIMARY_ASSIGNMENT.model_id,
    )
