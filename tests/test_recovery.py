"""Tests for void_furnace.recovery — one test per sweep case."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from void_furnace import recovery
from void_furnace import run_dir as run_dir_module
from void_furnace.state import State


class FakeGh:
    """Minimal in-memory `gh` stub for recovery tests."""

    def __init__(self) -> None:
        self.issues_by_label: dict[str, list[dict[str, Any]]] = {}
        self.prs_for_issue: dict[int, dict[str, Any] | None] = {}
        self.label_ops: list[tuple[str, str, int, str]] = []  # (op, repo, issue, label)
        self.issue_views: dict[int, dict[str, Any]] = {}
        self.prs_by_label: dict[str, list[dict[str, Any]]] = {}

    # API surface used by recovery.py.
    def list_issues_by_label(self, repo: str, label: str) -> list[dict[str, Any]]:
        return list(self.issues_by_label.get(label, []))

    def get_pr_for_issue(self, repo: str, issue_number: int) -> dict[str, Any] | None:
        return self.prs_for_issue.get(issue_number)

    def add_label(self, repo: str, issue_number: int, label: str) -> None:
        self.label_ops.append(("add", repo, issue_number, label))

    def remove_label(self, repo: str, issue_number: int, label: str) -> None:
        self.label_ops.append(("remove", repo, issue_number, label))

    def get_issue(self, repo: str, number: int) -> dict[str, Any]:
        return self.issue_views[number]

    def _gh_json(self, args: list[str]) -> Any:
        # Used by case 2 path. Detect "pr list ... --label X --json ...".
        if "pr" in args and "list" in args and "--label" in args:
            label = args[args.index("--label") + 1]
            return list(self.prs_by_label.get(label, []))
        return None


@pytest.fixture
def fake(tmp_path: Path) -> FakeGh:
    return FakeGh()


def test_case1_stranded_in_progress_flips_to_accepted(tmp_path: Path, fake: FakeGh) -> None:
    """Issue with `factory:in-progress` and no open PR -> accepted, runs/ cleaned.

    H1: meta.json is now written via the canonical RunDir API rather
    than a hand-rolled stub. This is the producer-consumer regression
    guard: if the RunDir writer drifts, the sweep's _load_meta path
    fails HERE before production.
    """
    fake.issues_by_label["factory:in-progress"] = [
        {"number": 42, "labels": [{"name": "factory:in-progress"}]}
    ]
    fake.prs_for_issue[42] = None  # No PR.
    runs_dir = tmp_path / "runs"
    # Seed a partial run dir using the real RunDir.init() path -- this
    # is the "stranded mid-run" state (started_at populated, ended_at
    # still None because finalize() never ran).
    run_dir_module.init(runs_dir, "01H_OLD", issue_number=42, role="coder")

    with State(tmp_path / "state.db") as s:
        recovery.sweep(s, fake, "factory/repo", "target/repo", runs_dir)

    ops = [(op, num, lbl) for op, _repo, num, lbl in fake.label_ops]
    assert ("remove", 42, "factory:in-progress") in ops
    assert ("add", 42, "factory:accepted") in ops
    assert not (runs_dir / "01H_OLD").exists(), "stale runs/<run_id>/ should be removed"


def test_case1_records_label_transitions(tmp_path: Path, fake: FakeGh) -> None:
    """Case-1 sweep's gh.add_label / gh.remove_label calls MUST each be
    paired with a state.record_label_transition row attributed to the
    "recovery" role.
    """
    fake.issues_by_label["factory:in-progress"] = [
        {"number": 42, "labels": [{"name": "factory:in-progress"}]}
    ]
    fake.prs_for_issue[42] = None
    runs_dir = tmp_path / "runs"
    run_dir_module.init(runs_dir, "01H_OLD", issue_number=42, role="coder")

    with State(tmp_path / "state.db") as s:
        recovery.sweep(s, fake, "factory/repo", "target/repo", runs_dir)
        rows = s.list_label_transitions(42)
    keys = {(r["op"], r["label"]) for r in rows}
    assert ("remove", "factory:in-progress") in keys
    assert ("add", "factory:accepted") in keys
    for r in rows:
        assert r["role"] == "recovery"
        # Recovery sweep has no per-issue run_id.
        assert r["run_id"] is None


def test_case3_records_transitions_for_escalation(tmp_path: Path, fake: FakeGh) -> None:
    """Case-3 (fix-budget exhaustion) -> add(NEEDS_HUMAN) + remove(IN_PROGRESS).
    Both ops must produce transition rows attributed to "recovery".
    """
    fake.issue_views[77] = {"number": 77, "labels": []}
    with State(tmp_path / "state.db") as s:
        s.increment_fix_attempts(77, last_pr_number=None)
        s.increment_fix_attempts(77, last_pr_number=12)
        recovery.sweep(s, fake, "factory/repo", "target/repo", tmp_path)
        rows = s.list_label_transitions(77)
    keys = {(r["op"], r["label"]) for r in rows}
    assert ("add", "factory:needs-human") in keys
    assert ("remove", "factory:in-progress") in keys


def test_case5_records_transitions(tmp_path: Path, fake: FakeGh) -> None:
    """MEDIUM-4 regression guard (iter-2 review).

    Case-5 (per-role DLQ for triage / validator) MUST pair each
    gh.add_label / gh.remove_label call with a
    state.record_label_transition row attributed to ``recovery``.
    Test exercises the production ``recovery.sweep()`` entry (not the
    private ``_case5_per_role_dlq`` helper) per the code-quality.md
    integration-through-production-caller rule.

    Asserts BOTH the add(NEEDS_HUMAN) and remove(IN_PROGRESS) ops
    surface as transition rows -- the remove was added when bug #51
    landed and previously had no recorded-transition coverage.
    """
    fake.issue_views[56] = {
        "number": 56,
        "labels": [{"name": "factory:in-progress"}],
    }
    with State(tmp_path / "state.db") as s:
        s.increment_role_attempts(56, "validator")
        s.increment_role_attempts(56, "validator")  # count = 2 -> cap
        recovery.sweep(s, fake, "factory/repo", "target/repo", tmp_path)
        rows = s.list_label_transitions(56)
    keys = {(r["op"], r["label"]) for r in rows}
    assert ("add", "factory:needs-human") in keys, (
        f"case-5 escalation must record the add(needs-human) transition; rows={rows}"
    )
    assert ("remove", "factory:in-progress") in keys, (
        f"case-5 escalation must record the remove(in-progress) transition "
        f"(added by bug #51 fix); rows={rows}"
    )
    for r in rows:
        assert r["role"] == "recovery", f"case-5 rows must be attributed to 'recovery'; got {r}"
        assert r["run_id"] is None, f"recovery sweep has no per-issue run_id; got {r}"


def test_case6_records_transitions(tmp_path: Path, fake: FakeGh) -> None:
    """MEDIUM-4 regression guard (iter-2 review).

    Case-6 (stale needs-fix > STALE_NEEDS_FIX_HOURS) MUST pair each
    gh.add_label / gh.remove_label call with a
    state.record_label_transition row attributed to ``recovery``.
    Test exercises the production ``recovery.sweep()`` entry (not the
    private ``_case6_stale_needs_fix`` helper).

    Asserts BOTH the add(NEEDS_HUMAN) and remove(NEEDS_FIX) ops
    surface as transition rows -- the remove was added when bug #51
    landed and previously had no recorded-transition coverage.
    """
    fake.issues_by_label["factory:needs-fix"] = [
        {"number": 81, "labels": [{"name": "factory:needs-fix"}]}
    ]
    fake.prs_for_issue[81] = None  # case-6 precondition: no open PR linked
    with State(tmp_path / "state.db") as s:
        old_ts = (datetime.now(UTC) - timedelta(hours=48)).isoformat()
        s.conn.execute(
            "INSERT INTO role_attempts (issue_number, role, count, last_attempt_at) "
            "VALUES (?, ?, ?, ?)",
            (81, "coder", 1, old_ts),
        )
        recovery.sweep(s, fake, "factory/repo", "target/repo", tmp_path)
        rows = s.list_label_transitions(81)
    keys = {(r["op"], r["label"]) for r in rows}
    assert ("add", "factory:needs-human") in keys, (
        f"case-6 escalation must record the add(needs-human) transition; rows={rows}"
    )
    assert ("remove", "factory:needs-fix") in keys, (
        f"case-6 escalation must record the remove(needs-fix) transition "
        f"(added by bug #51 fix); rows={rows}"
    )
    for r in rows:
        assert r["role"] == "recovery", f"case-6 rows must be attributed to 'recovery'; got {r}"
        assert r["run_id"] is None, f"recovery sweep has no per-issue run_id; got {r}"


def test_case1_finalized_run_is_not_swept(tmp_path: Path, fake: FakeGh) -> None:
    """Case-1 sweep MUST NOT remove a run dir that was properly finalized
    (ended_at is non-None). This is the boundary that distinguishes
    crashed-mid-run from completed-cleanly."""
    fake.issues_by_label["factory:in-progress"] = [
        {"number": 42, "labels": [{"name": "factory:in-progress"}]}
    ]
    fake.prs_for_issue[42] = None
    runs_dir = tmp_path / "runs"
    handle = run_dir_module.init(runs_dir, "01H_OK", issue_number=42, role="coder")
    handle.finalize(exit_code=0, killed=False, duration_s=1.0)

    with State(tmp_path / "state.db") as s:
        recovery.sweep(s, fake, "factory/repo", "target/repo", runs_dir)

    # Run dir preserved (finalize set ended_at) -- only label flipped.
    assert (runs_dir / "01H_OK").exists()


def test_case2_unverdicted_pr_no_op(tmp_path: Path, fake: FakeGh) -> None:
    """PR with `factory:needs-review` is detected but not mutated by sweep."""
    fake.prs_by_label["factory:needs-review"] = [
        {"number": 7, "headRefOid": "abc123", "labels": []}
    ]
    with State(tmp_path / "state.db") as s:
        result = recovery.sweep(s, fake, "factory/repo", "target/repo", tmp_path)
    # Detected but no label ops on the PR.
    assert result["case2"] == 1
    assert fake.label_ops == []


def test_case2_reconciles_orphaned_pr_when_issue_escalated(tmp_path: Path, fake: FakeGh) -> None:
    """Bug #154: a needs-review PR whose linked issue is needs-human (escalated)
    is RECONCILED -- moved off needs-review onto needs-human so it leaves the
    validate pool instead of spinning in case2 detection forever."""
    fake.prs_by_label["factory:needs-review"] = [
        {
            "number": 7,
            "headRefOid": "abc123",
            "labels": [{"name": "factory:needs-review"}],
            "closingIssuesReferences": [{"number": 42}],
        }
    ]
    fake.issue_views[42] = {"number": 42, "labels": [{"name": "factory:needs-human"}]}
    with State(tmp_path / "state.db") as s:
        recovery.sweep(s, fake, "factory/repo", "target/repo", tmp_path)
        rows = s.list_label_transitions(7)
    ops = [(op, num, lbl) for op, _repo, num, lbl in fake.label_ops]
    assert ("add", 7, "factory:needs-human") in ops
    assert ("remove", 7, "factory:needs-review") in ops
    # Transitions recorded for the PR, attributed to recovery.
    keys = {(r["op"], r["label"]) for r in rows}
    assert ("add", "factory:needs-human") in keys
    assert ("remove", "factory:needs-review") in keys


def test_case2_live_pr_not_reconciled(tmp_path: Path, fake: FakeGh) -> None:
    """A needs-review PR whose linked issue is NOT escalated stays untouched
    (detection-only) -- next tick's validator handles it."""
    fake.prs_by_label["factory:needs-review"] = [
        {
            "number": 7,
            "headRefOid": "abc",
            "labels": [{"name": "factory:needs-review"}],
            "closingIssuesReferences": [{"number": 42}],
        }
    ]
    fake.issue_views[42] = {"number": 42, "labels": [{"name": "factory:needs-review"}]}
    with State(tmp_path / "state.db") as s:
        recovery.sweep(s, fake, "factory/repo", "target/repo", tmp_path)
    assert fake.label_ops == []


