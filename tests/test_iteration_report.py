"""Tests for :mod:`void_furnace.iteration_report`.

Coverage:
  1. test_assemble_happy_path -- full round-trip with mocked gh.
  2. test_assemble_gh_unavailable -- gh fails; title="unavailable", diff=0.
  3. test_render_summary_table_present -- render() produces a Summary section.
  4. test_render_per_issue_section -- render() produces per-issue headings.
  5. test_render_verdict_truncation -- triage_verdict truncated to 120 chars.
  6. test_list_iterations_summary -- table rows match iteration count.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

from void_furnace import iteration_report as ir_module  # noqa: E402
from void_furnace.iteration_report import assemble, list_iterations_summary, render
from void_furnace.state import State

# -----------------------------------------------------------------------
# Helpers
# -----------------------------------------------------------------------


def _make_state(tmp_path: Path) -> State:
    db_path = tmp_path / "state" / "state.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    return State(db_path)


def _seed_iteration(state: State, seed_issues: list[int]) -> int:
    """Insert an open iteration; return its id."""
    return state.iteration_start(seed_issues=seed_issues, notes=None, harness_version_id="v1")


def _seed_label(state: State, issue: int, label: str, op: str = "add") -> None:
    state.record_label_transition(
        issue,
        op=op,  # type: ignore[arg-type]
        label=label,
        role="triage",
        run_id="test-run-id",
    )


def _write_meta(runs_dir: Path, run_id: str, issue_number: int) -> None:
    run_dir = runs_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "meta.json").write_text(
        json.dumps({"issue_number": issue_number, "role": "coder"}),
        encoding="utf-8",
    )


def _append_cost(
    ledger_path: Path,
    *,
    run_id: str,
    usd_signal: float,
    iteration_id: int,
    role: str = "coder",
    provider: str = "anthropic",
    model_id: str = "claude-sonnet-4-6",
) -> None:
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    row: dict[str, Any] = {
        "ts": "2026-06-07T10:00:00+00:00",
        "run_id": run_id,
        "role": role,
        "iteration_id": iteration_id,
        "usd_signal": usd_signal,
        "provider": provider,
        "model_id": model_id,
        "input_tokens": 1000,
        "output_tokens": 200,
    }
    with ledger_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")


class _FakeResult:
    """Mimics subprocess.CompletedProcess."""

    def __init__(self, returncode: int, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _make_gh_handler(issue_title_map: dict[int, str]) -> Any:
    """Build a subprocess.run stub that returns canned gh responses."""

    def _handler(args: list[str], **_kwargs: Any) -> _FakeResult:
        # Drop leading "gh" if present (the shim calls subprocess.run(["gh", ...]))
        stripped = args[1:] if args and args[0] == "gh" else args

        if stripped[:2] == ["issue", "view"]:
            # args: ["issue", "view", "<N>", "--repo", ...]
            try:
                issue_num = int(stripped[2])
            except (IndexError, ValueError):
                return _FakeResult(1, "", "bad args")
            title = issue_title_map.get(issue_num, f"Issue {issue_num}")
            payload = json.dumps({"title": title})
            return _FakeResult(0, payload)

        if stripped[:2] == ["pr", "list"]:
            # Return one PR per issue embedded in branch name.
            try:
                search_arg_idx = stripped.index("--search") + 1
                search_val = stripped[search_arg_idx]  # e.g. "head:factory/issue-42-"
                issue_num = int(search_val.split("factory/issue-")[1].rstrip("-"))
            except (ValueError, IndexError):
                return _FakeResult(0, "[]")
            pr_num = issue_num * 10  # deterministic
            payload = json.dumps(
                [
                    {
                        "number": pr_num,
                        "headRefName": f"factory/issue-{issue_num}-abc",
                        "headRefOid": "deadbeef",
                        "createdAt": "2026-06-07T10:00:00Z",
                        "state": "MERGED",
                    }
                ]
            )
            return _FakeResult(0, payload)

        if stripped[:2] == ["pr", "diff"]:
            diff = (
                "diff --git a/ops.py b/ops.py\n"
                "--- a/ops.py\n+++ b/ops.py\n"
                "+def add(a, b): return a + b\n"
                "-pass\n"
            )
            return _FakeResult(0, diff)

        return _FakeResult(1, "", f"unhandled stub args: {stripped}")

    return _handler


# -----------------------------------------------------------------------
# 1. Happy path
# -----------------------------------------------------------------------


def test_assemble_happy_path(tmp_path: Path) -> None:
    """assemble() returns a fully-populated dict for a two-issue iteration."""
    state = _make_state(tmp_path)
    it_id = _seed_iteration(state, [10, 20])

    # Label transitions for each issue.
    _seed_label(state, 10, "factory:in-progress")
    _seed_label(state, 10, "factory:merged")
    _seed_label(state, 20, "factory:in-progress")
    _seed_label(state, 20, "factory:needs-human")

    # Cost ledger.
    ledger = tmp_path / "telemetry" / "cost_ledger.jsonl"
    runs_dir = tmp_path / "runs"
    _write_meta(runs_dir, "run-10", 10)
    _write_meta(runs_dir, "run-20", 20)
    _append_cost(ledger, run_id="run-10", usd_signal=0.05, iteration_id=it_id)
    _append_cost(ledger, run_id="run-20", usd_signal=0.03, iteration_id=it_id)

    handler = _make_gh_handler({10: "Add ops module", 20: "Cli module"})
    with patch.object(ir_module.subprocess, "run", side_effect=handler):
        result = assemble(state, ledger, it_id, "owner/repo", runs_dir=runs_dir)

    state.close()

    assert result["iteration_id"] == it_id
    assert result["is_open"] is True
    assert result["harness_version_id"] == "v1"
    assert result["seed_issues"] == [10, 20]

    issues = result["issues"]
    assert len(issues) == 2

    issue_10 = next(i for i in issues if i["number"] == 10)
    assert issue_10["title"] == "Add ops module"
    assert issue_10["outcome"] == "merged"
    assert issue_10["pr_number"] == 100  # 10 * 10
    assert issue_10["diff_insertions"] == 1
    assert issue_10["diff_deletions"] == 1
    assert issue_10["diff_files"] == 1
    assert abs(issue_10["cost_usd"] - 0.05) < 1e-9
    assert issue_10["provider"] == "anthropic"
    assert issue_10["model_id"] == "claude-sonnet-4-6"

    issue_20 = next(i for i in issues if i["number"] == 20)
    assert issue_20["outcome"] == "needs-human"

    totals = result["totals"]
    assert totals["merged"] == 1
    assert totals["escalated"] == 1
    assert totals["rejected"] == 0
    assert abs(totals["total_usd"] - 0.08) < 1e-9

    # Transitions are oldest-first.
    t = issue_10["transitions"]
    assert len(t) == 2
    assert t[0]["label"] == "factory:in-progress"
    assert t[1]["label"] == "factory:merged"


# -----------------------------------------------------------------------
# 2. gh unavailable
# -----------------------------------------------------------------------


def test_assemble_gh_unavailable(tmp_path: Path) -> None:
    """When gh returns rc=1, title='unavailable' and diff stats are zeros."""
    state = _make_state(tmp_path)
    it_id = _seed_iteration(state, [42])

    ledger = tmp_path / "telemetry" / "cost_ledger.jsonl"
    runs_dir = tmp_path / "runs"

    def _always_fail(args: list[str], **_kwargs: Any) -> _FakeResult:
        return _FakeResult(1, "", "simulated gh failure")

    with patch.object(ir_module.subprocess, "run", side_effect=_always_fail):
        result = assemble(state, ledger, it_id, "owner/repo", runs_dir=runs_dir)

    state.close()

    issue = result["issues"][0]
    assert issue["title"] == "unavailable"
    assert issue["pr_number"] is None
    assert issue["diff_insertions"] == 0
    assert issue["diff_deletions"] == 0
    assert issue["diff_files"] == 0


# -----------------------------------------------------------------------
# 3. render() - Summary table present
# -----------------------------------------------------------------------


def test_render_summary_table_present() -> None:
    """render() produces a ## Summary section and key metadata rows."""
    data: dict[str, Any] = {
        "iteration_id": 7,
        "started_at": "2026-06-07T08:00:00+00:00",
        "ended_at": "2026-06-07T10:00:00+00:00",
        "harness_version_id": "v1",
        "seed_issues": [1, 2],
        "is_open": False,
        "issues": [],
        "totals": {
            "merged": 1,
            "escalated": 0,
            "rejected": 1,
            "total_usd": 0.12,
            "total_retries": 3,
        },
    }
    md = render(data)
    assert "## Summary" in md
    assert "iteration_id" in md
    assert "7" in md
    assert "ended" in md
    assert "v1" in md
    assert "$0.1200" in md


