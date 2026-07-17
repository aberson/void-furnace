"""Tests for :mod:`void_furnace.replay` — offline critic replay framework.

Coverage matches the R7 brief:
  1. Happy path: replay fetches PR diff + linked-issue body, invokes
     critic with the supplied prompt, prints side-by-side report.
  2. Default prompt path is used when ``--prompt`` is omitted.
  3. Custom prompt path is read when ``--prompt`` is supplied.
  4. Original PASS + replay NEEDS_FIX → comparison surfaces the change.
  5. Read-only invariant: no ``gh.comment`` / ``gh.add_label`` /
     ``gh.remove_label`` calls anywhere on the replay path.
  6. Cost-ledger row carries ``role="critic-replay"`` so downstream
     filtering can distinguish replays from production critic runs.

Mocks `gh` + `subprocess_runner.run_role` so no real network or claude
subprocess is invoked.
"""

from __future__ import annotations

import io
import json
import os
from contextlib import redirect_stdout
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from void_furnace import main as main_module
from void_furnace import replay as replay_module
from void_furnace.config import Config
from void_furnace.cost import CostLedger
from void_furnace.harness import loader as _harness_loader
from void_furnace.models.protocol import RoleAssignment
from void_furnace.types import RoleResult

# ---------------------------------------------------------------------
# Fixtures / fakes
# ---------------------------------------------------------------------


def _config(tmp_path: Path) -> Config:
    """Build an isolated Config rooted at ``tmp_path``."""
    return Config(
        state_dir=tmp_path / "state",
        runs_dir=tmp_path / "runs",
        telemetry_dir=tmp_path / "telemetry",
        lock_dir=tmp_path / "lock",
        factory_repo="factory/repo",
        target_repo="target/repo",
        daily_budget_usd=10.0,
        claude_bin="/usr/bin/false",
    )


def _apply_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env = {
        "VF_STATE_DIR": str(tmp_path / "state"),
        "VF_RUNS_DIR": str(tmp_path / "runs"),
        "VF_TELEMETRY_DIR": str(tmp_path / "telemetry"),
        "VF_LOCK_DIR": str(tmp_path / "lock"),
        "VF_FACTORY_REPO": "factory/repo",
        "VF_TARGET_REPO": "target/repo",
        "VF_DAILY_BUDGET_USD": "10.0",
        "VF_CLAUDE_BIN": "/usr/bin/false",
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)


_DEFAULT_DIFF = (
    "diff --git a/src/calc/add.py b/src/calc/add.py\n"
    "--- a/src/calc/add.py\n+++ b/src/calc/add.py\n"
    "@@ -1,2 +1,4 @@\n"
    " from decimal import Decimal\n"
    "+def add(a, b):\n"
    "+    return Decimal(a) + Decimal(b)\n"
)

_ORIGINAL_VERDICT_COMMENT = (
    "<!-- factory:validator head=abc1234deadbe -->\n"
    "## Dark Factory Validation\n\n"
    "**Verdict:** PASS\n\n"
    "**Reason:** add(a,b) returns Decimal sum -- spec satisfied\n\n"
)