def test_case1_rescues_stranded_unlabeled_pr(tmp_path: Path, fake: FakeGh) -> None:
    """In-progress issue whose open PR has NO lifecycle label (coder killed
    before Step 8 labeled it -- issue #32) is rescued: PR labeled needs-review,
    the issue's in-progress dropped, so the validator picks it up. NOT reverted
    to accepted (that's the no-PR path)."""
    fake.issues_by_label["factory:in-progress"] = [
        {"number": 42, "labels": [{"name": "factory:in-progress"}]}
    ]
    fake.prs_for_issue[42] = {"number": 88, "labels": []}  # PR opened, never labeled
    with State(tmp_path / "state.db") as s:
        recovery.sweep(s, fake, "factory/repo", "target/repo", tmp_path)
    ops = [(op, num, lbl) for op, _repo, num, lbl in fake.label_ops]
    assert ("add", 88, "factory:needs-review") in ops
    assert ("remove", 42, "factory:in-progress") in ops
    assert ("add", 42, "factory:accepted") not in ops


def test_case1_leaves_labeled_pr_alone(tmp_path: Path, fake: FakeGh) -> None:
    """In-progress issue whose PR already carries needs-review (normal coder
    handoff in flight) is left untouched -- not a stranding."""
    fake.issues_by_label["factory:in-progress"] = [
        {"number": 42, "labels": [{"name": "factory:in-progress"}]}
    ]
    fake.prs_for_issue[42] = {"number": 88, "labels": [{"name": "factory:needs-review"}]}
    with State(tmp_path / "state.db") as s:
        recovery.sweep(s, fake, "factory/repo", "target/repo", tmp_path)
    assert fake.label_ops == []


