"""Behavior tests for flow_state.collect_issue_stages().

Exercises the cross-reference reconciliation in isolation: state.db
fixture (real sqlite via void_furnace.state.State), JSONL + runs/
fixtures (tmp_path files), and a stub GhRunner returning canned
GhIssue records.

Partial-state inputs:
- empty state.db file
- missing ticks.jsonl
- empty runs/
- GH returns empty (no issues)
"""

from __future__ import annotations

import json
from pathlib import Path

from void_furnace.config import Config
from void_furnace.labels import ALL_LABELS, LabelGroup
from void_furnace.state import State
from void_furnace_ui.services._gh import GhClosedIssue, GhIssue, GhPR, GhRunner
from void_furnace_ui.services.flow_state import (
    _ADVANCEMENT_RANK,
    _ESCALATION_STATES,
    _read_readiness_enrichments,
    _read_readiness_verdicts,
    _read_triage_verdicts,
    _reconcile_effective_state,
    collect_issue_stages,
    collect_recent_completions,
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
        repo_root=tmp_path / "repo",
    )


class _StubGhRunner(GhRunner):
    def __init__(
        self,
        issues: tuple[GhIssue, ...],
        closed: tuple[GhClosedIssue, ...] = (),
        pr_labels_by_issue: dict[int, tuple[str, ...]] | None = None,
        merged_prs: tuple[int, ...] = (),
        pr_number_by_issue: dict[int, int] | None = None,
    ) -> None:
        super().__init__(gh_bin="gh")
        self._issues = issues
        self._closed = closed
        # F1: canned linked-PR labels per issue number. A missing key ->
        # `()` (no linked PR / no factory:* label on the PR).
        self._pr_labels_by_issue = pr_labels_by_issue or {}
        # Merged-completions fix: canned merged-PR numbers (-> list_merged_prs)
        # and canned issue->linked-PR-number mapping (-> get_pr_number_for_issue).
        self._merged_prs = merged_prs
        self._pr_number_by_issue = pr_number_by_issue or {}
        # Records every issue number get_pr_labels_for_issue was called
        # with, so tests can assert the bounded-fetch policy (no fetch
        # for triaging/accepted/rejected/escalation issues).
        self.pr_label_fetches: list[int] = []
        # Same, for get_pr_number_for_issue on the recently-completed path:
        # a labeled closed issue must NOT trigger a linked-PR lookup.
        self.pr_number_fetches: list[int] = []

    def list_issues(self, repo: str) -> tuple[GhIssue, ...]:  # type: ignore[override]
        return self._issues

    def list_recently_closed(  # type: ignore[override]
        self, repo: str, limit: int = 40
    ) -> tuple[GhClosedIssue, ...]:
        return self._closed

    def get_pr_labels_for_issue(  # type: ignore[override]
        self, repo: str, issue_number: int
    ) -> tuple[str, ...]:
        self.pr_label_fetches.append(issue_number)
        return self._pr_labels_by_issue.get(issue_number, ())

    def list_merged_prs(self, repo: str) -> tuple[GhPR, ...]:  # type: ignore[override]
        return tuple(
            GhPR(number=n, title=f"PR {n}", merged_at="2026-05-29T19:00:00Z", url="")
            for n in self._merged_prs
        )

    def merged_pr_numbers_on_master(self, repo: str) -> frozenset[int]:  # type: ignore[override]
        # Completion tests treat the canned merged PRs as still on master
        # (the on-master ancestry scoping itself is unit-tested in test_gh.py).
        return frozenset(self._merged_prs)

    def get_pr_number_for_issue(  # type: ignore[override]
        self, repo: str, issue_number: int
    ) -> int | None:
        self.pr_number_fetches.append(issue_number)
        return self._pr_number_by_issue.get(issue_number)


def _mk_closed(
    number: int,
    title: str,
    labels: tuple[str, ...] = (),
    closed_at: str = "2026-05-29T20:00:00Z",
    state_reason: str = "not_planned",
) -> GhClosedIssue:
    return GhClosedIssue(
        number=number,
        title=title,
        labels=labels,
        closed_at=closed_at,
        state_reason=state_reason,
    )


def _mk_issue(
    number: int,
    title: str,
    labels: tuple[str, ...] = (),
    created_at: str = "2026-05-13T00:00:00+00:00",
    updated_at: str = "2026-05-13T00:00:00+00:00",
) -> GhIssue:
    return GhIssue(
        number=number,
        title=title,
        labels=labels,
        created_at=created_at,
        updated_at=updated_at,
    )


def test_no_gh_issues_returns_empty(tmp_path: Path) -> None:
    config = _config(tmp_path)
    stages = collect_issue_stages(config, _StubGhRunner(()))
    assert stages == ()


def test_partial_state_safe_with_no_substrate_files(tmp_path: Path) -> None:
    """No state.db, no ticks, no runs -> still returns one stage per GH issue."""
    config = _config(tmp_path)
    gh = _StubGhRunner((_mk_issue(1, "fresh issue"),))

    stages = collect_issue_stages(config, gh)

    assert len(stages) == 1
    stage = stages[0]
    assert stage.issue_number == 1
    assert stage.title == "fresh issue"
    # No factory:* label -> UNLABELED (was INTAKE pre-2026-05-20; that
    # mis-classified mid-iteration state-machine gaps as "ready for fresh
    # intake" when in fact the factory might be actively working the PR
    # side of the issue. UNLABELED makes the absence explicit).
    assert stage.group == LabelGroup.UNLABELED
    assert stage.stage_label is None
    assert stage.active_run_id is None
    assert stage.active_role is None
    assert stage.most_recent_run_id is None
    assert stage.fix_attempts == 0
    assert stage.role_attempts == {}
    assert stage.last_tick_at is None


def test_factory_label_resolves_to_group(tmp_path: Path) -> None:
    config = _config(tmp_path)
    gh = _StubGhRunner(
        (
            _mk_issue(1, "triaging", labels=("factory:triaging",)),
            _mk_issue(2, "in-flight", labels=("factory:in-progress",)),
            _mk_issue(3, "approved", labels=("factory:approved",)),
        )
    )

    stages = collect_issue_stages(config, gh)

    by_num = {s.issue_number: s for s in stages}
    assert by_num[1].group == LabelGroup.INTAKE
    assert by_num[1].stage_label == "factory:triaging"
    assert by_num[2].group == LabelGroup.IN_FLIGHT
    assert by_num[3].group == LabelGroup.TERMINAL_OK