# -----------------------------------------------------------------------
# 4. render() - per-issue sections
# -----------------------------------------------------------------------


def test_render_per_issue_section() -> None:
    """render() produces '## Issue #N:' heading for each seed issue."""
    issues: list[dict[str, Any]] = [
        {
            "number": 10,
            "title": "Ops module",
            "outcome": "merged",
            "pr_number": 100,
            "diff_insertions": 5,
            "diff_deletions": 2,
            "diff_files": 1,
            "retries": 0,
            "cost_usd": 0.04,
            "provider": "anthropic",
            "model_id": "claude-sonnet-4-6",
            "escalation_reason": None,
            "transitions": [
                {"op": "add", "label": "factory:merged", "role": "coder", "transitioned_at": "t"},
            ],
            "triage_verdict": None,
        },
        {
            "number": 20,
            "title": "Cli module",
            "outcome": "needs-human",
            "pr_number": None,
            "diff_insertions": 0,
            "diff_deletions": 0,
            "diff_files": 0,
            "retries": 2,
            "cost_usd": 0.08,
            "provider": "unavailable",
            "model_id": "unavailable",
            "escalation_reason": "cost_ceiling_2.00usd",
            "transitions": [],
            "triage_verdict": "The issue seems out of scope.",
        },
    ]
    data: dict[str, Any] = {
        "iteration_id": 3,
        "started_at": "2026-06-07T08:00:00+00:00",
        "ended_at": None,
        "harness_version_id": None,
        "seed_issues": [10, 20],
        "is_open": True,
        "issues": issues,
        "totals": {
            "merged": 1,
            "escalated": 1,
            "rejected": 0,
            "total_usd": 0.12,
            "total_retries": 2,
        },
    }
    md = render(data)
    assert "## Issue #10: Ops module" in md
    assert "## Issue #20: Cli module" in md
    # Outcomes table row check.
    assert "| 10 |" in md
    assert "| 20 |" in md
    # Escalation reason.
    assert "cost_ceiling_2.00usd" in md
    # Triage verdict.
    assert "The issue seems out of scope." in md
    # The validator-verdict section was removed (it queried a non-existent
    # `validator_verdicts` table and was always empty in production).
    assert "Validator verdicts" not in md