def test_case3_exhausted_fix_budget_sets_needs_human(tmp_path: Path, fake: FakeGh) -> None:
    """Issue with fix_attempts.count >= 2 -> ensure factory:needs-human."""
    fake.issue_views[99] = {"number": 99, "labels": []}
    with State(tmp_path / "state.db") as s:
        s.increment_fix_attempts(99, last_pr_number=None)
        s.increment_fix_attempts(99, last_pr_number=12)
        assert s.get_fix_attempts(99) == 2
        recovery.sweep(s, fake, "factory/repo", "target/repo", tmp_path)
    ops = [(op, num, lbl) for op, _repo, num, lbl in fake.label_ops]
    assert ("add", 99, "factory:needs-human") in ops


def test_case3_idempotent_when_label_already_present(tmp_path: Path, fake: FakeGh) -> None:
    fake.issue_views[100] = {"number": 100, "labels": [{"name": "factory:needs-human"}]}
    with State(tmp_path / "state.db") as s:
        s.increment_fix_attempts(100, last_pr_number=None)
        s.increment_fix_attempts(100, last_pr_number=None)
        recovery.sweep(s, fake, "factory/repo", "target/repo", tmp_path)
    # No add-label op since the label is already present.
    add_ops = [op for op in fake.label_ops if op[0] == "add" and op[2] == 100]
    assert add_ops == []


