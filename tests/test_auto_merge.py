"""Tests for void_furnace.workflows.auto_merge.

Covers the five public outcomes plus a handful of edge cases:

  - MERGED (happy path): all-green CI -> gh.merge_pr called with
    squash + delete-branch, linked issue closed with the canonical
    auto-close comment
  - REVERTED_TO_NEEDS_FIX: at least one terminal check has a failing
    conclusion -> `factory:needs-fix` added, `factory:approved`
    removed, NO merge call
  - CI_PENDING_NOOP: at least one check still in flight -> no merge,
    no label change
  - ALREADY_MERGED_NOOP: PR.state in {MERGED, CLOSED} -> no merge,
    no label change, no issue close
  - MERGE_FAIL: gh.merge_pr raises -> best-effort label revert to
    `factory:needs-fix`

  Edge cases:
  - No linked issue on the merge path -> WARNING logged, merge still
    proceeds, no issue close attempted
  - issue close failure on otherwise-successful merge -> still returns
    MERGED (the merge is final; we don't undo it because the comment
    failed)
  - get_pr_checks raises -> CI_PENDING_NOOP (we skip the tick rather
    than merge blind or revert)
  - Wire-up: orchestrator dispatches `auto-merge` -> auto_merge.run
  - Action picker: `factory:approved` PR beats `factory:needs-fix` PR
    (auto-merge is the highest priority)

`gh` is injected via the workflow's keyword arg, matching the validator
test pattern.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from void_furnace.config import Config
from void_furnace.types import AutoMergeResult
from void_furnace.workflows import auto_merge

# ---------------------------------------------------------------------
# Helpers / stubs
# ---------------------------------------------------------------------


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
    )


@dataclass
class FakeGh:
    """Minimal in-memory `gh` stub for auto_merge tests."""

    pr_views: dict[int, dict[str, Any]] = field(default_factory=dict)
    pr_checks: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    label_ops: list[tuple[str, str, int, str]] = field(default_factory=list)
    merge_calls: list[tuple[str, int, bool, bool]] = field(default_factory=list)
    close_calls: list[tuple[str, int, str | None]] = field(default_factory=list)
    merge_should_raise: Exception | None = None
    close_should_raise: Exception | None = None
    checks_should_raise: Exception | None = None

    @classmethod
    def make(
        cls,
        *,
        pr_number: int = 50,
        issue_number: int | None = 42,
        state: str = "OPEN",
        checks: list[dict[str, Any]] | None = None,
    ) -> FakeGh:
        gh = cls()
        refs = [{"number": issue_number}] if issue_number is not None else []
        gh.pr_views[pr_number] = {
            "number": pr_number,
            "state": state,
            "headRefOid": "deadbeef",
            "closingIssuesReferences": refs,
            "labels": [{"name": "factory:approved"}],
        }
        gh.pr_checks[pr_number] = (
            checks
            if checks is not None
            else [{"name": "ci", "status": "completed", "conclusion": "success"}]
        )
        return gh

    # gh protocol used by auto_merge
    def get_pr_view(self, repo: str, pr_number: int) -> dict[str, Any]:
        return dict(self.pr_views[pr_number])

    def get_pr_checks(self, repo: str, pr_number: int) -> list[dict[str, Any]]:
        if self.checks_should_raise is not None:
            raise self.checks_should_raise
        return [dict(c) for c in self.pr_checks.get(pr_number, [])]

    def add_label(self, repo: str, issue_number: int, label: str) -> None:
        self.label_ops.append(("add", repo, issue_number, label))

    def remove_label(self, repo: str, issue_number: int, label: str) -> None:
        self.label_ops.append(("remove", repo, issue_number, label))

    def merge_pr(
        self,
        repo: str,
        pr_number: int,
        squash: bool = True,
        delete_branch: bool = True,
    ) -> None:
        self.merge_calls.append((repo, pr_number, squash, delete_branch))
        if self.merge_should_raise is not None:
            raise self.merge_should_raise

    def close_issue(self, repo: str, issue_number: int, comment_body: str | None = None) -> None:
        self.close_calls.append((repo, issue_number, comment_body))
        if self.close_should_raise is not None:
            raise self.close_should_raise


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    c = _config(tmp_path)
    c.ensure_dirs()
    return c


def _label_pairs(ops: list[tuple[str, str, int, str]]) -> list[tuple[str, str]]:
    return [(op, label) for (op, _repo, _num, label) in ops]


# ---------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------


def test_merged_happy_path_all_green_ci(cfg: Config) -> None:
    gh = FakeGh.make(pr_number=50, issue_number=42)
    result = auto_merge.run(cfg, 50, gh=gh)

    assert isinstance(result, AutoMergeResult)
    assert result.outcome == "MERGED"
    assert result.pr_number == 50
    assert result.issue_number == 42
    # Exactly one merge call with the right flags.
    assert gh.merge_calls == [("target/repo", 50, True, True)]
    # Issue closed with the canonical comment.
    assert len(gh.close_calls) == 1
    repo, issue, body = gh.close_calls[0]
    assert repo == "target/repo"
    assert issue == 42
    assert body == "Merged via #50. Issue auto-closed by void_furnace."


def test_merged_with_multiple_green_checks(cfg: Config) -> None:
    """Multiple successful checks all-green -> MERGED."""
    gh = FakeGh.make(
        checks=[
            {"name": "ci", "status": "completed", "conclusion": "success"},
            {"name": "lint", "status": "completed", "conclusion": "success"},
            {"name": "type", "status": "completed", "conclusion": "success"},
        ]
    )
    result = auto_merge.run(cfg, 50, gh=gh)
    assert result.outcome == "MERGED"
    assert len(gh.merge_calls) == 1


def test_merged_with_no_checks_treated_as_green(cfg: Config) -> None:
    """No checks reported -> not pending, not failing -> green by default.

    GitHub returning zero checks happens for repos without any CI
    workflow. Validator already approved, so we proceed.
    """
    gh = FakeGh.make(checks=[])
    result = auto_merge.run(cfg, 50, gh=gh)
    assert result.outcome == "MERGED"


# ---------------------------------------------------------------------
# CI failure -> revert
# ---------------------------------------------------------------------


def test_ci_failure_reverts_to_needs_fix(cfg: Config) -> None:
    gh = FakeGh.make(
        checks=[
            {"name": "ci", "status": "completed", "conclusion": "success"},
            {"name": "lint", "status": "completed", "conclusion": "failure"},
        ]
    )
    result = auto_merge.run(cfg, 50, gh=gh)

    assert result.outcome == "REVERTED_TO_NEEDS_FIX"
    # No merge happened.
    assert gh.merge_calls == []
    assert gh.close_calls == []
    # Both label ops happened: add needs-fix, remove approved.
    pairs = _label_pairs(gh.label_ops)
    assert ("add", "factory:needs-fix") in pairs
    assert ("remove", "factory:approved") in pairs


def test_ci_cancelled_reverts(cfg: Config) -> None:
    gh = FakeGh.make(checks=[{"name": "ci", "status": "completed", "conclusion": "cancelled"}])
    result = auto_merge.run(cfg, 50, gh=gh)
    assert result.outcome == "REVERTED_TO_NEEDS_FIX"
    assert gh.merge_calls == []


def test_ci_timed_out_reverts(cfg: Config) -> None:
    gh = FakeGh.make(checks=[{"name": "ci", "status": "completed", "conclusion": "timed_out"}])
    result = auto_merge.run(cfg, 50, gh=gh)
    assert result.outcome == "REVERTED_TO_NEEDS_FIX"


# ---------------------------------------------------------------------
# CI pending -> noop
# ---------------------------------------------------------------------


def test_ci_pending_noop(cfg: Config) -> None:
    gh = FakeGh.make(checks=[{"name": "ci", "status": "in_progress", "conclusion": None}])
    result = auto_merge.run(cfg, 50, gh=gh)

    assert result.outcome == "CI_PENDING_NOOP"
    # No merge, no labels.
    assert gh.merge_calls == []
    assert gh.label_ops == []
    assert gh.close_calls == []


def test_ci_queued_is_pending(cfg: Config) -> None:
    gh = FakeGh.make(
        checks=[
            {"name": "ci", "status": "completed", "conclusion": "success"},
            {"name": "lint", "status": "queued", "conclusion": None},
        ]
    )
    result = auto_merge.run(cfg, 50, gh=gh)
    assert result.outcome == "CI_PENDING_NOOP"


def test_pending_takes_priority_over_failure(cfg: Config) -> None:
    """If at least one check is still pending AND another already failed,
    the pending wins (don't revert until CI is fully terminal)."""
    gh = FakeGh.make(
        checks=[
            {"name": "lint", "status": "completed", "conclusion": "failure"},
            {"name": "ci", "status": "in_progress", "conclusion": None},
        ]
    )
    result = auto_merge.run(cfg, 50, gh=gh)
    assert result.outcome == "CI_PENDING_NOOP"
    assert gh.label_ops == []


def test_checks_fetch_transient_error_is_treated_as_pending(cfg: Config) -> None:
    """get_pr_checks raises GhTransient (rate-limit/5xx/timeout) ->
    CI_PENDING_NOOP. Retry on the next tick rather than merging blind."""
    from void_furnace.github import GhTransient

    gh = FakeGh.make()
    gh.checks_should_raise = GhTransient(["pr", "checks"], -1, "secondary rate limit hit")
    result = auto_merge.run(cfg, 50, gh=gh)
    assert result.outcome == "CI_PENDING_NOOP"
    assert gh.merge_calls == []
    assert gh.label_ops == []


def test_checks_fetch_permission_error_trusts_validator_and_merges(
    cfg: Config,
) -> None:
    """get_pr_checks raises a non-transient GhError (e.g. PAT lacks
    actions:read -> "Resource not accessible by personal access token")
    -> trust the validator and merge.

    Tier 2 2026-05-13 surfaced the dead-end: without that PAT scope,
    every tick after factory:approved looped on CI_PENDING_NOOP and the
    PR never merged. The factory:approved label can only have come from
    the validator, which ran the same gate commands locally, so CI is
    redundant gating, not the source of truth.
    """
    from void_furnace.github import GhError

    gh = FakeGh.make()
    gh.checks_should_raise = GhError(
        ["pr", "checks"],
        1,
        "GraphQL: Resource not accessible by personal access token",
    )
    result = auto_merge.run(cfg, 50, gh=gh)
    assert result.outcome == "MERGED"
    assert gh.merge_calls == [("target/repo", 50, True, True)]


def test_checks_fetch_unknown_field_trusts_validator(cfg: Config) -> None:
    """get_pr_checks raises non-transient on `gh pr checks --json` field
    mismatch ("Unknown JSON field: status") -> trust the validator.

    Surfaced on the live substrate when gh 2.92.0's `pr checks --json`
    didn't expose the `status` / `conclusion` fields the orchestrator
    code requests. Structural error, not transient -- retrying gains
    nothing.
    """
    from void_furnace.github import GhError

    gh = FakeGh.make()
    gh.checks_should_raise = GhError(["pr", "checks"], 1, 'Unknown JSON field: "status"')
    result = auto_merge.run(cfg, 50, gh=gh)
    assert result.outcome == "MERGED"
    assert gh.merge_calls == [("target/repo", 50, True, True)]


def test_checks_fetch_generic_exception_trusts_validator(cfg: Config) -> None:
    """Bare RuntimeError (non-GhTransient, non-GhError) also falls
    through to merge -- defensively trust the validator on any
    non-transient error, since retrying won't fix structural problems."""
    gh = FakeGh.make()
    gh.checks_should_raise = RuntimeError("something unexpected")
    result = auto_merge.run(cfg, 50, gh=gh)
    assert result.outcome == "MERGED"
    assert gh.merge_calls == [("target/repo", 50, True, True)]


# ---------------------------------------------------------------------
# Already finalized
# ---------------------------------------------------------------------


def test_already_merged_noop(cfg: Config) -> None:
    gh = FakeGh.make(state="MERGED")
    result = auto_merge.run(cfg, 50, gh=gh)
    assert result.outcome == "ALREADY_MERGED_NOOP"
    assert result.issue_number == 42
    assert gh.merge_calls == []
    assert gh.label_ops == []
    assert gh.close_calls == []


def test_already_closed_noop(cfg: Config) -> None:
    """A CLOSED PR is also finalized; never re-merge."""
    gh = FakeGh.make(state="CLOSED")
    result = auto_merge.run(cfg, 50, gh=gh)
    assert result.outcome == "ALREADY_MERGED_NOOP"
    assert gh.merge_calls == []


def test_already_merged_lowercase_state(cfg: Config) -> None:
    """gh sometimes returns the state in lowercase; normalize."""
    gh = FakeGh.make(state="merged")
    result = auto_merge.run(cfg, 50, gh=gh)
    assert result.outcome == "ALREADY_MERGED_NOOP"


# ---------------------------------------------------------------------
# Merge failure
# ---------------------------------------------------------------------


def test_merge_fail_reverts_label(cfg: Config) -> None:
    gh = FakeGh.make()
    gh.merge_should_raise = RuntimeError("merge conflict")
    result = auto_merge.run(cfg, 50, gh=gh)

    assert result.outcome == "MERGE_FAIL"
    assert "merge conflict" in result.reason
    # Best-effort label revert: add needs-fix, remove approved.
    pairs = _label_pairs(gh.label_ops)
    assert ("add", "factory:needs-fix") in pairs
    assert ("remove", "factory:approved") in pairs
    # No issue was closed (merge didn't succeed).
    assert gh.close_calls == []


# ---------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------


def test_no_linked_issue_logs_warning_but_still_merges(
    cfg: Config, caplog: pytest.LogCaptureFixture
) -> None:
    """Defensive guard: if a PR somehow reached `factory:approved`
    without a linked issue, we MUST NOT crash. Merge proceeds; we just
    log a WARNING and skip the issue close."""
    gh = FakeGh.make(issue_number=None)
    with caplog.at_level(logging.WARNING, logger="void_furnace.workflows.auto_merge"):
        result = auto_merge.run(cfg, 50, gh=gh)
    assert result.outcome == "MERGED"
    assert result.issue_number is None
    assert len(gh.merge_calls) == 1
    assert gh.close_calls == []
    assert any("no_linked_issue_on_merge" in record.message for record in caplog.records)


def test_close_issue_failure_still_returns_merged(
    cfg: Config, caplog: pytest.LogCaptureFixture
) -> None:
    """If the merge succeeds but issue close fails, the workflow result
    is still MERGED (the merge is final). We log a warning."""
    gh = FakeGh.make()
    gh.close_should_raise = RuntimeError("issue closed by another actor")
    with caplog.at_level(logging.WARNING, logger="void_furnace.workflows.auto_merge"):
        result = auto_merge.run(cfg, 50, gh=gh)
    assert result.outcome == "MERGED"
    assert any("close_issue_failed" in record.message for record in caplog.records)


def test_auto_merge_result_is_frozen() -> None:
    r = AutoMergeResult(
        outcome="MERGED",
        pr_number=1,
        issue_number=2,
        reason="x",
    )
    with pytest.raises(Exception):  # noqa: B017 -- FrozenInstanceError
        r.outcome = "MERGE_FAIL"  # type: ignore[misc]


def test_state_kwarg_accepted_but_unused(cfg: Config) -> None:
    """API parity: `state=` is accepted (matches other workflows) but
    the workflow does not call any methods on it."""

    class Sentinel:
        def __getattr__(self, name: str) -> Any:
            raise AssertionError(f"auto_merge.run must not touch state.{name}")

    gh = FakeGh.make()
    result = auto_merge.run(cfg, 50, gh=gh, state=Sentinel())
    assert result.outcome == "MERGED"


# ---------------------------------------------------------------------
# Linked-issue resolution edge cases
# ---------------------------------------------------------------------


def test_linked_issue_picks_first_integer(cfg: Config) -> None:
    """closingIssuesReferences with multiple refs picks the first integer."""
    gh = FakeGh.make()
    gh.pr_views[50]["closingIssuesReferences"] = [
        {"number": "not-an-int"},  # skipped
        {"number": 99},  # picked
        {"number": 100},
    ]
    result = auto_merge.run(cfg, 50, gh=gh)
    assert result.outcome == "MERGED"
    assert result.issue_number == 99
    assert gh.close_calls[0][1] == 99


def test_linked_issue_malformed_refs_treated_as_none(cfg: Config) -> None:
    gh = FakeGh.make()
    gh.pr_views[50]["closingIssuesReferences"] = "not-a-list"  # malformed
    result = auto_merge.run(cfg, 50, gh=gh)
    assert result.outcome == "MERGED"
    assert result.issue_number is None
    assert gh.close_calls == []


# ---------------------------------------------------------------------
# Wire-up: orchestrator dispatch + action priority
# ---------------------------------------------------------------------


def test_orchestrator_dispatches_auto_merge(cfg: Config) -> None:
    """Wire-up: `_dispatch_workflow` invokes auto_merge.run for the
    'auto-merge' action."""
    from void_furnace import orchestrator
    from void_furnace.cost import CostLedger
    from void_furnace.state import State

    gh = FakeGh.make()
    captured: dict[str, Any] = {}
    real_run = auto_merge.run

    def spy_run(
        config: Config,
        pr_number: int,
        *,
        gh: Any = None,
        state: Any = None,
    ) -> AutoMergeResult:
        captured["pr_number"] = pr_number
        return real_run(config, pr_number, gh=gh, state=state)

    auto_merge.run = spy_run  # type: ignore[assignment]
    try:
        action = orchestrator.Action(kind="auto-merge", issue_number=42, pr_number=50)
        state = State(cfg.db_path)
        cost = CostLedger(cfg.cost_ledger_path, cfg.runs_dir, cfg.daily_budget_usd)
        try:
            orchestrator._dispatch_workflow(action, cfg, state, gh, cost, "RID")
        finally:
            state.close()
        assert captured.get("pr_number") == 50
    finally:
        auto_merge.run = real_run  # type: ignore[assignment]


def test_action_priority_auto_merge_beats_fix_pr(cfg: Config) -> None:
    """When BOTH a `factory:approved` PR and a `factory:needs-fix` PR
    exist, the picker MUST return auto-merge."""
    from void_furnace import orchestrator

    class _Gh:
        def list_issues_by_label(self, repo: str, label: str) -> list[dict[str, Any]]:
            return []

        def _gh_json(self, args: list[str]) -> Any:
            if "--label" in args:
                label = args[args.index("--label") + 1]
                if label == "factory:approved":
                    return [{"number": 50, "closingIssuesReferences": [{"number": 42}]}]
                if label == "factory:needs-fix":
                    return [{"number": 60, "closingIssuesReferences": [{"number": 43}]}]
            return None

    action = orchestrator._pick_next_action(_Gh(), "target/repo")
    assert action is not None
    assert action.kind == "auto-merge"
    assert action.pr_number == 50
    assert action.issue_number == 42


def test_action_priority_auto_merge_beats_validate(cfg: Config) -> None:
    """auto-merge beats validate."""
    from void_furnace import orchestrator

    class _Gh:
        def list_issues_by_label(self, repo: str, label: str) -> list[dict[str, Any]]:
            return []

        def _gh_json(self, args: list[str]) -> Any:
            if "--label" in args:
                label = args[args.index("--label") + 1]
                if label == "factory:approved":
                    return [{"number": 50, "closingIssuesReferences": [{"number": 42}]}]
                if label == "factory:needs-review":
                    return [{"number": 70, "closingIssuesReferences": [{"number": 44}]}]
            return None

    action = orchestrator._pick_next_action(_Gh(), "target/repo")
    assert action is not None
    assert action.kind == "auto-merge"
