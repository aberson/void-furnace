"""Integration tests for :mod:`void_furnace.forensics`.

Tests mock ``subprocess.run`` inside ``forensics._run_gh`` so no real
``gh`` invocation hits the network. Local state (cost_ledger.jsonl,
runs/<id>/meta.json, label_transitions) is exercised end-to-end.

Coverage matches the brief:
  1. Issue with 0 PRs -> prints "no PRs filed" + cost + label state.
  2. 1 PR + 1 critic verdict -> renders the expected single-PR block.
  3. N>1 PRs -> diff similarity computed between consecutive PRs.
  4. gh call fails -> CLI prints a graceful unavailable line, exits 0.
  5. ``--iteration N`` filter narrows the cost-to-date.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

import pytest

from void_furnace import forensics as forensics_module
from void_furnace import main as main_module
from void_furnace.state import State

# ---------------------------------------------------------------------
# env / fixture helpers
# ---------------------------------------------------------------------


def _env(tmp_path: Path) -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        {
            "VF_STATE_DIR": str(tmp_path / "state"),
            "VF_RUNS_DIR": str(tmp_path / "runs"),
            "VF_TELEMETRY_DIR": str(tmp_path / "telemetry"),
            "VF_LOCK_DIR": str(tmp_path / "lock"),
            "VF_FACTORY_REPO": "factory/repo",
            "VF_TARGET_REPO": "target/repo",
            "VF_DAILY_BUDGET_USD": "10.0",
        }
    )
    return env


def _apply_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for k, v in _env(tmp_path).items():
        monkeypatch.setenv(k, v)


def _write_meta(runs_dir: Path, run_id: str, issue_number: int) -> None:
    """Create ``runs/<id>/meta.json`` so the cost-ledger join can find it."""
    run_dir = runs_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "meta.json").write_text(
        json.dumps({"issue_number": issue_number, "role": "coder"}),
        encoding="utf-8",
    )


def _append_cost_row(
    ledger_path: Path,
    *,
    run_id: str,
    usd_signal: float,
    iteration_id: int | None = None,
) -> None:
    """Append one row to cost_ledger.jsonl matching the cost.py schema."""
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    row: dict[str, Any] = {
        "ts": "2026-05-21T08:00:00+00:00",
        "run_id": run_id,
        "role": "coder",
        "input_tokens": 1000,
        "output_tokens": 200,
        "cache_read_tokens": 0,
        "usd_signal": usd_signal,
    }
    if iteration_id is not None:
        row["iteration_id"] = iteration_id
    with ledger_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")


def _seed_label_transition(
    db_path: Path,
    issue_number: int,
    *,
    label: str,
    op: str = "add",
) -> None:
    """Insert one ``label_transitions`` row via the real State API."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with State(db_path) as state:
        state.record_label_transition(
            issue_number,
            op=op,  # type: ignore[arg-type]
            label=label,
            role="triage",
            run_id="forensics-test-seed",
        )


# ---------------------------------------------------------------------
# gh stubs
# ---------------------------------------------------------------------