def test_case4_stale_lock_deleted(tmp_path: Path, fake: FakeGh) -> None:
    """SQLite per_target_lock row whose expires_at < now -> DELETE."""
    with State(tmp_path / "state.db") as s:
        past = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
        s.conn.execute(
            "INSERT INTO per_target_lock "
            "(issue_number, run_id, role, acquired_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (5, "stale", "coder", past, past),
        )
        result = recovery.sweep(s, fake, "factory/repo", "target/repo", tmp_path)
        assert result["case4"] == 1
        assert s.list_target_locks() == []


# ---------------------------------------------------------------------
# Case 5: per-role DLQ (triage / validator silent-loop guard)
# ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("role", "issue_number"),
    [("triage", 55), ("validator", 56)],
)
def test_case5_per_role_dlq_sets_needs_human(
    tmp_path: Path, fake: FakeGh, role: str, issue_number: int
) -> None:
    """``role_attempts.count >= ROLE_ATTEMPT_CAP`` for triage OR
    validator on an issue -> ``factory:needs-human``. End-to-end through
    ``recovery.sweep()`` (NOT calling the internal case helper
    directly) per the integration rule in code-quality.md.
    """
    fake.issue_views[issue_number] = {"number": issue_number, "labels": []}
    with State(tmp_path / "state.db") as s:
        s.increment_role_attempts(issue_number, role)
        s.increment_role_attempts(issue_number, role)  # count >= 2 now
        result = recovery.sweep(s, fake, "factory/repo", "target/repo", tmp_path)
    assert result["case5"] == 1
    ops = [(op, num, lbl) for op, _repo, num, lbl in fake.label_ops]
    assert ("add", issue_number, "factory:needs-human") in ops