def test_active_lock_populates_run_and_role(tmp_path: Path) -> None:
    config = _config(tmp_path)
    config.state_dir.mkdir(parents=True, exist_ok=True)
    with State(config.db_path) as state:
        state.acquire_target_lock(issue_number=42, role="coder", run_id="abc123", timeout_s=600)

    gh = _StubGhRunner((_mk_issue(42, "in-flight", labels=("factory:in-progress",)),))
    [stage] = collect_issue_stages(config, gh)

    assert stage.active_run_id == "abc123"
    assert stage.active_role == "coder"


def test_fix_and_role_attempts_surface(tmp_path: Path) -> None:
    config = _config(tmp_path)
    config.state_dir.mkdir(parents=True, exist_ok=True)
    with State(config.db_path) as state:
        state.increment_fix_attempts(issue_number=7, last_pr_number=99)
        state.increment_fix_attempts(issue_number=7, last_pr_number=100)
        state.increment_role_attempts(issue_number=7, role="triage")
        state.increment_role_attempts(issue_number=7, role="validator")
        state.increment_role_attempts(issue_number=7, role="validator")

    gh = _StubGhRunner((_mk_issue(7, "retry-budget"),))
    [stage] = collect_issue_stages(config, gh)

    assert stage.fix_attempts == 2
    assert stage.role_attempts == {"triage": 1, "validator": 2}


def test_ticks_most_recent_per_issue_wins(tmp_path: Path) -> None:
    config = _config(tmp_path)
    config.telemetry_dir.mkdir(parents=True, exist_ok=True)
    rows = [
        {
            "ts": "2026-05-13T00:00:00+00:00",
            "action": "triage",
            "decision": "accepted",
            "issue_number": 5,
        },
        {
            "ts": "2026-05-13T10:00:00+00:00",
            "action": "coder",
            "decision": "PR_OPENED",
            "issue_number": 5,
        },
        {  # different issue -- shouldn't pollute issue 5
            "ts": "2026-05-13T11:00:00+00:00",
            "action": "triage",
            "decision": "rejected",
            "issue_number": 6,
        },
    ]
    config.ticks_path.write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n",
        encoding="utf-8",
    )

    gh = _StubGhRunner((_mk_issue(5, "x"), _mk_issue(6, "y")))
    stages = {s.issue_number: s for s in collect_issue_stages(config, gh)}

    assert stages[5].last_tick_at == "2026-05-13T10:00:00+00:00"
    assert stages[5].last_tick_action == "coder"
    assert stages[5].last_tick_decision == "PR_OPENED"
    assert stages[6].last_tick_action == "triage"