@dataclass
class FakeGh:
    """Recording fake `gh` module.

    Records EVERY method call so the read-only invariant test
    (``test_replay_does_not_post_comment``) can assert mutating
    methods were never reached.
    """

    pr_views: dict[int, dict[str, Any]] = field(default_factory=dict)
    pr_diffs: dict[int, str] = field(default_factory=dict)
    pr_comments: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    issues: dict[int, dict[str, Any]] = field(default_factory=dict)
    method_calls: list[tuple[str, tuple[Any, ...]]] = field(default_factory=list)

    @classmethod
    def make(
        cls,
        *,
        pr_number: int = 41,
        head_sha: str = "abc1234deadbeef99887766",
        issue_number: int = 35,
        issue_body: str = "Implement add(a, b) returning a Decimal sum.",
        diff: str = _DEFAULT_DIFF,
        comments: list[dict[str, Any]] | None = None,
    ) -> FakeGh:
        gh = cls()
        gh.pr_views[pr_number] = {
            "number": pr_number,
            "headRefOid": head_sha,
            "body": "## Dark Factory PR\nCloses #" + str(issue_number),
            "title": "factory: add",
            "closingIssuesReferences": [{"number": issue_number}],
        }
        gh.pr_diffs[pr_number] = diff
        gh.pr_comments[pr_number] = comments if comments is not None else []
        gh.issues[issue_number] = {
            "number": issue_number,
            "title": "Implement add",
            "body": issue_body,
            "labels": [],
            "state": "open",
        }
        return gh

    # --- read-only methods replay uses ---

    def get_pr_view(self, repo: str, pr_number: int) -> dict[str, Any]:
        self.method_calls.append(("get_pr_view", (repo, pr_number)))
        return dict(self.pr_views[pr_number])

    def get_pr_diff(self, repo: str, pr_number: int) -> str:
        self.method_calls.append(("get_pr_diff", (repo, pr_number)))
        return self.pr_diffs.get(pr_number, "")

    def get_pr_comments(self, repo: str, pr_number: int) -> list[dict[str, Any]]:
        self.method_calls.append(("get_pr_comments", (repo, pr_number)))
        return [dict(c) for c in self.pr_comments.get(pr_number, [])]

    def get_issue(self, repo: str, number: int) -> dict[str, Any]:
        self.method_calls.append(("get_issue", (repo, number)))
        if number not in self.issues:
            raise KeyError(number)
        return dict(self.issues[number])

    # --- mutating methods replay MUST NOT call ---

    def comment(self, repo: str, issue_number: int, body: str) -> None:
        self.method_calls.append(("comment", (repo, issue_number, body)))
        raise AssertionError("replay invoked gh.comment -- read-only invariant violated")

    def add_label(self, repo: str, issue_number: int, label: str) -> None:
        self.method_calls.append(("add_label", (repo, issue_number, label)))
        raise AssertionError("replay invoked gh.add_label -- read-only invariant violated")

    def remove_label(self, repo: str, issue_number: int, label: str) -> None:
        self.method_calls.append(("remove_label", (repo, issue_number, label)))
        raise AssertionError("replay invoked gh.remove_label -- read-only invariant violated")

    def merge_pr(self, *args: Any, **kwargs: Any) -> None:
        self.method_calls.append(("merge_pr", args))
        raise AssertionError("replay invoked gh.merge_pr -- read-only invariant violated")

    def close_issue(self, *args: Any, **kwargs: Any) -> None:
        self.method_calls.append(("close_issue", args))
        raise AssertionError("replay invoked gh.close_issue -- read-only invariant violated")


_DEFAULT_USAGE: dict[str, int | str] = {
    "input_tokens": 200,
    "output_tokens": 50,
    "cache_read_tokens": 0,
    "source": "claude_json",
}


class FakeRunner:
    """Stub for :mod:`subprocess_runner`.

    Records every ``run_role`` invocation so tests can assert the role
    tag (``"critic-replay"``), the prompt body sent to claude, and the
    timeout cap.
    """

    def __init__(
        self,
        *,
        stdout: str = "VERDICT: PASS\nREASON: replay says spec satisfied\n",
        exit_code: int = 0,
        killed: bool = False,
        token_usage: dict[str, int | str] | None = None,
    ) -> None:
        self.stdout = stdout
        self.exit_code = exit_code
        self.killed = killed
        self.token_usage = token_usage if token_usage is not None else dict(_DEFAULT_USAGE)
        self.calls: list[dict[str, Any]] = []

    def run_role(
        self,
        role: str,
        prompt: str,
        cwd: Path,
        timeout_s: int,
        claude_bin: str = "",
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
            }
        )
        return RoleResult(
            stdout=self.stdout,
            stderr="",
            exit_code=self.exit_code,
            duration_s=0.01,
            token_usage=self.token_usage,
            killed=self.killed,
        )


# ---------------------------------------------------------------------
# 1. Happy path
# ---------------------------------------------------------------------