def test_case5_does_not_fire_below_cap(tmp_path: Path, fake: FakeGh) -> None:
    """Symmetry test: count=1 (below ROLE_ATTEMPT_CAP=2) -> no label flip."""
    fake.issue_views[57] = {"number": 57, "labels": []}
    with State(tmp_path / "state.db") as s:
        s.increment_role_attempts(57, "triage")  # count == 1 only
        result = recovery.sweep(s, fake, "factory/repo", "target/repo", tmp_path)
    assert result["case5"] == 0
    ops = [(op, num, lbl) for op, _repo, num, lbl in fake.label_ops]
    assert ("add", 57, "factory:needs-human") not in ops


def test_case5_idempotent_when_label_already_present(tmp_path: Path, fake: FakeGh) -> None:
    """If ``factory:needs-human`` is already set, case 5 must not duplicate
    the add-label op (idempotent re-sweep)."""
    fake.issue_views[58] = {"number": 58, "labels": [{"name": "factory:needs-human"}]}
    with State(tmp_path / "state.db") as s:
        s.increment_role_attempts(58, "triage")
        s.increment_role_attempts(58, "triage")
        result = recovery.sweep(s, fake, "factory/repo", "target/repo", tmp_path)
    assert result["case5"] == 0
    add_ops = [
        (op, num, lbl) for op, _repo, num, lbl in fake.label_ops if op == "add" and num == 58
    ]
    assert add_ops == []


# ---------------------------------------------------------------------
# Case 6: stale needs-fix (no coder action for > STALE_NEEDS_FIX_HOURS)
# ---------------------------------------------------------------------


def test_case6_stale_needs_fix_escalates(tmp_path: Path, fake: FakeGh) -> None:
    """``factory:needs-fix`` issue + last coder attempt > 24h ago + no
    open PR linked -> ``factory:needs-human``.

    We seed role_attempts directly with an old timestamp via SQL since
    the helper always writes ``now()``.
    """
    fake.issues_by_label["factory:needs-fix"] = [
        {"number": 77, "labels": [{"name": "factory:needs-fix"}]}
    ]
    fake.prs_for_issue[77] = None  # no open PR linked
    with State(tmp_path / "state.db") as s:
        old_ts = (datetime.now(UTC) - timedelta(hours=48)).isoformat()
        s.conn.execute(
            "INSERT INTO role_attempts (issue_number, role, count, last_attempt_at) "
            "VALUES (?, ?, ?, ?)",
            (77, "coder", 1, old_ts),
        )
        result = recovery.sweep(s, fake, "factory/repo", "target/repo", tmp_path)
    assert result["case6"] == 1
    ops = [(op, num, lbl) for op, _repo, num, lbl in fake.label_ops]
    assert ("add", 77, "factory:needs-human") in ops


def test_case6_fresh_attempt_does_not_fire(tmp_path: Path, fake: FakeGh) -> None:
    """Symmetry: ``last_attempt_at`` within the 24h horizon -> no escalation."""
    fake.issues_by_label["factory:needs-fix"] = [
        {"number": 78, "labels": [{"name": "factory:needs-fix"}]}
    ]
    fake.prs_for_issue[78] = None
    with State(tmp_path / "state.db") as s:
        recent_ts = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
        s.conn.execute(
            "INSERT INTO role_attempts (issue_number, role, count, last_attempt_at) "
            "VALUES (?, ?, ?, ?)",
            (78, "coder", 1, recent_ts),
        )
        result = recovery.sweep(s, fake, "factory/repo", "target/repo", tmp_path)
    assert result["case6"] == 0
    ops = [(op, num, lbl) for op, _repo, num, lbl in fake.label_ops]
    assert ("add", 78, "factory:needs-human") not in ops