class _FakeGhResult:
    """Mimic ``subprocess.CompletedProcess`` for the gh-stub call sites."""

    def __init__(self, returncode: int, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _install_gh_stub(
    monkeypatch: pytest.MonkeyPatch,
    handler: Any,
) -> None:
    """Patch ``forensics.subprocess.run`` so all gh calls go through ``handler``.

    ``forensics._run_gh`` invokes ``subprocess.run(["gh", *args], ...)``;
    we strip the leading ``"gh"`` before forwarding so handlers can
    match the post-binary args (``args[:2] == ["issue", "view"]``).
    """

    def _fake_run(args: list[str], **_kwargs: Any) -> _FakeGhResult:
        # Drop the leading "gh" prefix so handler call sites read
        # naturally (``["issue", "view", ...]`` rather than
        # ``["gh", "issue", "view", ...]``).
        forwarded = args[1:] if args and args[0] == "gh" else args
        return handler(forwarded)

    monkeypatch.setattr(forensics_module.subprocess, "run", _fake_run)


# ---------------------------------------------------------------------
# 1. issue with 0 PRs
# ---------------------------------------------------------------------


def test_issue_with_zero_prs_prints_no_prs_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _apply_env(monkeypatch, tmp_path)
    # Seed a label transition so "in flight Xm" has data.
    _seed_label_transition(tmp_path / "state" / "state.db", 99, label="factory:in-progress")

    def _handler(args: list[str]) -> _FakeGhResult:
        # gh issue view 99 ...
        if args[:2] == ["issue", "view"]:
            return _FakeGhResult(
                0,
                json.dumps(
                    {
                        "number": 99,
                        "title": "diagnose me",
                        "labels": [{"name": "factory:in-progress"}],
                        "createdAt": "2026-05-21T04:55:44Z",
                    }
                ),
            )
        if args[:2] == ["pr", "list"]:
            return _FakeGhResult(0, "[]")
        return _FakeGhResult(1, "", f"unhandled gh stub: {args}")

    _install_gh_stub(monkeypatch, _handler)

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = main_module.main(["forensics", "99"])
    assert rc == 0
    out = buf.getvalue()
    assert "ISSUE #99: diagnose me" in out
    assert "Filed: 2026-05-21T04:55:44Z" in out
    assert "factory:in-progress" in out
    assert "no PRs filed for issue 99" in out
    assert "Cost-to-date: $0.00" in out
    assert "RECOMMENDATION:" in out


# ---------------------------------------------------------------------
# 2. one PR with one critic verdict
# ---------------------------------------------------------------------


def test_single_pr_with_critic_verdict_renders_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _apply_env(monkeypatch, tmp_path)

    diff_a = (
        "diff --git a/src/ops.py b/src/ops.py\n"
        "--- a/src/ops.py\n+++ b/src/ops.py\n"
        "@@ -1,2 +1,4 @@\n"
        " from decimal import Decimal\n"
        "+def add(a, b):\n"
        "+    return Decimal(a) + Decimal(b)\n"
    )
    verdict_body = (
        "<!-- factory:validator head=abc1234deadbeef -->\n"
        "## Dark Factory Validation\n\n"
        "**Verdict:** NEEDS_FIX\n\n"
        "**Reason:** missing test for overflow case\n\n"
    )

    def _handler(args: list[str]) -> _FakeGhResult:
        if args[:2] == ["issue", "view"]:
            return _FakeGhResult(
                0,
                json.dumps(
                    {
                        "number": 35,
                        "title": "Decimal arbitrary precision",
                        "labels": [{"name": "factory:needs-fix"}],
                        "createdAt": "2026-05-21T04:00:00Z",
                    }
                ),
            )
        if args[:2] == ["pr", "list"]:
            return _FakeGhResult(
                0,
                json.dumps(
                    [
                        {
                            "number": 41,
                            "headRefName": "factory/issue-35-01KS3NA0Q8GBRK3FE47E9431SR",
                            "headRefOid": "abc1234deadbeefcafe1111",
                            "createdAt": "2026-05-21T06:39:55Z",
                            "state": "OPEN",
                        }
                    ]
                ),
            )
        if args[:2] == ["pr", "diff"]:
            return _FakeGhResult(0, diff_a)
        if args[:2] == ["pr", "view"]:
            return _FakeGhResult(
                0,
                json.dumps(
                    {"comments": [{"body": verdict_body, "createdAt": "2026-05-21T06:42:00Z"}]}
                ),
            )
        return _FakeGhResult(1, "", f"unhandled: {args}")

    _install_gh_stub(monkeypatch, _handler)

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = main_module.main(["forensics", "35"])
    assert rc == 0
    out = buf.getvalue()
    assert "ISSUE #35: Decimal arbitrary precision" in out
    assert "factory:needs-fix" in out
    assert "PR #41 (opened 2026-05-21T06:39:55Z)" in out
    # diff_a: 2 insertions ("+def add..." and "+    return..."), 0 deletions, 1 file
    assert "+2/-0 across 1 files" in out
    assert "critic verdict: NEEDS_FIX" in out
    assert "missing test for overflow case" in out


# ---------------------------------------------------------------------
# 3. N>1 PRs trigger diff-similarity computation
# ---------------------------------------------------------------------


def test_multiple_prs_compute_diff_similarity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _apply_env(monkeypatch, tmp_path)

    diff_one = (
        "diff --git a/src/ops.py b/src/ops.py\n"
        "--- a/src/ops.py\n+++ b/src/ops.py\n"
        "@@ -1 +1,4 @@\n"
        " from decimal import Decimal\n"
        "+def add(a, b):\n"
        "+    return Decimal(a) + Decimal(b)\n"
        "+# end\n"
    )
    # Near-identical -- only one character changed.
    diff_two = diff_one.replace("# end", "# tail")

    def _handler(args: list[str]) -> _FakeGhResult:
        if args[:2] == ["issue", "view"]:
            return _FakeGhResult(
                0,
                json.dumps(
                    {
                        "number": 36,
                        "title": "cli wiring",
                        "labels": [{"name": "factory:in-progress"}],
                        "createdAt": "2026-05-21T04:00:00Z",
                    }
                ),
            )
        if args[:2] == ["pr", "list"]:
            return _FakeGhResult(
                0,
                json.dumps(
                    [
                        {
                            "number": 50,
                            "headRefName": "factory/issue-36-aaa",
                            "headRefOid": "111111111111",
                            "createdAt": "2026-05-21T06:00:00Z",
                            "state": "CLOSED",
                        },
                        {
                            "number": 51,
                            "headRefName": "factory/issue-36-bbb",
                            "headRefOid": "222222222222",
                            "createdAt": "2026-05-21T07:00:00Z",
                            "state": "OPEN",
                        },
                    ]
                ),
            )
        if args[:2] == ["pr", "diff"]:
            # args = ["pr", "diff", "<num>", "--repo", "..."]
            pr_num = args[2]
            if pr_num == "50":
                return _FakeGhResult(0, diff_one)
            if pr_num == "51":
                return _FakeGhResult(0, diff_two)
        if args[:2] == ["pr", "view"]:
            return _FakeGhResult(0, json.dumps({"comments": []}))
        return _FakeGhResult(1, "", f"unhandled: {args}")

    _install_gh_stub(monkeypatch, _handler)

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = main_module.main(["forensics", "36"])
    assert rc == 0
    out = buf.getvalue()
    assert "PR #50 (opened 2026-05-21T06:00:00Z)" in out
    assert "PR #51 retry 1 (opened 2026-05-21T07:00:00Z)" in out
    assert "DIFF SIMILARITY vs prior:" in out
    # The two diffs differ by ~4 chars in a ~250-char body -> very high
    # similarity (>= 0.95). Convergence verdict should be FAIL.
    assert "CONVERGENCE WARNING" in out
    assert "convergence FAIL" in out


# ---------------------------------------------------------------------
# 4. gh failure -> graceful unavailable, exit 0
# ---------------------------------------------------------------------


def test_gh_failure_degrades_to_unavailable_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _apply_env(monkeypatch, tmp_path)
    _seed_label_transition(tmp_path / "state" / "state.db", 77, label="factory:in-progress")

    def _handler(args: list[str]) -> _FakeGhResult:
        # Simulate gh dying on every call.
        return _FakeGhResult(1, "", "gh: network unreachable")

    _install_gh_stub(monkeypatch, _handler)

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = main_module.main(["forensics", "77"])
    # Read-only diagnostic: exit 0 even when every gh call fails.
    assert rc == 0
    out = buf.getvalue()
    assert "ISSUE #77:" in out
    assert "(unavailable)" in out
    assert "network unreachable" in out
    # Local state still rendered (label + cost).
    assert "factory:in-progress" in out
    assert "Cost-to-date: $0.00" in out
    assert "RECOMMENDATION:" in out


# ---------------------------------------------------------------------
# 5. --iteration N narrows cost-to-date
# ---------------------------------------------------------------------


def test_iteration_filter_narrows_cost(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _apply_env(monkeypatch, tmp_path)
    runs_dir = tmp_path / "runs"
    ledger = tmp_path / "telemetry" / "cost_ledger.jsonl"

    # Two cost rows for the same issue but two different iterations.
    _write_meta(runs_dir, "run-iter1-a", 88)
    _write_meta(runs_dir, "run-iter2-b", 88)
    _append_cost_row(ledger, run_id="run-iter1-a", usd_signal=0.50, iteration_id=1)
    _append_cost_row(ledger, run_id="run-iter2-b", usd_signal=1.25, iteration_id=2)

    def _handler(args: list[str]) -> _FakeGhResult:
        if args[:2] == ["issue", "view"]:
            return _FakeGhResult(
                0,
                json.dumps(
                    {
                        "number": 88,
                        "title": "iteration filter check",
                        "labels": [{"name": "factory:accepted"}],
                        "createdAt": "2026-05-21T00:00:00Z",
                    }
                ),
            )
        if args[:2] == ["pr", "list"]:
            return _FakeGhResult(0, "[]")
        return _FakeGhResult(1, "", f"unhandled: {args}")

    _install_gh_stub(monkeypatch, _handler)

    # No filter -> sum across both iterations = $1.75.
    buf_all = io.StringIO()
    with redirect_stdout(buf_all):
        rc = main_module.main(["forensics", "88"])
    assert rc == 0
    assert "Cost-to-date: $1.75" in buf_all.getvalue()

    # --iteration 1 -> only the $0.50 row.
    buf_one = io.StringIO()
    with redirect_stdout(buf_one):
        rc = main_module.main(["forensics", "88", "--iteration", "1"])
    assert rc == 0
    assert "Cost-to-date: $0.50" in buf_one.getvalue()

    # --iteration 2 -> only the $1.25 row.
    buf_two = io.StringIO()
    with redirect_stdout(buf_two):
        rc = main_module.main(["forensics", "88", "--iteration", "2"])
    assert rc == 0
    assert "Cost-to-date: $1.25" in buf_two.getvalue()


# ---------------------------------------------------------------------
# Unit-level: pure helpers
# ---------------------------------------------------------------------


def test_count_diff_lines_excludes_headers() -> None:
    diff = (
        "diff --git a/f.py b/f.py\n"
        "--- a/f.py\n"
        "+++ b/f.py\n"
        "@@ -1,2 +1,3 @@\n"
        " unchanged\n"
        "-old\n"
        "+new\n"
        "+more\n"
    )
    ins, dels, files = forensics_module._count_diff_lines(diff)
    assert ins == 2
    assert dels == 1
    assert files == 1


def test_diff_similarity_identical_is_one() -> None:
    s = "diff body identical"
    assert forensics_module._diff_similarity(s, s) == pytest.approx(1.0)


def test_diff_similarity_empty_input_is_zero() -> None:
    assert forensics_module._diff_similarity("", "anything") == 0.0
    assert forensics_module._diff_similarity("anything", "") == 0.0


def test_classify_status_red_on_any_fail() -> None:
    overall, c, t, conv = forensics_module._classify_status(
        cost_usd=10.0,
        cost_budget=2.0,
        in_flight_s=60.0,
        time_budget=3600.0,
        max_similarity=0.0,
    )
    assert overall == "RED"
    assert c == "FAIL"
    assert t == "OK"
    assert conv == "OK"


def test_classify_status_yellow_on_warn_only() -> None:
    overall, c, t, conv = forensics_module._classify_status(
        cost_usd=1.6,  # 0.75 * 2.0 = 1.5 -> WARN
        cost_budget=2.0,
        in_flight_s=60.0,
        time_budget=3600.0,
        max_similarity=0.0,
    )
    assert overall == "YELLOW"
    assert c == "WARN"


def test_classify_status_green_when_clean() -> None:
    overall, _, _, _ = forensics_module._classify_status(
        cost_usd=0.0,
        cost_budget=2.0,
        in_flight_s=10.0,
        time_budget=3600.0,
        max_similarity=0.0,
    )
    assert overall == "GREEN"


def test_format_duration_renders_hours_minutes() -> None:
    assert forensics_module._format_duration(None) == "unknown"
    assert forensics_module._format_duration(45) == "45s"
    assert forensics_module._format_duration(120) == "2m"
    assert forensics_module._format_duration(3 * 3600 + 14 * 60) == "3h 14m"


def test_run_gh_handles_missing_binary(monkeypatch: pytest.MonkeyPatch) -> None:
    """``_run_gh`` returns rc=-1 + error text on FileNotFoundError."""

    def _raise(_args: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("gh: no such file")

    monkeypatch.setattr(forensics_module.subprocess, "run", _raise)
    rc, stdout, stderr = forensics_module._run_gh(["pr", "list"])
    assert rc == -1
    assert stdout == ""
    assert "gh not found" in stderr


def test_forensics_ignores_unknown_factory_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A label like ``factory:archived-old`` that is NOT in ``labels.ALL_LABELS``
    must NOT be classified or shown as the canonical state.

    ``_current_label_from_issue`` was refactored from
    ``name.startswith("factory:")`` to a membership check against
    ``labels.ALL_LABELS`` to satisfy the ``test_labels.py`` AST guard.
    The AST guard prevents the syntactic shape from coming back, but
    only this behavioural test catches the runtime divergence: if
    membership semantics ever drift back to startswith, an unknown
    ``factory:archived-old`` label would silently bind as the current
    state and confuse the operator.
    """
    _apply_env(monkeypatch, tmp_path)

    def _handler(args: list[str]) -> _FakeGhResult:
        if args[:2] == ["issue", "view"]:
            return _FakeGhResult(
                0,
                json.dumps(
                    {
                        "number": 99,
                        "title": "issue with non-canonical label",
                        # Non-canonical "factory:archived-old" label;
                        # the canonical "factory:needs-review" should
                        # be selected as the current state.
                        "labels": [
                            {"name": "factory:archived-old"},
                            {"name": "factory:needs-review"},
                        ],
                        "createdAt": "2026-05-21T04:00:00Z",
                    }
                ),
            )
        if args[:2] == ["pr", "list"]:
            return _FakeGhResult(0, "[]")
        return _FakeGhResult(1, "", f"unhandled gh stub: {args}")

    _install_gh_stub(monkeypatch, _handler)

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = main_module.main(["forensics", "99"])
    assert rc == 0
    out = buf.getvalue()
    # The canonical label is the state; the non-canonical is dropped.
    assert "factory:needs-review" in out, (
        "Forensics should surface the canonical factory:needs-review label "
        f"as Current state. Output was:\n{out}"
    )
    assert "factory:archived-old" not in out, (
        "Forensics must NOT surface a label outside labels.ALL_LABELS as "
        "the canonical state -- this would mean membership semantics has "
        f"drifted back to startswith. Output was:\n{out}"
    )