def test_replay_fetches_pr_diff_and_invokes_critic(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    cfg.ensure_dirs()
    gh = FakeGh.make()
    runner = FakeRunner()

    report, comparison = replay_module.run_replay(
        cfg,
        pr_number=41,
        gh=gh,
        runner=runner,
    )

    # The critic role subprocess was invoked exactly once with the
    # critic-replay role tag + 10-min cap (mirroring validator).
    assert len(runner.calls) == 1
    call = runner.calls[0]
    assert call["role"] == replay_module.REPLAY_ROLE
    assert call["timeout_s"] == replay_module.REPLAY_TIMEOUT_S
    # The prompt body must contain the fetched diff verbatim AND the
    # linked-issue body verbatim (holdout-shaped substitution).
    assert "def add(a, b):" in call["prompt"]
    assert "Implement add(a, b) returning a Decimal sum." in call["prompt"]

    # The CLI report mentions the PR + head SHA + the replay verdict.
    assert "REPLAY PR #41" in report
    assert "abc1234deadb" in report  # 12-char prefix
    assert "REPLAY VERDICT:   PASS" in report

    # Comparison object correctly classifies agreement when no original
    # verdict comment is present.
    assert comparison.original is None
    assert comparison.replay.verdict == "PASS"
    assert comparison.agreement == "NO ORIGINAL"


# ---------------------------------------------------------------------
# 2. Default prompt path is used when --prompt is omitted
# ---------------------------------------------------------------------


def test_replay_uses_default_prompt_when_unspecified(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    cfg.ensure_dirs()
    gh = FakeGh.make()
    runner = FakeRunner()

    report, _ = replay_module.run_replay(cfg, pr_number=41, gh=gh, runner=runner)

    default_path = replay_module._default_prompt_path()
    assert default_path.exists(), "bundled critic.md must exist for the default path"
    # The report identifies the prompt template path it used.
    assert str(default_path) in report

    # The prompt body bears the marker text from the bundled template,
    # confirming the default was actually loaded (not just named).
    prompt_used = runner.calls[0]["prompt"]
    assert "Dark Factory Validation (Critic role)" in prompt_used


# ---------------------------------------------------------------------
# 3. Custom prompt path is read when --prompt is supplied
# ---------------------------------------------------------------------


def test_replay_uses_custom_prompt_when_specified(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    cfg.ensure_dirs()
    gh = FakeGh.make()
    runner = FakeRunner()

    custom = tmp_path / "candidate_critic.md"
    custom.write_text(
        "# Candidate critic prompt\n"
        "Issue:\n<issue_body>\n{issue_body}\n</issue_body>\n"
        "Diff:\n<diff>\n{diff}\n</diff>\n"
        "VERDICT: NEEDS_FIX\nREASON: from candidate template\n",
        encoding="utf-8",
    )

    report, _ = replay_module.run_replay(
        cfg,
        pr_number=41,
        prompt_path=custom,
        gh=gh,
        runner=runner,
    )

    assert str(custom) in report
    prompt_used = runner.calls[0]["prompt"]
    assert "Candidate critic prompt" in prompt_used
    # Substitutions still happened on the custom template.
    assert "Implement add(a, b)" in prompt_used
    assert "def add(a, b):" in prompt_used


def test_replay_raises_clear_error_when_prompt_path_missing(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    cfg.ensure_dirs()
    gh = FakeGh.make()
    runner = FakeRunner()
    missing = tmp_path / "does_not_exist.md"

    with pytest.raises(FileNotFoundError, match="does_not_exist"):
        replay_module.run_replay(
            cfg,
            pr_number=41,
            prompt_path=missing,
            gh=gh,
            runner=runner,
        )


# ---------------------------------------------------------------------
# 4. Side-by-side comparison surfaces verdict change
# ---------------------------------------------------------------------


def test_replay_compares_verdicts_side_by_side(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    cfg.ensure_dirs()
    gh = FakeGh.make(
        comments=[
            {
                "body": _ORIGINAL_VERDICT_COMMENT,
                "createdAt": "2026-05-21T06:42:00Z",
            }
        ],
    )
    # Replay produces a different verdict than the original.
    runner = FakeRunner(stdout="VERDICT: NEEDS_FIX\nREASON: missing overflow test\n")

    report, comparison = replay_module.run_replay(
        cfg,
        pr_number=41,
        gh=gh,
        runner=runner,
    )

    assert comparison.original is not None
    assert comparison.original.verdict == "PASS"
    assert comparison.replay.verdict == "NEEDS_FIX"
    assert "OUTCOME CHANGED (PASS -> NEEDS_FIX)" in comparison.agreement

    # Both verdicts visible side-by-side in the report.
    assert "ORIGINAL VERDICT: PASS" in report
    assert "spec satisfied" in report
    assert "REPLAY VERDICT:   NEEDS_FIX" in report
    assert "missing overflow test" in report
    assert "AGREEMENT: OUTCOME CHANGED" in report


def test_replay_reason_diff_when_outcomes_agree(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    cfg.ensure_dirs()
    gh = FakeGh.make(
        comments=[
            {
                "body": _ORIGINAL_VERDICT_COMMENT,
                "createdAt": "2026-05-21T06:42:00Z",
            }
        ],
    )
    # Same verdict, different reason text.
    runner = FakeRunner(stdout="VERDICT: PASS\nREASON: alternative justification from new prompt\n")

    report, comparison = replay_module.run_replay(
        cfg,
        pr_number=41,
        gh=gh,
        runner=runner,
    )

    assert comparison.agreement == "AGREE"
    assert "REASON DIFF" in report
    assert "spec satisfied" in report  # original
    assert "alternative justification" in report  # replay


# ---------------------------------------------------------------------
# 5. Read-only invariant: NO PR-write side effects
# ---------------------------------------------------------------------


def test_replay_does_not_post_comment(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    cfg.ensure_dirs()
    gh = FakeGh.make(
        comments=[
            {
                "body": _ORIGINAL_VERDICT_COMMENT,
                "createdAt": "2026-05-21T06:42:00Z",
            }
        ],
    )
    runner = FakeRunner(stdout="VERDICT: REJECT\nREASON: replay disagrees\n")

    # FakeGh's mutating methods raise AssertionError if called; this
    # call must complete without ever invoking them.
    replay_module.run_replay(cfg, pr_number=41, gh=gh, runner=runner)

    method_names = [name for name, _ in gh.method_calls]
    forbidden = {"comment", "add_label", "remove_label", "merge_pr", "close_issue"}
    assert not (forbidden & set(method_names)), (
        f"replay invoked a mutating gh method: {method_names}"
    )


# ---------------------------------------------------------------------
# 6. Cost-ledger row tagged with critic-replay role
# ---------------------------------------------------------------------


def test_replay_records_cost_with_critic_replay_role(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    cfg.ensure_dirs()
    gh = FakeGh.make()
    runner = FakeRunner()

    ledger = CostLedger(cfg.cost_ledger_path, cfg.runs_dir, cfg.daily_budget_usd)
    replay_module.run_replay(
        cfg,
        pr_number=41,
        gh=gh,
        runner=runner,
        cost_ledger=ledger,
    )

    assert cfg.cost_ledger_path.exists()
    rows = [
        json.loads(line)
        for line in cfg.cost_ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(rows) == 1
    row = rows[0]
    assert row["role"] == replay_module.REPLAY_ROLE
    assert row["role"] == "critic-replay"
    assert row["input_tokens"] == 200
    assert row["output_tokens"] == 50
    # usd_signal computed via cost.synth_usd_signal -- not asserted here
    # because the rate-card is in cost.py; we just need it to be non-zero
    # since source != "ollama-*".
    assert isinstance(row["usd_signal"], float)
    assert row["usd_signal"] > 0.0


def test_replay_skips_cost_record_when_token_usage_missing(tmp_path: Path) -> None:
    """If the runner returns ``token_usage=None``, no cost row is written.

    Mirrors the cost-record-skip behavior in validator.run; replay should
    not synthesize a fake row from the prompt body alone.
    """
    cfg = _config(tmp_path)
    cfg.ensure_dirs()
    gh = FakeGh.make()
    runner = FakeRunner(token_usage=None)  # simulate runner returning None
    # bypass via __init__ explicit override
    runner.token_usage = None  # type: ignore[assignment]

    ledger = CostLedger(cfg.cost_ledger_path, cfg.runs_dir, cfg.daily_budget_usd)
    replay_module.run_replay(
        cfg,
        pr_number=41,
        gh=gh,
        runner=runner,
        cost_ledger=ledger,
    )

    # Note: ledger writer creates the parent dir but does NOT touch the
    # file until a row is recorded.
    assert not cfg.cost_ledger_path.exists()


# ---------------------------------------------------------------------
# CLI integration -- argparse wiring
# ---------------------------------------------------------------------


def test_cli_wires_replay_subcommand(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``void_furnace replay 41`` reaches the cmd_replay handler.

    Patches ``replay_module.run_replay`` to a stub so we don't need a
    real claude/gh setup; the test confirms the argparse wiring +
    arg-flow is correct (PR number is parsed as int, --prompt is None
    by default, --repo is None by default).
    """
    _apply_env(monkeypatch, tmp_path)

    captured: dict[str, Any] = {}

    def _stub_run_replay(
        config: Config,
        pr_number: int,
        *,
        prompt_path: Path | None = None,
        repo: str | None = None,
        **_kwargs: Any,
    ) -> tuple[str, Any]:
        captured["pr_number"] = pr_number
        captured["prompt_path"] = prompt_path
        captured["repo"] = repo
        return ("stub-report\n", None)

    monkeypatch.setattr(replay_module, "run_replay", _stub_run_replay)

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = main_module.main(["replay", "41"])
    assert rc == 0
    assert captured["pr_number"] == 41
    assert captured["prompt_path"] is None
    assert captured["repo"] is None
    assert "stub-report" in buf.getvalue()


def test_cli_passes_prompt_and_repo_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _apply_env(monkeypatch, tmp_path)
    captured: dict[str, Any] = {}

    def _stub(
        config: Config,
        pr_number: int,
        *,
        prompt_path: Path | None = None,
        repo: str | None = None,
        **_kwargs: Any,
    ) -> tuple[str, Any]:
        captured["pr_number"] = pr_number
        captured["prompt_path"] = prompt_path
        captured["repo"] = repo
        return ("ok\n", None)

    monkeypatch.setattr(replay_module, "run_replay", _stub)

    custom = tmp_path / "alt_critic.md"
    custom.write_text("placeholder", encoding="utf-8")

    rc = main_module.main(["replay", "99", "--prompt", str(custom), "--repo", "other/repo"])
    assert rc == 0
    assert captured["pr_number"] == 99
    assert captured["prompt_path"] == custom
    assert captured["repo"] == "other/repo"


def test_cli_returns_1_when_prompt_file_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CLI must surface FileNotFoundError as exit-1, not crash with traceback."""
    _apply_env(monkeypatch, tmp_path)
    missing = tmp_path / "ghost.md"
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = main_module.main(["replay", "41", "--prompt", str(missing)])
    assert rc == 1
    assert "replay error" in buf.getvalue()


# ---------------------------------------------------------------------
# Linked-issue resolution edge cases
# ---------------------------------------------------------------------


def test_replay_falls_back_when_no_linked_issue(tmp_path: Path) -> None:
    """When ``closingIssuesReferences`` is empty, replay continues with a
    placeholder spec body so the operator can still iterate on prompt
    mechanics. (Production validator NO_LINKED_ISSUE path refuses -- but
    that's a hold-out safety stance; replay is operator-driven debug.)
    """
    cfg = _config(tmp_path)
    cfg.ensure_dirs()
    gh = FakeGh.make()
    # Strip the closing-issue references.
    gh.pr_views[41]["closingIssuesReferences"] = []
    runner = FakeRunner()

    report, comparison = replay_module.run_replay(cfg, pr_number=41, gh=gh, runner=runner)

    # No crash; replay proceeded with a placeholder body.
    prompt_used = runner.calls[0]["prompt"]
    assert "no linked issue resolved" in prompt_used
    assert comparison.replay.verdict in {"PASS", "NEEDS_FIX", "REJECT"}
    assert "REPLAY VERDICT:" in report


def test_replay_uses_repo_override_when_supplied(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    cfg.ensure_dirs()
    gh = FakeGh.make()
    runner = FakeRunner()

    replay_module.run_replay(
        cfg,
        pr_number=41,
        repo="custom/override",
        gh=gh,
        runner=runner,
    )

    # All read methods received the override repo, not config.target_repo.
    repos_seen = {
        args[0]
        for name, args in gh.method_calls
        if name in {"get_pr_view", "get_pr_diff", "get_pr_comments"}
    }
    assert repos_seen == {"custom/override"}


# ---------------------------------------------------------------------
# Sanity: ensure cost ledger respects daily budget guard semantics
# ---------------------------------------------------------------------


def test_replay_cost_row_includes_critic_replay_tag_distinct_from_validator(
    tmp_path: Path,
) -> None:
    """Aggregator filters need ``role == "critic-replay"`` to be a string
    that is NOT one of ``triage``/``coder``/``validator`` so existing
    per-role queries don't accidentally absorb replay spend.
    """
    cfg = _config(tmp_path)
    cfg.ensure_dirs()
    gh = FakeGh.make()
    runner = FakeRunner()

    ledger = CostLedger(cfg.cost_ledger_path, cfg.runs_dir, cfg.daily_budget_usd)
    replay_module.run_replay(cfg, pr_number=41, gh=gh, runner=runner, cost_ledger=ledger)

    rows = [
        json.loads(line)
        for line in cfg.cost_ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert rows[0]["role"] not in {"triage", "coder", "validator", "retro"}
    assert rows[0]["role"] == "critic-replay"


# ---------------------------------------------------------------------
# Verdict-parse-failure path on replay
# ---------------------------------------------------------------------


def test_replay_handles_unparseable_critic_output(tmp_path: Path) -> None:
    """If the critic stdout has no ``VERDICT:`` marker, replay reports
    ``NEEDS_FIX`` with reason ``parse_failure`` per the shared parser's
    reject-bias convention -- the operator sees this and knows the
    candidate prompt produced unparseable output.
    """
    cfg = _config(tmp_path)
    cfg.ensure_dirs()
    gh = FakeGh.make()
    runner = FakeRunner(stdout="model rambled without producing a verdict marker")

    _, comparison = replay_module.run_replay(cfg, pr_number=41, gh=gh, runner=runner)

    assert comparison.replay.verdict == "NEEDS_FIX"
    assert comparison.replay.reason == "parse_failure"


# ---------------------------------------------------------------------
# Phase OSS Step 12.5 (M5 model-routing wiring): run_replay resolves the
# replay model from the ACTIVE HARNESS, not the hardcoded constant.
# ---------------------------------------------------------------------


class _CannedReplayClient:
    """Stub ModelClient returning a fixed PASS verdict so run_replay can
    proceed; the routing tests assert on the captured assignment."""

    provider = "ollama"

    def invoke(
        self,
        role: str,
        prompt: str,
        *,
        assignment: RoleAssignment,
        cwd: Path,
        timeout_s: int,
        run_dir: Any = None,
        claude_bin: str | None = None,
    ) -> RoleResult:
        return RoleResult(
            stdout="VERDICT: PASS\nREASON: replay says spec satisfied\n",
            stderr="",
            exit_code=0,
            duration_s=0.01,
            token_usage={
                "input_tokens": 1,
                "output_tokens": 1,
                "cache_read_tokens": 0,
                "source": "ollama-token-count",
            },
            killed=False,
        )


def test_replay_run_consumes_harness_model_assignment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """run_replay dispatches on the harness-configured replay assignment, not
    the hardcoded constant. With the active harness routing replay to a
    sentinel ollama model, the assignment passed to get_client is that
    sentinel -- proving the operator replay path also consumes models.toml."""
    cfg = _config(tmp_path)
    cfg.ensure_dirs()
    sentinel = RoleAssignment(provider="ollama", model_id="sentinel-replay")
    snap = _harness_loader.HarnessSnapshot(
        version="vtest-m5", prompts={}, models={"replay": sentinel}
    )
    monkeypatch.setattr(_harness_loader, "current", lambda: snap)

    captured: list[RoleAssignment] = []

    def _capturing_get_client(assignment: RoleAssignment) -> _CannedReplayClient:
        captured.append(assignment)
        return _CannedReplayClient()

    monkeypatch.setattr(replay_module, "get_client", _capturing_get_client)

    replay_module.run_replay(cfg, pr_number=41, gh=FakeGh.make(), runner=FakeRunner())

    assert len(captured) == 1
    assert (captured[0].provider, captured[0].model_id) == ("ollama", "sentinel-replay")
    assert captured[0].provider != replay_module._REPLAY_ASSIGNMENT.provider


def test_replay_run_falls_back_to_constant_on_r8_catastrophe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On the R8 catastrophe path, run_replay falls back to the hardcoded
    anthropic_cli constant -- byte-identical to pre-M5 behaviour."""
    cfg = _config(tmp_path)
    cfg.ensure_dirs()
    monkeypatch.setattr(_harness_loader, "current", _harness_loader._fallback_snapshot)

    captured: list[RoleAssignment] = []

    def _capturing_get_client(assignment: RoleAssignment) -> _CannedReplayClient:
        captured.append(assignment)
        return _CannedReplayClient()

    monkeypatch.setattr(replay_module, "get_client", _capturing_get_client)

    replay_module.run_replay(cfg, pr_number=41, gh=FakeGh.make(), runner=FakeRunner())

    assert len(captured) == 1
    assert (captured[0].provider, captured[0].model_id) == (
        replay_module._REPLAY_ASSIGNMENT.provider,
        replay_module._REPLAY_ASSIGNMENT.model_id,
    )


# Self-check: an unrelated env var doesn't leak into the test config.
@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(os.environ):
        if key.startswith("VF_") and key not in {"VF_FACTORY_REPO"}:
            monkeypatch.delenv(key, raising=False)