# -----------------------------------------------------------------------
# 5. render() - verdict truncation
# -----------------------------------------------------------------------


def test_render_verdict_truncation() -> None:
    """triage_verdict is truncated to 120 chars in assemble(); render() uses it as-is."""
    long_reasoning = "x" * 200  # 200 chars — should be truncated to 120 by assemble.
    # Simulate what assemble() would have stored (already-truncated to 120).
    truncated = long_reasoning[:120]
    issues: list[dict[str, Any]] = [
        {
            "number": 5,
            "title": "Tricky issue",
            "outcome": "needs-human",
            "pr_number": None,
            "diff_insertions": 0,
            "diff_deletions": 0,
            "diff_files": 0,
            "retries": 0,
            "cost_usd": 0.0,
            "provider": "unavailable",
            "model_id": "unavailable",
            "escalation_reason": None,
            "transitions": [],
            "triage_verdict": truncated,
        }
    ]
    data: dict[str, Any] = {
        "iteration_id": 1,
        "started_at": "2026-06-07T08:00:00",
        "ended_at": None,
        "harness_version_id": None,
        "seed_issues": [5],
        "is_open": True,
        "issues": issues,
        "totals": {
            "merged": 0,
            "escalated": 1,
            "rejected": 0,
            "total_usd": 0.0,
            "total_retries": 0,
        },
    }
    md = render(data)
    # The truncated string (120 x's) should appear.
    assert "x" * 120 in md
    # The full 200-char string should NOT appear.
    assert "x" * 200 not in md
    # Verify _get_triage_verdict_snippet applies the constant.
    assert ir_module._VERDICT_TRUNCATE == 120  # noqa: SLF001


# -----------------------------------------------------------------------
# 6. list_iterations_summary()
# -----------------------------------------------------------------------