def test_case6_open_pr_blocks_escalation(tmp_path: Path, fake: FakeGh) -> None:
    """Symmetry: open PR linked means coder is mid-fix; do NOT escalate
    even past the 24h horizon."""
    fake.issues_by_label["factory:needs-fix"] = [
        {"number": 79, "labels": [{"name": "factory:needs-fix"}]}
    ]
    fake.prs_for_issue[79] = {"number": 100}  # open PR linked
    with State(tmp_path / "state.db") as s:
        old_ts = (datetime.now(UTC) - timedelta(hours=48)).isoformat()
        s.conn.execute(
            "INSERT INTO role_attempts (issue_number, role, count, last_attempt_at) "
            "VALUES (?, ?, ?, ?)",
            (79, "coder", 1, old_ts),
        )
        result = recovery.sweep(s, fake, "factory/repo", "target/repo", tmp_path)
    assert result["case6"] == 0


def test_case6_idempotent_when_already_needs_human(tmp_path: Path, fake: FakeGh) -> None:
    """If the issue already carries ``factory:needs-human``, case 6
    must not re-add it."""
    fake.issues_by_label["factory:needs-fix"] = [
        {
            "number": 80,
            "labels": [
                {"name": "factory:needs-fix"},
                {"name": "factory:needs-human"},
            ],
        }
    ]
    fake.prs_for_issue[80] = None
    with State(tmp_path / "state.db") as s:
        old_ts = (datetime.now(UTC) - timedelta(hours=48)).isoformat()
        s.conn.execute(
            "INSERT INTO role_attempts (issue_number, role, count, last_attempt_at) "
            "VALUES (?, ?, ?, ?)",
            (80, "coder", 1, old_ts),
        )
        result = recovery.sweep(s, fake, "factory/repo", "target/repo", tmp_path)
    assert result["case6"] == 0
    add_ops = [
        (op, num, lbl) for op, _repo, num, lbl in fake.label_ops if op == "add" and num == 80
    ]
    assert add_ops == []


def test_case6_falls_back_to_fix_attempts_timestamp(tmp_path: Path, fake: FakeGh) -> None:
    """When ``role_attempts(role='coder')`` has no row but
    ``fix_attempts.last_attempt_at`` does, case 6 uses that as the
    staleness signal."""
    fake.issues_by_label["factory:needs-fix"] = [
        {"number": 82, "labels": [{"name": "factory:needs-fix"}]}
    ]
    fake.prs_for_issue[82] = None
    with State(tmp_path / "state.db") as s:
        old_ts = (datetime.now(UTC) - timedelta(hours=48)).isoformat()
        s.conn.execute(
            "INSERT INTO fix_attempts (issue_number, count, last_pr_number, last_attempt_at) "
            "VALUES (?, ?, ?, ?)",
            (82, 1, None, old_ts),
        )
        result = recovery.sweep(s, fake, "factory/repo", "target/repo", tmp_path)
    assert result["case6"] == 1


# ---------------------------------------------------------------------
# Malformed meta.json regression (H1 read_meta returns {} on corrupt JSON)
# ---------------------------------------------------------------------


# ---------------------------------------------------------------------
# Bug #51b regression: escalation cases remove competing labels too
# ---------------------------------------------------------------------


def test_case3_removes_in_progress_when_escalating(tmp_path: Path, fake: FakeGh) -> None:
    """When case 3 escalates an issue to ``factory:needs-human``, it must
    ALSO remove ``factory:in-progress`` so the picker doesn't keep the
    issue in IN_FLIGHT. Without the cleanup, the issue is orphaned with
    both labels and recovery has to special-case it.
    """
    fake.issue_views[23] = {
        "number": 23,
        "labels": [{"name": "factory:in-progress"}],
    }
    with State(tmp_path / "state.db") as s:
        s.increment_fix_attempts(23, last_pr_number=None)
        s.increment_fix_attempts(23, last_pr_number=12)
        assert s.get_fix_attempts(23) == 2
        recovery._case3_exhausted_fix_budget(fake, s, "target/repo")

    add_human_target = ("add", "target/repo", 23, "factory:needs-human")
    remove_ip_target = ("remove", "target/repo", 23, "factory:in-progress")
    add_human = [op for op in fake.label_ops if op == add_human_target]
    remove_in_progress = [op for op in fake.label_ops if op == remove_ip_target]
    assert len(add_human) == 1, f"expected one add needs-human; got {fake.label_ops}"
    assert len(remove_in_progress) == 1, f"expected one remove in-progress; got {fake.label_ops}"