def test_runs_dir_scan_picks_most_recent_per_issue(tmp_path: Path) -> None:
    config = _config(tmp_path)
    config.runs_dir.mkdir(parents=True, exist_ok=True)

    # Older run for issue 5.
    (config.runs_dir / "01HYZAA").mkdir()
    (config.runs_dir / "01HYZAA" / "meta.json").write_text(
        json.dumps(
            {
                "run_id": "01HYZAA",
                "issue_number": 5,
                "role": "triage",
                "started_at": "2026-05-13T08:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )
    # Newer run for issue 5.
    (config.runs_dir / "01HYZBB").mkdir()
    (config.runs_dir / "01HYZBB" / "meta.json").write_text(
        json.dumps(
            {
                "run_id": "01HYZBB",
                "issue_number": 5,
                "role": "coder",
                "started_at": "2026-05-13T10:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )

    gh = _StubGhRunner((_mk_issue(5, "x"),))
    [stage] = collect_issue_stages(config, gh)

    assert stage.most_recent_run_id == "01HYZBB"
    assert stage.most_recent_run_started_at == "2026-05-13T10:00:00+00:00"


def test_sorts_active_first_then_by_last_tick(tmp_path: Path) -> None:
    config = _config(tmp_path)
    config.state_dir.mkdir(parents=True, exist_ok=True)
    config.telemetry_dir.mkdir(parents=True, exist_ok=True)

    # Issue 1: has active lock.
    with State(config.db_path) as state:
        state.acquire_target_lock(issue_number=1, role="coder", run_id="r1", timeout_s=600)
    # Issue 2: no lock, recent tick.
    # Issue 3: no lock, older tick.
    rows = [
        {"ts": "2026-05-13T10:00:00+00:00", "action": "a", "decision": "d", "issue_number": 2},
        {"ts": "2026-05-13T08:00:00+00:00", "action": "a", "decision": "d", "issue_number": 3},
    ]
    config.ticks_path.write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n",
        encoding="utf-8",
    )

    gh = _StubGhRunner(
        (
            _mk_issue(1, "active"),
            _mk_issue(2, "recent"),
            _mk_issue(3, "older"),
        )
    )
    stages = collect_issue_stages(config, gh)

    assert [s.issue_number for s in stages] == [1, 2, 3]


def test_corrupt_state_db_does_not_crash(tmp_path: Path) -> None:
    """A non-sqlite file at db_path -> empty maps, no exception."""
    config = _config(tmp_path)
    config.state_dir.mkdir(parents=True, exist_ok=True)
    config.db_path.write_bytes(b"this is not sqlite \x00\x01\x02")

    gh = _StubGhRunner((_mk_issue(1, "x"),))
    stages = collect_issue_stages(config, gh)
    assert len(stages) == 1
    assert stages[0].fix_attempts == 0
    assert stages[0].role_attempts == {}


def test_age_and_status_populated_from_label_transitions(tmp_path: Path) -> None:
    """When a transition row exists for the current label, IssueStage
    must surface current_label_age_seconds (positive, sane) +
    current_label_status (computed via _dwell.compute_status).
    """
    from datetime import UTC, datetime, timedelta

    config = _config(tmp_path)

    # Seed a label_transitions row at a known timestamp (10 minutes ago)
    # for an issue currently labeled factory:triaging. Budget for
    # factory:triaging is (900, 1800) -> 10 min is green (< 900s? no,
    # 600 < 900 so green).
    config.state_dir.mkdir(parents=True, exist_ok=True)
    with State(config.db_path) as s:
        ten_min_ago = (datetime.now(UTC) - timedelta(minutes=10)).isoformat()
        s.conn.execute(
            "INSERT INTO label_transitions "
            "(issue_number, op, label, role, run_id, transitioned_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (42, "add", "factory:triaging", "triage", "RUN1", ten_min_ago),
        )

    gh = _StubGhRunner((_mk_issue(42, "x", labels=("factory:triaging",)),))
    stages = collect_issue_stages(config, gh)
    assert len(stages) == 1
    stage = stages[0]
    assert stage.current_label_age_seconds is not None
    # ~600s (10 min), give it a generous 60s window.
    assert 550 <= stage.current_label_age_seconds <= 700
    # 600s is below the 900s yellow threshold.
    assert stage.current_label_status == "green"


def test_age_returns_none_when_table_missing(tmp_path: Path) -> None:
    """If the label_transitions table is missing (substrate state.db
    from before the feature shipped), age + status MUST degrade to
    None / 'none' rather than crashing the page.
    """
    config = _config(tmp_path)
    config.state_dir.mkdir(parents=True, exist_ok=True)
    with State(config.db_path) as s:
        s.conn.execute("DROP TABLE IF EXISTS label_transitions")

    gh = _StubGhRunner((_mk_issue(1, "x", labels=("factory:triaging",)),))
    stages = collect_issue_stages(config, gh)
    assert len(stages) == 1
    stage = stages[0]
    assert stage.current_label_age_seconds is None
    assert stage.current_label_status == "none"


def test_age_returns_none_when_no_row_for_current_label(tmp_path: Path) -> None:
    """No transition row matches the issue's current label -> None/'none'.

    Defensive: a backfill that missed an issue, or a label set
    out-of-band by an operator without a corresponding factory op,
    should not crash the page.
    """
    config = _config(tmp_path)
    config.state_dir.mkdir(parents=True, exist_ok=True)
    State(config.db_path).close()  # create the table, but write nothing.

    gh = _StubGhRunner((_mk_issue(7, "x", labels=("factory:triaging",)),))
    stages = collect_issue_stages(config, gh)
    assert stages[0].current_label_age_seconds is None
    assert stages[0].current_label_status == "none"


# ---------------------------------------------------------------------------
# collect_recent_completions (#127 — Flow "Recently completed")
# ---------------------------------------------------------------------------


def test_recent_completions_empty_when_no_closed_issues(tmp_path: Path) -> None:
    """Empty closed-issues list -> empty result."""
    config = _config(tmp_path)
    gh = _StubGhRunner(issues=(), closed=())
    assert collect_recent_completions(config, gh) == ()


def test_recent_completions_filters_to_factory_touched(tmp_path: Path) -> None:
    """Issues without ANY factory:* label are filtered out.

    Operator-closed-by-hand issues never touched the factory loop and
    don't belong on the factory's activity timeline.
    """
    config = _config(tmp_path)
    gh = _StubGhRunner(
        issues=(),
        closed=(
            _mk_closed(
                100,
                "factory-rejected",
                labels=("factory:rejected",),
                closed_at="2026-05-29T20:00:00Z",
            ),
            _mk_closed(
                101,
                "operator-closed-by-hand",
                labels=("wontfix",),
                closed_at="2026-05-29T19:50:00Z",
            ),
            _mk_closed(
                102,
                "factory-approved",
                labels=("factory:approved", "enhancement"),
                closed_at="2026-05-29T19:40:00Z",
            ),
        ),
    )
    out = collect_recent_completions(config, gh)
    assert [c.issue_number for c in out] == [100, 102]
    assert out[0].final_factory_label == "factory:rejected"
    assert out[0].final_factory_group == LabelGroup.TERMINAL_REJECTED
    assert out[1].final_factory_label == "factory:approved"
    assert out[1].final_factory_group == LabelGroup.TERMINAL_OK


def test_recent_completions_sorts_by_closed_at_desc(tmp_path: Path) -> None:
    """Result is sorted closed_at desc regardless of gh's input order."""
    config = _config(tmp_path)
    gh = _StubGhRunner(
        issues=(),
        closed=(
            _mk_closed(1, "oldest", labels=("factory:rejected",), closed_at="2026-05-29T10:00:00Z"),
            _mk_closed(2, "newest", labels=("factory:rejected",), closed_at="2026-05-29T20:00:00Z"),
            _mk_closed(3, "middle", labels=("factory:rejected",), closed_at="2026-05-29T15:00:00Z"),
        ),
    )
    out = collect_recent_completions(config, gh)
    assert [c.issue_number for c in out] == [2, 3, 1]


def test_recent_completions_caps_at_limit(tmp_path: Path) -> None:
    """``limit`` argument caps the result count."""
    config = _config(tmp_path)
    closed = tuple(
        _mk_closed(
            n,
            f"issue-{n}",
            labels=("factory:rejected",),
            closed_at=f"2026-05-29T{n:02d}:00:00Z",
        )
        for n in range(1, 6)  # 5 issues
    )
    gh = _StubGhRunner(issues=(), closed=closed)
    out = collect_recent_completions(config, gh, limit=3)
    assert len(out) == 3
    # Sorted desc, so highest hours win.
    assert [c.issue_number for c in out] == [5, 4, 3]


def test_recent_completions_joins_last_tick_role_and_iteration_id(tmp_path: Path) -> None:
    """When ticks.jsonl has a matching row, last_factory_role + last_iteration_id surface."""
    config = _config(tmp_path)
    config.telemetry_dir.mkdir(parents=True, exist_ok=True)
    rows = [
        {
            "ts": "2026-05-29T19:00:00+00:00",
            "action": "triage",
            "decision": "REJECT",
            "issue_number": 55,
            "iteration_id": 4,
        },
    ]
    config.ticks_path.write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n",
        encoding="utf-8",
    )
    gh = _StubGhRunner(
        issues=(),
        closed=(
            _mk_closed(
                55,
                "[soak-v1] CLI --version",
                labels=("factory:rejected",),
                closed_at="2026-05-29T19:05:00Z",
            ),
        ),
    )
    [completion] = collect_recent_completions(config, gh)
    assert completion.last_factory_role == "triage"
    assert completion.last_iteration_id == 4


def test_recent_completions_skips_noop_action_for_last_role(tmp_path: Path) -> None:
    """A ``noop`` tick row counts as no role action.

    The most-recent tick for issue 55 IS a noop (the orchestrator's
    tick fired but didn't pick this issue up); the LAST MEANINGFUL
    action is what the UI shows. ``_read_last_ticks`` keeps the LAST
    row per issue regardless, but the service layer filters noop.
    """
    config = _config(tmp_path)
    config.telemetry_dir.mkdir(parents=True, exist_ok=True)
    rows = [
        {
            "ts": "2026-05-29T19:00:00+00:00",
            "action": "noop",
            "decision": "no-eligible-issues",
            "issue_number": 55,
        },
    ]
    config.ticks_path.write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n",
        encoding="utf-8",
    )
    gh = _StubGhRunner(
        issues=(),
        closed=(_mk_closed(55, "x", labels=("factory:rejected",)),),
    )
    [completion] = collect_recent_completions(config, gh)
    assert completion.last_factory_role is None


def test_recent_completions_handles_pre_phase_a_tick_rows(tmp_path: Path) -> None:
    """Tick rows from before Phase A's iteration_id field landed -> last_iteration_id is None."""
    config = _config(tmp_path)
    config.telemetry_dir.mkdir(parents=True, exist_ok=True)
    rows = [
        {
            "ts": "2026-05-13T10:00:00+00:00",
            "action": "validator",
            "decision": "PASS",
            "issue_number": 12,
            # no iteration_id field
        },
    ]
    config.ticks_path.write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n",
        encoding="utf-8",
    )
    gh = _StubGhRunner(
        issues=(),
        closed=(_mk_closed(12, "x", labels=("factory:approved",)),),
    )
    [completion] = collect_recent_completions(config, gh)
    assert completion.last_factory_role == "validator"
    assert completion.last_iteration_id is None


def test_recent_completions_handles_missing_ticks_file(tmp_path: Path) -> None:
    """No ticks.jsonl -> last_factory_role + last_iteration_id are both None."""
    config = _config(tmp_path)  # ticks_path doesn't exist
    gh = _StubGhRunner(
        issues=(),
        closed=(_mk_closed(1, "x", labels=("factory:rejected",)),),
    )
    [completion] = collect_recent_completions(config, gh)
    assert completion.last_factory_role is None
    assert completion.last_iteration_id is None


# ---------------------------------------------------------------------------
# collect_recent_completions — merged-success reconciliation (done-pile gap fix)
# ---------------------------------------------------------------------------


def test_recent_completions_merged_bare_issue_surfaces_as_merged(tmp_path: Path) -> None:
    """A merged issue closes with NO factory:* label (the lifecycle label
    lived on the now-merged PR). It must STILL appear, reconciled via the
    linked merged PR to a synthetic "merged" outcome — the headline done-
    pile gap: without this, every successful merge is invisible (not in the
    open list, previously skipped here).
    """
    config = _config(tmp_path)
    gh = _StubGhRunner(
        issues=(),
        closed=(_mk_closed(70, "shipped feature", labels=(), closed_at="2026-05-29T20:00:00Z"),),
        merged_prs=(123,),
        pr_number_by_issue={70: 123},
    )
    [completion] = collect_recent_completions(config, gh)
    assert completion.issue_number == 70
    assert completion.final_factory_label == "merged"
    assert completion.final_factory_group == LabelGroup.TERMINAL_OK
    assert gh.pr_number_fetches == [70]  # bare issue WAS resolved via its linked PR


def test_recent_completions_bare_issue_unmerged_pr_surfaces_as_closed(tmp_path: Path) -> None:
    """A bare closed issue whose linked PR did NOT merge still shows (the
    factory worked it but it didn't ship) -> "closed" / IN_FLIGHT, so
    nothing factory-touched is invisible.
    """
    config = _config(tmp_path)
    gh = _StubGhRunner(
        issues=(),
        closed=(_mk_closed(71, "abandoned", labels=(), closed_at="2026-05-29T20:00:00Z"),),
        merged_prs=(),  # linked PR 124 exists but did not merge
        pr_number_by_issue={71: 124},
    )
    [completion] = collect_recent_completions(config, gh)
    assert completion.final_factory_label == "closed"
    assert completion.final_factory_group == LabelGroup.IN_FLIGHT


def test_recent_completions_bare_issue_no_linked_pr_is_dropped(tmp_path: Path) -> None:
    """A bare closed issue with no factory label AND no linked PR never
    touched the factory loop -> dropped (keeps the done-pile cap honest).
    """
    config = _config(tmp_path)
    gh = _StubGhRunner(
        issues=(),
        closed=(
            _mk_closed(72, "hand-closed", labels=("wontfix",), closed_at="2026-05-29T20:00:00Z"),
        ),
        merged_prs=(),
        pr_number_by_issue={},  # no linked PR
    )
    assert collect_recent_completions(config, gh) == ()


def test_recent_completions_labeled_issue_keeps_label_over_pr(tmp_path: Path) -> None:
    """A factory-labeled closed issue uses its label even if it also has a
    merged PR — the label branch wins; the linked-PR lookup is not consulted.
    """
    config = _config(tmp_path)
    gh = _StubGhRunner(
        issues=(),
        closed=(_mk_closed(73, "rejected with pr", labels=("factory:rejected",)),),
        merged_prs=(125,),
        pr_number_by_issue={73: 125},
    )
    [completion] = collect_recent_completions(config, gh)
    assert completion.final_factory_label == "factory:rejected"
    assert completion.final_factory_group == LabelGroup.TERMINAL_REJECTED
    assert gh.pr_number_fetches == []  # labeled issue short-circuits; no linked-PR lookup


# ---------------------------------------------------------------------------
# F1 — _reconcile_effective_state (the review-span gap fix)
# ---------------------------------------------------------------------------


def test_reconcile_issue_only() -> None:
    """Issue label present, no PR label, no lock -> issue state wins, no conflict."""
    state, group, conflicted = _reconcile_effective_state(
        issue_label="factory:triaging", pr_label=None, lock_role=None
    )
    assert state == "triaging"
    assert group == LabelGroup.INTAKE
    assert conflicted is False


def test_reconcile_pr_only_is_the_gap_fix() -> None:
    """THE GAP: issue unlabeled, PR labeled needs-review -> effective needs-review.

    This is the review-span case the whole step exists to fix: the
    factory stamps factory:needs-review on the PR and strips
    factory:in-progress off the issue, so the issue carries no factory:*
    label. The old issue-labels-only lookup mis-classified this as
    UNLABELED; reconciliation recovers needs-review / IN_FLIGHT.
    """
    state, group, conflicted = _reconcile_effective_state(
        issue_label=None, pr_label="factory:needs-review", lock_role=None
    )
    assert state == "needs-review"
    assert group == LabelGroup.IN_FLIGHT
    assert conflicted is False


def test_reconcile_both_present_most_advanced_wins() -> None:
    """Both labels present, non-conflicting advancement -> the more advanced wins.

    issue=in-progress (rank 2) + PR=needs-review (rank 3) -> needs-review.
    This is the NORMAL coder handoff: the coder opens the PR and stamps
    the review-span state on it, then strips factory:in-progress off the
    issue only afterward, so the two briefly coexist. conflicted is
    False because issue=in-progress + PR=<review-span> is the single
    legitimate both-present combo, NOT a genuine inconsistency. Placement
    still uses the most-advanced state.
    """
    state, group, conflicted = _reconcile_effective_state(
        issue_label="factory:in-progress", pr_label="factory:needs-review", lock_role=None
    )
    assert state == "needs-review"
    assert group == LabelGroup.IN_FLIGHT
    assert conflicted is False


def test_reconcile_genuine_conflict_non_in_progress_issue() -> None:
    """A non-in-progress issue label disagreeing with a PR label IS a conflict.

    issue=accepted (rank 1) + PR=needs-review (rank 3) -> needs-review,
    conflicted=True. Unlike the in-progress handoff, an issue still
    carrying factory:accepted while a PR is already in review is a
    genuine inconsistency (accepted should have advanced to in-progress
    before any PR opened) and is worth the ⚠ marker. Most-advanced still
    wins for placement.
    """
    state, group, conflicted = _reconcile_effective_state(
        issue_label="factory:accepted", pr_label="factory:needs-review", lock_role=None
    )
    assert state == "needs-review"
    assert group == LabelGroup.IN_FLIGHT
    assert conflicted is True


def test_reconcile_conflict_marks_conflicted() -> None:
    """Genuine non-escalation disagreement -> most-advanced wins + conflicted=True.

    issue=needs-review (rank 3) + PR=approved (rank 5) -> approved,
    conflicted. The disagreement is surfaced, not silently resolved
    beyond picking the most-advanced for node placement.
    """
    state, group, conflicted = _reconcile_effective_state(
        issue_label="factory:needs-review", pr_label="factory:approved", lock_role=None
    )
    assert state == "approved"
    assert group == LabelGroup.TERMINAL_OK
    assert conflicted is True


def test_reconcile_needs_fix_outranks_needs_review() -> None:
    """Advancement-rank lock: needs-fix (rank 4) wins over needs-review (rank 3).

    Locks the _ADVANCEMENT_RANK ordering the docstring justifies
    (needs-fix > needs-review because the PR has been validated once). A
    future reorder of the rank table would otherwise stay green silently.
    Neither label is in-progress, so the genuine-conflict path applies.
    """
    state, group, conflicted = _reconcile_effective_state(
        issue_label="factory:needs-review", pr_label="factory:needs-fix", lock_role=None
    )
    assert state == "needs-fix"
    assert group == LabelGroup.NEEDS_RETRY
    assert conflicted is True


def test_reconcile_rejected_outranks_approved() -> None:
    """Advancement-rank lock: rejected (rank 6) wins over approved (rank 5).

    The other end of the rank table. Pins rejected as the highest rank
    so a reorder can't silently make approved win this pairing.
    """
    state, group, conflicted = _reconcile_effective_state(
        issue_label="factory:approved", pr_label="factory:rejected", lock_role=None
    )
    assert state == "rejected"
    assert group == LabelGroup.TERMINAL_REJECTED
    assert conflicted is True


def test_reconcile_escalation_override_beats_advancement() -> None:
    """needs-human on the PR overrides a more-mundane issue label, NOT a conflict.

    PR=needs-human beats issue=needs-review. Escalation is a defined
    precedence (mirrors the picker's escalation filter), so conflicted
    is False even though the labels differ.
    """
    state, group, conflicted = _reconcile_effective_state(
        issue_label="factory:needs-review", pr_label="factory:needs-human", lock_role=None
    )
    assert state == "needs-human"
    assert group == LabelGroup.ESCALATION
    assert conflicted is False


def test_reconcile_paused_override() -> None:
    """paused on the issue overrides everything, no conflict."""
    state, group, conflicted = _reconcile_effective_state(
        issue_label="factory:paused", pr_label="factory:approved", lock_role=None
    )
    assert state == "paused"
    assert group == LabelGroup.ESCALATION
    assert conflicted is False


def test_reconcile_needs_human_beats_paused() -> None:
    """When both escalation states are present, needs-human wins over paused."""
    state, group, _ = _reconcile_effective_state(
        issue_label="factory:paused", pr_label="factory:needs-human", lock_role=None
    )
    assert state == "needs-human"
    assert group == LabelGroup.ESCALATION


def test_reconcile_lock_fallback_when_no_labels() -> None:
    """Neither label present but an active coder lock -> in-progress.

    Covers the transient label-gap where a role is actively running but
    labels are mid-transition (e.g. label-remove succeeded, label-add
    pending).
    """
    state, group, conflicted = _reconcile_effective_state(
        issue_label=None, pr_label=None, lock_role="coder"
    )
    assert state == "in-progress"
    assert group == LabelGroup.IN_FLIGHT
    assert conflicted is False


def test_reconcile_lock_fallback_validator_and_triage() -> None:
    """validator lock -> needs-review; triage lock -> triaging."""
    v_state, v_group, _ = _reconcile_effective_state(None, None, "validator")
    assert v_state == "needs-review"
    assert v_group == LabelGroup.IN_FLIGHT

    t_state, t_group, _ = _reconcile_effective_state(None, None, "triage")
    assert t_state == "triaging"
    assert t_group == LabelGroup.INTAKE


def test_reconcile_label_present_beats_lock() -> None:
    """A present label takes precedence over the lock fallback.

    issue=needs-review + a coder lock -> needs-review (label wins; the
    lock fallback only fires when NO label is present).
    """
    state, group, _ = _reconcile_effective_state(
        issue_label="factory:needs-review", pr_label=None, lock_role="coder"
    )
    assert state == "needs-review"
    assert group == LabelGroup.IN_FLIGHT


def test_reconcile_unknown_when_nothing_present() -> None:
    """No label anywhere + no lock -> unknown / UNLABELED, no conflict."""
    state, group, conflicted = _reconcile_effective_state(
        issue_label=None, pr_label=None, lock_role=None
    )
    assert state == "unknown"
    assert group == LabelGroup.UNLABELED
    assert conflicted is False


def test_reconcile_refining_resolves_to_intake_not_unknown() -> None:
    """A refining-labeled issue (Phase RG intake stage) resolves to its intake
    group, NOT the 'unknown'/UNLABELED sentinel.

    Regression guard for the missing ``_ADVANCEMENT_RANK`` entry: before the
    fix, ``refining`` fell through the rank loop and mis-rendered as UNLABELED.
    """
    state, group, conflicted = _reconcile_effective_state(
        issue_label="factory:refining", pr_label=None, lock_role=None
    )
    assert state == "refining"
    assert group == LabelGroup.INTAKE
    assert conflicted is False


def test_advancement_rank_covers_all_non_escalation_labels() -> None:
    """Parity guard: EVERY non-escalation ``factory:*`` label in
    ``labels.ALL_LABELS`` has an ``_ADVANCEMENT_RANK`` entry.

    A future added lifecycle label without a rank entry would silently resolve
    to the 'unknown'/UNLABELED sentinel on the Flow page (exactly the
    ``refining`` bug). The escalation labels (needs-human, paused) are handled
    BEFORE the rank loop in ``_reconcile_effective_state``, so they are excluded
    here -- matching how the code treats them.
    """
    for label in ALL_LABELS:
        bare = label.removeprefix("factory:")
        if bare in _ESCALATION_STATES:
            continue
        assert bare in _ADVANCEMENT_RANK, (
            f"{label!r} has no _ADVANCEMENT_RANK entry -- it would mis-render as "
            f"the UNLABELED sentinel on the Flow page"
        )


# ---------------------------------------------------------------------------
# F1 — collect_issue_stages reconciliation integration
# ---------------------------------------------------------------------------


def test_collect_gap_regression_pr_label_recovers_needs_review(tmp_path: Path) -> None:
    """THE GAP REGRESSION (end-to-end): open issue with NO factory:* label
    whose linked PR is labeled factory:needs-review resolves to
    effective_state == 'needs-review' / IN_FLIGHT, NOT unknown/UNLABELED.

    The issue-level group/stage_label stay UNLABELED/None (the detail
    view still uses them), but the reconciled effective_* fields — which
    the list view's Stage/Group columns route through — recover the true
    review-span state.
    """
    config = _config(tmp_path)
    gh = _StubGhRunner(
        (_mk_issue(23, "in PR review", labels=()),),
        pr_labels_by_issue={23: ("factory:needs-review",)},
    )
    [stage] = collect_issue_stages(config, gh)

    # Issue-level fields unchanged (UNLABELED gap).
    assert stage.stage_label is None
    assert stage.group == LabelGroup.UNLABELED
    # Reconciled effective fields recover the review-span state.
    assert stage.effective_state == "needs-review"
    assert stage.effective_group == LabelGroup.IN_FLIGHT
    assert stage.conflicted is False
    # The bounded-fetch policy DID fetch this unlabeled issue's PR labels.
    assert gh.pr_label_fetches == [23]


def test_collect_bounded_fetch_skips_triaging_issue(tmp_path: Path) -> None:
    """A triaging issue does NOT trigger a PR-label fetch (no PR yet).

    The bounded-fetch policy limits gh fanout on the autorefresh: only
    UNLABELED issues + states that coexist with a PR get a PR fetch.
    triaging is INTAKE-only, so effective_state == the issue state and
    no PR call is made.
    """
    config = _config(tmp_path)
    gh = _StubGhRunner((_mk_issue(1, "fresh", labels=("factory:triaging",)),))
    [stage] = collect_issue_stages(config, gh)

    assert stage.effective_state == "triaging"
    assert stage.effective_group == LabelGroup.INTAKE
    # No PR fetch for a triaging issue.
    assert gh.pr_label_fetches == []


def test_collect_bounded_fetch_skips_rejected_issue(tmp_path: Path) -> None:
    """A rejected issue is terminal -> issue label authoritative, no PR fetch."""
    config = _config(tmp_path)
    gh = _StubGhRunner((_mk_issue(9, "no", labels=("factory:rejected",)),))
    [stage] = collect_issue_stages(config, gh)

    assert stage.effective_state == "rejected"
    assert stage.effective_group == LabelGroup.TERMINAL_REJECTED
    assert gh.pr_label_fetches == []


def test_collect_bounded_fetch_skips_accepted_issue(tmp_path: Path) -> None:
    """An accepted issue has no PR yet -> issue label authoritative, no PR fetch.

    accepted is INTAKE-only (not in _PR_COEXISTING_STATES), so the
    bounded-fetch policy must skip the gh PR-label call -- the
    accepted skip-branch the other bounded-fetch tests don't cover.
    """
    config = _config(tmp_path)
    gh = _StubGhRunner((_mk_issue(7, "accepted", labels=("factory:accepted",)),))
    [stage] = collect_issue_stages(config, gh)

    assert stage.effective_state == "accepted"
    assert stage.effective_group == LabelGroup.INTAKE
    assert gh.pr_label_fetches == []


def test_collect_bounded_fetch_runs_for_needs_review_issue(tmp_path: Path) -> None:
    """A needs-review issue COEXISTS with a PR -> PR labels fetched.

    Here the PR has advanced to approved while the issue still reads
    needs-review (a realistic stale-issue-label case): most-advanced
    wins -> approved, conflicted=True.
    """
    config = _config(tmp_path)
    gh = _StubGhRunner(
        (_mk_issue(30, "review", labels=("factory:needs-review",)),),
        pr_labels_by_issue={30: ("factory:approved",)},
    )
    [stage] = collect_issue_stages(config, gh)

    assert gh.pr_label_fetches == [30]
    assert stage.effective_state == "approved"
    assert stage.effective_group == LabelGroup.TERMINAL_OK
    assert stage.conflicted is True


def test_collect_unknown_when_no_issue_or_pr_label(tmp_path: Path) -> None:
    """Unlabeled issue, no linked PR label, no lock -> effective unknown/UNLABELED."""
    config = _config(tmp_path)
    gh = _StubGhRunner((_mk_issue(50, "orphan", labels=()),))
    [stage] = collect_issue_stages(config, gh)

    assert stage.effective_state == "unknown"
    assert stage.effective_group == LabelGroup.UNLABELED
    assert stage.conflicted is False
    # Unlabeled issues are fetched (the primary gap case).
    assert gh.pr_label_fetches == [50]


def test_collect_lock_fallback_when_labels_mid_transition(tmp_path: Path) -> None:
    """Unlabeled issue + active coder lock, no PR label -> effective in-progress.

    Mirrors the transient label-gap: the coder lock is held but the
    issue is momentarily bare and no PR label exists yet.
    """
    config = _config(tmp_path)
    config.state_dir.mkdir(parents=True, exist_ok=True)
    with State(config.db_path) as state:
        state.acquire_target_lock(issue_number=77, role="coder", run_id="r9", timeout_s=600)

    gh = _StubGhRunner((_mk_issue(77, "mid-transition", labels=()),))
    [stage] = collect_issue_stages(config, gh)

    assert stage.active_role == "coder"
    assert stage.effective_state == "in-progress"
    assert stage.effective_group == LabelGroup.IN_FLIGHT


def test_collect_pr_fetch_failure_degrades_to_unknown(tmp_path: Path) -> None:
    """A gh failure on the PR-label fetch (-> empty tuple) must NOT raise.

    The default _StubGhRunner returns () for any issue with no canned PR
    labels — exactly what a real gh failure yields. The unlabeled issue
    then reconciles to unknown rather than crashing the page.
    """
    config = _config(tmp_path)
    gh = _StubGhRunner((_mk_issue(60, "pr fetch fails", labels=()),))
    # Sanity: no canned labels -> get_pr_labels_for_issue returns ().
    stages = collect_issue_stages(config, gh)
    assert len(stages) == 1
    assert stages[0].effective_state == "unknown"


def test_all_ui_dataclasses_are_frozen() -> None:
    """Single consolidated tripwire for `@dataclass(frozen=True)` across all UI dataclasses.

    iter-1 had a separate frozen-check test in 4 modules (test_flow_state,
    test_transcript_tail, test_retro_inventory, test_templates). Frozen
    is a static annotation, not behavior -- one tripwire is enough. We
    consolidate here by reading `__dataclass_params__.frozen` directly
    (no need to construct instances) so a future regression that drops
    `frozen=True` fails this single assertion.
    """
    from void_furnace_ui.services._gh import GhClosedIssue as GCI
    from void_furnace_ui.services._gh import GhIssue, GhPR
    from void_furnace_ui.services.flow_state import IssueStage as IS
    from void_furnace_ui.services.flow_state import RecentCompletion as RC
    from void_furnace_ui.services.red_flags import RedFlags
    from void_furnace_ui.services.retro_inventory import MergedPR, Retro, RipePR
    from void_furnace_ui.services.transcript_tail import TranscriptTail

    ui_dataclasses = [
        IS,
        TranscriptTail,
        Retro,
        MergedPR,
        RipePR,
        RedFlags,
        GhIssue,
        GhPR,
        GCI,
        RC,
    ]
    for dc_cls in ui_dataclasses:
        params = getattr(dc_cls, "__dataclass_params__", None)
        assert params is not None, f"{dc_cls.__name__} is not a dataclass"
        assert params.frozen is True, f"{dc_cls.__name__} must be frozen=True"


# ---------------------------------------------------------------------------
# J6 — _read_triage_verdicts + collect_issue_stages triage_verdict wiring
# ---------------------------------------------------------------------------


def test_read_triage_verdicts_returns_latest_per_issue(tmp_path: Path) -> None:
    """Two verdicts at different heads for one issue -> the NEWEST is returned.

    The detail view shows the latest verdict across all heads, so
    _read_triage_verdicts keeps only the most-recently-recorded row per
    issue_number (ORDER BY recorded_at DESC, id DESC -> first row wins).
    """
    config = _config(tmp_path)
    config.state_dir.mkdir(parents=True, exist_ok=True)
    with State(config.db_path) as state:
        # Older head: mis_scope. Newer head (a later id): false_reject.
        state.record_triage_verdict(
            issue_number=42,
            head_sha="oldhead",
            bucket="mis_scope",
            confidence=0.6,
            reasoning="task spec was ambiguous",
            proposed_action="rescope-comment",
        )
        state.record_triage_verdict(
            issue_number=42,
            head_sha="newhead",
            bucket="false_reject",
            confidence=0.92,
            reasoning="validator demanded a cross-seed artifact",
            proposed_action="backlog-finding",
        )
        # A second issue, single verdict, to confirm per-issue keying.
        state.record_triage_verdict(
            issue_number=43,
            head_sha="h43",
            bucket="genuine",
            confidence=0.8,
            reasoning="real design ambiguity for a human",
            proposed_action="leave",
        )

    out = _read_triage_verdicts(config.db_path)

    assert set(out) == {42, 43}
    # Newest (id DESC) verdict for issue 42 wins.
    assert out[42]["bucket"] == "false_reject"
    assert out[42]["confidence"] == 0.92
    assert out[42]["reasoning"] == "validator demanded a cross-seed artifact"
    assert out[42]["head_sha"] == "newhead"
    assert out[42]["recorded_at"]  # non-empty timestamp string
    assert out[43]["bucket"] == "genuine"


def test_read_triage_verdicts_missing_table_returns_empty(tmp_path: Path) -> None:
    """A pre-Phase-J state.db (no triage_verdicts table) -> {} (no crash)."""
    config = _config(tmp_path)
    config.state_dir.mkdir(parents=True, exist_ok=True)
    with State(config.db_path) as s:
        s.conn.execute("DROP TABLE IF EXISTS triage_verdicts")

    assert _read_triage_verdicts(config.db_path) == {}


def test_read_triage_verdicts_missing_file_returns_empty(tmp_path: Path) -> None:
    """No state.db file at all -> {} (read-only open returns None)."""
    config = _config(tmp_path)
    assert _read_triage_verdicts(config.db_path) == {}


def test_collect_issue_stages_populates_triage_verdict(tmp_path: Path) -> None:
    """A needs-human issue with a stored verdict surfaces it on IssueStage.

    End-to-end through collect_issue_stages: the latest verdict row lands
    in stage.triage_verdict; an issue with no verdict gets None.
    """
    config = _config(tmp_path)
    config.state_dir.mkdir(parents=True, exist_ok=True)
    with State(config.db_path) as state:
        state.record_triage_verdict(
            issue_number=100,
            head_sha="abc",
            bucket="false_reject",
            confidence=0.9,
            reasoning="validator demanded a cross-seed artifact",
            proposed_action="backlog-finding",
        )

    gh = _StubGhRunner(
        (
            _mk_issue(100, "stuck escalation", labels=("factory:needs-human",)),
            _mk_issue(101, "fresh, unswept", labels=("factory:needs-human",)),
        )
    )
    stages = {s.issue_number: s for s in collect_issue_stages(config, gh)}

    assert stages[100].triage_verdict is not None
    assert stages[100].triage_verdict["bucket"] == "false_reject"
    assert stages[100].triage_verdict["confidence"] == 0.9
    assert stages[100].triage_verdict["reasoning"] == "validator demanded a cross-seed artifact"
    # An escalation with no recorded verdict gets None (renders nothing).
    assert stages[101].triage_verdict is None


# ---------------------------------------------------------------------------
# Phase RG Step 5 — _read_readiness_verdicts / _read_readiness_enrichments +
# collect_issue_stages readiness wiring (mirrors the J6 triage-verdict block).
# ---------------------------------------------------------------------------


def test_read_readiness_verdicts_returns_latest_per_issue(tmp_path: Path) -> None:
    """Two verdicts at different spec-hashes for one issue -> NEWEST returned.

    The detail view shows the latest verdict across all spec-hashes, so
    _read_readiness_verdicts keeps only the most-recently-recorded row per
    issue_number (ORDER BY recorded_at DESC, id DESC -> first row wins).
    """
    config = _config(tmp_path)
    config.state_dir.mkdir(parents=True, exist_ok=True)
    with State(config.db_path) as state:
        # Older spec-hash, then a newer one (a later id) for the same issue.
        state.record_readiness_verdict(
            issue_number=42,
            spec_hash="hash-old",
            bucket="TRACTABLE",
            confidence=0.55,
            reasoning="spec was thin but buildable",
        )
        state.record_readiness_verdict(
            issue_number=42,
            spec_hash="hash-new",
            bucket="TRACTABLE",
            confidence=0.88,
            reasoning="re-edited spec is now well-specified",
        )
        # A second issue, single verdict, to confirm per-issue keying.
        state.record_readiness_verdict(
            issue_number=43,
            spec_hash="h43",
            bucket="TRACTABLE",
            confidence=0.7,
            reasoning="clear acceptance criteria",
        )

    out = _read_readiness_verdicts(config.db_path)

    assert set(out) == {42, 43}
    # Newest (id DESC) verdict for issue 42 wins.
    assert out[42]["bucket"] == "TRACTABLE"
    assert out[42]["confidence"] == 0.88
    assert out[42]["reasoning"] == "re-edited spec is now well-specified"
    assert out[42]["spec_hash"] == "hash-new"
    assert out[42]["recorded_at"]  # non-empty timestamp string
    assert out[43]["confidence"] == 0.7


def test_read_readiness_verdicts_missing_table_returns_empty(tmp_path: Path) -> None:
    """A pre-Phase-RG state.db (no readiness_verdicts table) -> {} (no crash)."""
    config = _config(tmp_path)
    config.state_dir.mkdir(parents=True, exist_ok=True)
    with State(config.db_path) as s:
        s.conn.execute("DROP TABLE IF EXISTS readiness_verdicts")

    assert _read_readiness_verdicts(config.db_path) == {}


def test_read_readiness_verdicts_missing_file_returns_empty(tmp_path: Path) -> None:
    """No state.db file at all -> {} (read-only open returns None)."""
    config = _config(tmp_path)
    assert _read_readiness_verdicts(config.db_path) == {}


def test_read_readiness_enrichments_returns_latest_per_issue(tmp_path: Path) -> None:
    """The enrichment-marker reader keeps the newest row per issue.

    Two enrichment markers for one issue (across a DB reset the schema allows
    multiple) -> the most-recently-recorded row wins; a second issue confirms
    per-issue keying.
    """
    config = _config(tmp_path)
    config.state_dir.mkdir(parents=True, exist_ok=True)
    with State(config.db_path) as state:
        state.record_readiness_enrichment(
            issue_number=50,
            spec_hash="pre-enrich-old",
            enrichment="Annotate everything (strict mypy).",
        )
        state.record_readiness_enrichment(
            issue_number=50,
            spec_hash="pre-enrich-new",
            enrichment="Add explicit return-type annotations.",
        )
        state.record_readiness_enrichment(
            issue_number=51,
            spec_hash="h51",
            enrichment="Give main() a -> None annotation.",
        )

    out = _read_readiness_enrichments(config.db_path)

    assert set(out) == {50, 51}
    # Newest (id DESC) marker for issue 50 wins.
    assert out[50]["spec_hash"] == "pre-enrich-new"
    assert out[50]["enrichment"] == "Add explicit return-type annotations."
    assert out[50]["recorded_at"]  # non-empty timestamp string
    assert out[51]["enrichment"] == "Give main() a -> None annotation."


def test_read_readiness_enrichments_missing_table_returns_empty(tmp_path: Path) -> None:
    """A pre-Phase-RG state.db (no readiness_enrichments table) -> {} (no crash)."""
    config = _config(tmp_path)
    config.state_dir.mkdir(parents=True, exist_ok=True)
    with State(config.db_path) as s:
        s.conn.execute("DROP TABLE IF EXISTS readiness_enrichments")

    assert _read_readiness_enrichments(config.db_path) == {}


def test_read_readiness_enrichments_missing_file_returns_empty(tmp_path: Path) -> None:
    """No state.db file at all -> {} (read-only open returns None)."""
    config = _config(tmp_path)
    assert _read_readiness_enrichments(config.db_path) == {}


def test_collect_issue_stages_populates_readiness_verdict(tmp_path: Path) -> None:
    """An accepted issue with a stored readiness verdict + enrichment surfaces both.

    End-to-end through collect_issue_stages: the latest verdict row lands in
    stage.readiness_verdict, the enrichment marker in stage.readiness_enrichment;
    an accepted issue with neither gets None for both.
    """
    config = _config(tmp_path)
    config.state_dir.mkdir(parents=True, exist_ok=True)
    with State(config.db_path) as state:
        state.record_readiness_verdict(
            issue_number=100,
            spec_hash="abc",
            bucket="TRACTABLE",
            confidence=0.9,
            reasoning="well-scoped seed with explicit criteria",
        )
        state.record_readiness_enrichment(
            issue_number=100,
            spec_hash="abc",
            enrichment="Annotate everything (strict mypy).",
        )

    gh = _StubGhRunner(
        (
            _mk_issue(100, "accepted, judged", labels=("factory:accepted",)),
            _mk_issue(101, "accepted, unjudged", labels=("factory:accepted",)),
        )
    )
    stages = {s.issue_number: s for s in collect_issue_stages(config, gh)}

    assert stages[100].readiness_verdict is not None
    assert stages[100].readiness_verdict["bucket"] == "TRACTABLE"
    assert stages[100].readiness_verdict["confidence"] == 0.9
    assert stages[100].readiness_verdict["reasoning"] == "well-scoped seed with explicit criteria"
    assert stages[100].readiness_enrichment is not None
    assert stages[100].readiness_enrichment["enrichment"] == "Annotate everything (strict mypy)."
    # An accepted issue with no recorded verdict/marker gets None (renders nothing).
    assert stages[101].readiness_verdict is None
    assert stages[101].readiness_enrichment is None