def test_list_iterations_summary(tmp_path: Path) -> None:
    """Table has one row per iteration; status reflects open/ended."""
    state = _make_state(tmp_path)
    id1 = _seed_iteration(state, [100, 200, 300])
    _seed_iteration(state, [400])
    # End the first iteration.
    state.iteration_end(id1, notes=None)

    md = list_iterations_summary(state)
    state.close()

    assert "## Iterations" in md

    # Parse the table rows (skip header rows).
    table_rows = [
        row
        for row in md.splitlines()
        if row.startswith("| ") and "---" not in row and "ID" not in row
    ]
    assert len(table_rows) == 2, f"Expected 2 data rows, got: {table_rows}"

    # First row = id1 (ended); second row = id2 (open).
    row1 = table_rows[0]
    row2 = table_rows[1]

    assert "ended" in row1
    assert "open" in row2

    # Issue counts: id1 has 3 seed issues, id2 has 1.
    assert "| 3 |" in row1
    assert "| 1 |" in row2


# -----------------------------------------------------------------------
# 7. assemble() - pr_diff failure path (F6)
# -----------------------------------------------------------------------


def test_assemble_pr_diff_failure(tmp_path: Path) -> None:
    """When gh returns a PR but pr diff fails, diff stats degrade to zeros."""
    state = _make_state(tmp_path)
    it_id = _seed_iteration(state, [77])

    ledger = tmp_path / "telemetry" / "cost_ledger.jsonl"
    runs_dir = tmp_path / "runs"

    def _handler(args: list[str], **_kwargs: Any) -> _FakeResult:
        stripped = args[1:] if args and args[0] == "gh" else args

        if stripped[:2] == ["issue", "view"]:
            return _FakeResult(0, json.dumps({"title": "Some issue"}))

        if stripped[:2] == ["pr", "list"]:
            payload = json.dumps(
                [
                    {
                        "number": 770,
                        "headRefName": "factory/issue-77-abc",
                        "headRefOid": "deadbeef",
                        "createdAt": "2026-06-07T10:00:00Z",
                        "state": "MERGED",
                    }
                ]
            )
            return _FakeResult(0, payload)

        if stripped[:2] == ["pr", "diff"]:
            # Simulate a failure fetching the diff.
            return _FakeResult(1, "", "gh: could not fetch diff")

        return _FakeResult(1, "", f"unhandled: {stripped}")

    with patch.object(ir_module.subprocess, "run", side_effect=_handler):
        result = assemble(state, ledger, it_id, "owner/repo", runs_dir=runs_dir)

    state.close()

    issue = result["issues"][0]
    assert issue["pr_number"] == 770
    assert issue["diff_insertions"] == 0
    assert issue["diff_deletions"] == 0
    assert issue["diff_files"] == 0


# -----------------------------------------------------------------------
# 8. assemble() - triage_verdict real-row path and 120-char truncation (F7)
# -----------------------------------------------------------------------


def test_assemble_triage_verdict_real_row(tmp_path: Path) -> None:
    """assemble() reads triage_verdicts from the DB and truncates at 120 chars."""
    state = _make_state(tmp_path)
    it_id = _seed_iteration(state, [55])

    ledger = tmp_path / "telemetry" / "cost_ledger.jsonl"
    runs_dir = tmp_path / "runs"

    # Insert a 200-char reasoning directly into the triage_verdicts table.
    long_reasoning = "R" * 200
    state.conn.execute(
        "INSERT INTO triage_verdicts "
        "(issue_number, head_sha, bucket, confidence, reasoning, proposed_action, recorded_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            55,
            "abc123",
            "false_reject",
            0.9,
            long_reasoning,
            "route_to_backlog",
            "2026-06-07T10:00:00+00:00",
        ),
    )
    state.conn.commit()

    def _handler(args: list[str], **_kwargs: Any) -> _FakeResult:
        stripped = args[1:] if args and args[0] == "gh" else args
        if stripped[:2] == ["issue", "view"]:
            return _FakeResult(0, json.dumps({"title": "Tricky issue"}))
        if stripped[:2] == ["pr", "list"]:
            return _FakeResult(0, "[]")
        return _FakeResult(1, "", f"unhandled: {stripped}")

    with patch.object(ir_module.subprocess, "run", side_effect=_handler):
        result = assemble(state, ledger, it_id, "owner/repo", runs_dir=runs_dir)

    state.close()

    issue = result["issues"][0]
    triage_verdict = issue["triage_verdict"]
    # Should be truncated to exactly 120 chars.
    assert triage_verdict == "R" * 120
    assert len(triage_verdict) == 120
    # The full 200-char string should NOT be present.
    assert triage_verdict != "R" * 200