def test_case5_removes_in_progress_when_escalating(tmp_path: Path, fake: FakeGh) -> None:
    """Per-role DLQ escalation (case 5) also removes ``factory:in-progress``
    so the picker drops the issue from IN_FLIGHT consideration.
    """
    fake.issue_views[24] = {
        "number": 24,
        "labels": [{"name": "factory:in-progress"}],
    }
    with State(tmp_path / "state.db") as s:
        s.increment_role_attempts(24, "validator")
        s.increment_role_attempts(24, "validator")  # count = 2 -> cap
        recovery._case5_per_role_dlq(fake, s, "target/repo")

    add_human_target = ("add", "target/repo", 24, "factory:needs-human")
    remove_ip_target = ("remove", "target/repo", 24, "factory:in-progress")
    add_human = [op for op in fake.label_ops if op == add_human_target]
    remove_in_progress = [op for op in fake.label_ops if op == remove_ip_target]
    assert len(add_human) == 1, f"expected one add needs-human; got {fake.label_ops}"
    assert len(remove_in_progress) == 1, f"expected one remove in-progress; got {fake.label_ops}"


def test_case6_removes_needs_fix_when_escalating(tmp_path: Path, fake: FakeGh) -> None:
    """Stale-needs-fix escalation (case 6) removes ``factory:needs-fix``
    so the next picker tick doesn't see it as fix-pr-eligible. Without
    the cleanup, the issue stays in NEEDS_RETRY with the escalation
    label on top, and operator/orchestrator semantics conflict.
    """
    fake.issues_by_label["factory:needs-fix"] = [
        {"number": 25, "labels": [{"name": "factory:needs-fix"}]}
    ]
    fake.prs_for_issue[25] = None  # case 6 precondition: no open PR
    with State(tmp_path / "state.db") as s:
        old_ts = (datetime.now(UTC) - timedelta(hours=48)).isoformat()
        s.conn.execute(
            "INSERT INTO role_attempts (issue_number, role, count, last_attempt_at) "
            "VALUES (?, ?, ?, ?)",
            (25, "coder", 1, old_ts),
        )
        recovery._case6_stale_needs_fix(fake, s, "target/repo")

    add_human_target = ("add", "target/repo", 25, "factory:needs-human")
    remove_nf_target = ("remove", "target/repo", 25, "factory:needs-fix")
    add_human = [op for op in fake.label_ops if op == add_human_target]
    remove_needs_fix = [op for op in fake.label_ops if op == remove_nf_target]
    assert len(add_human) == 1, f"expected one add needs-human; got {fake.label_ops}"
    assert len(remove_needs_fix) == 1, f"expected one remove needs-fix; got {fake.label_ops}"


def test_case1_does_not_crash_on_malformed_meta_json(tmp_path: Path, fake: FakeGh) -> None:
    """Defensive read: a malformed ``meta.json`` (e.g. partial write
    during a crash) must NOT crash the sweep. H1's ``read_meta``
    returns ``{}`` on parse failure; this is the regression guard so a
    future refactor can't reintroduce a hard-fail.
    """
    fake.issues_by_label["factory:in-progress"] = [
        {"number": 90, "labels": [{"name": "factory:in-progress"}]}
    ]
    fake.prs_for_issue[90] = None
    runs_dir = tmp_path / "runs"
    bad = runs_dir / "01H_BAD"
    bad.mkdir(parents=True)
    (bad / "meta.json").write_text("{not json", encoding="utf-8")  # corrupt
    with State(tmp_path / "state.db") as s:
        # Must not raise.
        result = recovery.sweep(s, fake, "factory/repo", "target/repo", runs_dir)
    # Sweep completed; case-1 label flip still applied to the issue
    # (the malformed dir is just not pattern-matched as a candidate to
    # remove because read_meta returned {}).
    assert isinstance(result, dict)
    ops = [(op, num, lbl) for op, _repo, num, lbl in fake.label_ops]
    assert ("add", 90, "factory:accepted") in ops
