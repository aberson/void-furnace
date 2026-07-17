"""Tests for void_furnace.orchestrator."""

from __future__ import annotations

import json
import multiprocessing
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from void_furnace import orchestrator
from void_furnace.config import Config
from void_furnace.orchestrator import (
    Action,
    AlreadyRunning,
    _platform_lock_acquire,
    _platform_lock_release,
    tick,
    tick_for_issue,
)
from void_furnace.subprocess_runner import SubprocessUnkillable

# ---------------------------------------------------------------------
# Helpers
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


class FakeGh:
    """In-memory `gh` stub for orchestrator tests."""

    def __init__(self) -> None:
        self.issues_by_label: dict[str, list[dict[str, Any]]] = {}
        self.prs_by_label: dict[str, list[dict[str, Any]]] = {}
        self.label_ops: list[tuple[str, str, int, str]] = []
        self.comments: list[tuple[str, int, str]] = []
        self.body_edits: list[tuple[str, int, str]] = []

    def list_issues_by_label(self, repo: str, label: str) -> list[dict[str, Any]]:
        return list(self.issues_by_label.get(label, []))

    def get_pr_for_issue(self, repo: str, issue_number: int) -> dict[str, Any] | None:
        return None

    def add_label(self, repo: str, issue_number: int, label: str) -> None:
        self.label_ops.append(("add", repo, issue_number, label))

    def remove_label(self, repo: str, issue_number: int, label: str) -> None:
        self.label_ops.append(("remove", repo, issue_number, label))

    def comment(self, repo: str, issue_number: int, body: str) -> None:
        self.comments.append((repo, issue_number, body))

    def edit_issue_body(self, repo: str, issue_number: int, body: str) -> None:
        self.body_edits.append((repo, issue_number, body))

    def get_issue(self, repo: str, number: int) -> dict[str, Any]:
        return {"number": number, "labels": []}

    def _gh_json(self, args: list[str]) -> Any:
        # Mimic `gh pr list --label X --json ...`.
        if "pr" in args and "list" in args and "--label" in args:
            label = args[args.index("--label") + 1]
            return list(self.prs_by_label.get(label, []))
        return None


@pytest.fixture
def fake_gh() -> FakeGh:
    return FakeGh()


# ---------------------------------------------------------------------
# Lockfile
# ---------------------------------------------------------------------


def _hold_lock(path: str, ready_path: str, hold_seconds: float) -> None:
    """Child process: acquire lock, signal ready, hold, release."""
    fd = _platform_lock_acquire(Path(path))
    Path(ready_path).touch()
    time.sleep(hold_seconds)
    _platform_lock_release(fd, Path(path))


def test_lockfile_already_held_returns_zero(tmp_path: Path, fake_gh: FakeGh) -> None:
    """Second concurrent tick exits 0 with `already-running` row in ticks.jsonl."""
    config = _config(tmp_path)
    config.ensure_dirs()
    lock_path = config.lockfile_path
    ready_path = tmp_path / "ready"

    ctx = multiprocessing.get_context("spawn")
    proc = ctx.Process(target=_hold_lock, args=(str(lock_path), str(ready_path), 5.0))
    proc.start()
    try:
        # Wait for child to grab the lock.
        deadline = time.monotonic() + 10
        while not ready_path.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert ready_path.exists(), "child never acquired lock"

        rc = tick(config, gh=fake_gh)
        assert rc == 0
    finally:
        proc.terminate()
        proc.join(timeout=5)

    rows = [
        json.loads(line)
        for line in config.ticks_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert rows, "ticks.jsonl should have at least one row"
    assert rows[-1]["action"] == "noop"
    assert rows[-1]["decision"] == "already-running"


def test_factory_paused_label_exits_zero(tmp_path: Path, fake_gh: FakeGh) -> None:
    """Any open issue with factory:paused -> exit 0 with paused decision."""
    fake_gh.issues_by_label["factory:paused"] = [{"number": 1, "labels": []}]
    config = _config(tmp_path)
    rc = tick(config, gh=fake_gh)
    assert rc == 0
    rows = [
        json.loads(line)
        for line in config.ticks_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert rows[-1]["action"] == "paused"
    assert rows[-1]["decision"] == "factory-paused-label"


def test_budget_exceeded_self_pauses(tmp_path: Path, fake_gh: FakeGh) -> None:
    """When today's usd_signal >= budget, tick adds factory:paused and exits 0."""
    config = _config(tmp_path)
    config.ensure_dirs()
    # Seed a row that exceeds the $10 budget.
    today = datetime.now(UTC).isoformat()
    with config.cost_ledger_path.open("w", encoding="utf-8") as f:
        f.write(
            json.dumps(
                {
                    "ts": today,
                    "run_id": "huge",
                    "role": "coder",
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cache_read_tokens": 0,
                    "usd_signal": 50.0,
                }
            )
            + "\n"
        )
    # Provide an anchor issue under a label that recovery does not touch
    # (`factory:accepted` has no sweep case).
    fake_gh.issues_by_label["factory:accepted"] = [{"number": 77, "labels": []}]
    today_date = datetime.now(UTC).date()
    rc = tick(config, gh=fake_gh, today_utc=today_date)
    assert rc == 0
    add_ops = [op for op in fake_gh.label_ops if op == ("add", "target/repo", 77, "factory:paused")]
    assert add_ops, f"expected factory:paused added; got {fake_gh.label_ops}"
    rows = [
        json.loads(line)
        for line in config.ticks_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert rows[-1]["decision"] == "budget-exceeded"


def test_no_eligible_issues_logs_noop(tmp_path: Path, fake_gh: FakeGh) -> None:
    config = _config(tmp_path)
    rc = tick(config, gh=fake_gh)
    assert rc == 0
    rows = [
        json.loads(line)
        for line in config.ticks_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert rows[-1]["action"] == "noop"
    assert rows[-1]["decision"] == "no-eligible-issues"


def test_autoresearch_lock_held_skips_tick(
    tmp_path: Path, fake_gh: FakeGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Phase N Step N2: when ``autoresearch_lock`` is held, the tick
    emits ``decision="autoresearch-held"`` and does no tick work.

    "No tick work" = the recovery sweep, the factory:paused scan, the
    budget check, the action picker, and dispatch are all skipped.
    The most direct proof: even with a triaging issue queued, no
    dispatch happens (we monkeypatch ``_dispatch_workflow`` to fail
    the test if called).
    """
    from void_furnace.autoresearch import lock as ar_lock
    from void_furnace.state import State

    config = _config(tmp_path)
    config.ensure_dirs()

    # Seed the lock OUTSIDE the orchestrator (mimics the operator's
    # autoresearch CLI subprocess holding it on the same state.db).
    with State(config.db_path) as state:
        ar_lock.acquire(state, "autoresearch")

    # Even with a runnable issue, the tick must not dispatch.
    fake_gh.issues_by_label["factory:triaging"] = [{"number": 7, "labels": []}]

    def _fail_dispatch(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("_dispatch_workflow must not be called while autoresearch lock is held")

    monkeypatch.setattr(orchestrator, "_dispatch_workflow", _fail_dispatch)

    rc = tick(config, gh=fake_gh)
    assert rc == 0
    rows = [
        json.loads(line)
        for line in config.ticks_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert rows[-1]["action"] == "noop"
    assert rows[-1]["decision"] == "autoresearch-held"


def test_autoresearch_lock_not_held_tick_runs_normally(tmp_path: Path, fake_gh: FakeGh) -> None:
    """Phase N Step N2: when ``autoresearch_lock`` is empty, the tick
    proceeds through the normal path (here: no-eligible-issues noop).

    Regression guard against an unconditional autoresearch-held early
    exit.
    """
    config = _config(tmp_path)
    rc = tick(config, gh=fake_gh)
    assert rc == 0
    rows = [
        json.loads(line)
        for line in config.ticks_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert rows[-1]["decision"] != "autoresearch-held"


def test_action_priority_fix_pr_beats_triage(
    tmp_path: Path, fake_gh: FakeGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When a needs-fix PR AND a triaging issue both exist, picks the PR."""
    fake_gh.prs_by_label["factory:needs-fix"] = [
        {"number": 99, "closingIssuesReferences": [{"number": 88}]}
    ]
    fake_gh.issues_by_label["factory:triaging"] = [{"number": 88, "labels": []}]

    captured: dict[str, Any] = {}

    def _fake_dispatch(
        action: Action,
        config: Config,
        state: Any,
        gh: Any,
        cost_ledger: Any,
        run_id: str,
        iteration_id: int | None = None,
    ) -> None:
        captured["action"] = action

    monkeypatch.setattr(orchestrator, "_dispatch_workflow", _fake_dispatch)

    config = _config(tmp_path)
    rc = tick(config, gh=fake_gh)
    assert rc == 0
    assert captured["action"].kind == "fix-pr"
    assert captured["action"].pr_number == 99


def test_subprocess_unkillable_handled_with_needs_human(
    tmp_path: Path, fake_gh: FakeGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dispatch raises SubprocessUnkillable -> orchestrator labels needs-human + exits 0."""
    fake_gh.issues_by_label["factory:triaging"] = [{"number": 55, "labels": []}]

    def _raise(*_args: Any, **_kwargs: Any) -> None:
        raise SubprocessUnkillable("test failure")

    monkeypatch.setattr(orchestrator, "_dispatch_workflow", _raise)

    config = _config(tmp_path)
    rc = tick(config, gh=fake_gh)
    assert rc == 0  # NOT a crash exit.
    add_ops = [op for op in fake_gh.label_ops if op[0] == "add" and op[3] == "factory:needs-human"]
    assert add_ops, "should add factory:needs-human label"
    # Comment was posted with the cleanup message.
    assert any("subprocess unkillable" in body for _r, _i, body in fake_gh.comments)
    rows = [
        json.loads(line)
        for line in config.ticks_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert rows[-1]["decision"] == "subprocess-unkillable"


# ---------------------------------------------------------------------
# H3 Invariant 3: heartbeat thread
# ---------------------------------------------------------------------


def test_heartbeat_thread_is_daemon(tmp_path: Path) -> None:
    """H3 Inv 3 non-negotiable: heartbeat thread MUST be daemon=True so
    it does NOT block process exit if the main tick exits unexpectedly.
    """
    config = _config(tmp_path)
    config.ensure_dirs()
    hb = orchestrator._Heartbeat(
        config.heartbeat_path,
        action="triage",
        run_id="01TEST",
        interval_s=10.0,
    )
    assert hb.thread.daemon is True


def test_heartbeat_writes_payload_immediately_on_start(tmp_path: Path) -> None:
    """Immediate-write contract: first write happens on `start()` BEFORE
    the first interval boundary. Payload carries {ts, pid, action, run_id}.

    The "shifts every `interval_s`" property is implied by Event.wait +
    timeout in the loop; a regression breaking it would also break the
    start/stop lifecycle test. We don't sleep through real wall clock
    here to avoid flakiness.
    """
    config = _config(tmp_path)
    config.ensure_dirs()
    hb = orchestrator._Heartbeat(
        config.heartbeat_path,
        action="implement",
        run_id="01HBT",
        interval_s=60.0,  # long: thread will be sleeping, not re-writing
    )
    hb.start()
    try:
        # Spin briefly for the immediate first write; on slow CI this
        # may take a few ms but does not depend on the interval.
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if config.heartbeat_path.is_file():
                break
            time.sleep(0.01)
        assert config.heartbeat_path.is_file(), (
            "first write must happen immediately on thread start, not after first interval"
        )
        payload = json.loads(config.heartbeat_path.read_text(encoding="utf-8"))
    finally:
        hb.stop(timeout_s=1.0)

    # Payload shape per H3 spec.
    assert "ts" in payload
    assert payload["pid"] == os.getpid()
    assert payload["action"] == "implement"
    assert payload["run_id"] == "01HBT"


def test_heartbeat_thread_stops_within_one_second_of_signal(tmp_path: Path) -> None:
    """Lifecycle test: after `stop()`, the thread MUST exit within 1s.

    The orchestrator's finally clause relies on this so SubprocessUnkillable
    handling does not get blocked by a stuck heartbeat thread.
    """
    config = _config(tmp_path)
    config.ensure_dirs()
    hb = orchestrator._Heartbeat(
        config.heartbeat_path,
        action="validate",
        interval_s=5.0,  # long interval so thread is sleeping when we stop
        run_id=None,
    )
    hb.start()
    time.sleep(0.1)  # let it write once and enter the sleep
    t0 = time.monotonic()
    hb.stop(timeout_s=1.0)
    elapsed = time.monotonic() - t0
    assert not hb.thread.is_alive(), "thread should have exited"
    assert elapsed < 1.0, f"stop took {elapsed:.3f}s; spec requires <1s"


def test_heartbeat_write_failure_is_best_effort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Best-effort contract: an `OSError` on the write logs WARNING
    (`orchestrator.heartbeat_write_failed`) but does NOT crash the
    thread -- tick is NEVER aborted on heartbeat failure.

    We assert the thread is still alive after the first failing write so
    a regression that crashed the thread on OSError is caught -- not
    just "logged the warning once and then quietly died".
    """
    import logging as _logging

    config = _config(tmp_path)
    config.ensure_dirs()
    hb = orchestrator._Heartbeat(
        config.heartbeat_path,
        action="triage",
        interval_s=60.0,  # long so we don't depend on wall-clock retries
    )

    call_count = {"n": 0}
    real_write_text = Path.write_text

    def _boom(self: Path, *args: Any, **kwargs: Any) -> int:
        if str(self).endswith(".tmp"):
            call_count["n"] += 1
            raise OSError("simulated heartbeat write failure")
        return real_write_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", _boom)

    with caplog.at_level(_logging.WARNING, logger="void_furnace.orchestrator"):
        hb.start()
        try:
            # Wait for the immediate first write (which will fail).
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and call_count["n"] == 0:
                time.sleep(0.01)
            # Critical assertion: thread survives the OSError and is
            # still alive sleeping toward the next interval. This is
            # what proves "best-effort" -- not "logged once then died".
            alive_after_failure = hb.thread.is_alive()
        finally:
            hb.stop(timeout_s=1.0)

    assert call_count["n"] >= 1, "write was attempted at least once"
    assert alive_after_failure, "thread must keep running after a failed write"
    hb_warns = [r for r in caplog.records if "orchestrator.heartbeat_write_failed" in r.message]
    assert hb_warns, "expected orchestrator.heartbeat_write_failed WARNING on OSError"


def test_tick_writes_heartbeat_during_dispatch(
    tmp_path: Path, fake_gh: FakeGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Integration through the production caller (tick): when dispatch
    runs, the heartbeat file MUST be written AND its payload must
    reflect THIS tick's action + run_id. This is the seam check that
    the heartbeat is actually wired into tick(), not just a standalone
    helper, and that a regression writing an empty file still fails.
    """
    fake_gh.issues_by_label["factory:triaging"] = [{"number": 77, "labels": []}]

    captured: dict[str, Any] = {}

    def _fake_dispatch(
        action: Action,
        config: Config,
        state: Any,
        gh: Any,
        cost_ledger: Any,
        run_id: str,
        iteration_id: int | None = None,
    ) -> None:
        # During dispatch the heartbeat file should already exist
        # (the heartbeat thread writes immediately on start).
        # Give the thread a few ms to write its first payload.
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            if config.heartbeat_path.is_file():
                captured["payload"] = json.loads(config.heartbeat_path.read_text(encoding="utf-8"))
                captured["dispatch_run_id"] = run_id
                return
            time.sleep(0.01)

    monkeypatch.setattr(orchestrator, "_dispatch_workflow", _fake_dispatch)

    config = _config(tmp_path)
    rc = tick(config, gh=fake_gh)
    assert rc == 0
    assert "payload" in captured, "heartbeat file must exist during dispatch"
    # Content assertions: a regression that wrote an empty/wrong-action
    # file would pass an `.is_file()` check, so verify the seam carries
    # the picked action and the tick's run_id.
    assert captured["payload"]["action"] == "triage"
    assert captured["payload"]["run_id"] == captured["dispatch_run_id"]
    assert captured["payload"]["pid"] == os.getpid()


def test_tick_subprocess_unkillable_stops_heartbeat_before_label_flip(
    tmp_path: Path, fake_gh: FakeGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sequencing: SubprocessUnkillable propagation must stop the heartbeat
    thread BEFORE the orchestrator's needs-human label flip runs. We
    instrument both sides and check the heartbeat thread is no longer
    alive at the time the label flip is invoked.
    """
    fake_gh.issues_by_label["factory:triaging"] = [{"number": 55, "labels": []}]

    # Hold the Heartbeat instance so we can check its state during the
    # SubprocessUnkillable handler.
    captured_hb: dict[str, orchestrator._Heartbeat] = {}
    real_heartbeat_cls = orchestrator._Heartbeat

    class TrackedHeartbeat(real_heartbeat_cls):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            captured_hb["hb"] = self

    monkeypatch.setattr(orchestrator, "_Heartbeat", TrackedHeartbeat)

    def _raise(*_args: Any, **_kwargs: Any) -> None:
        raise SubprocessUnkillable("test failure")

    monkeypatch.setattr(orchestrator, "_dispatch_workflow", _raise)

    label_flip_thread_alive: dict[str, bool] = {}

    real_add_label = fake_gh.add_label

    def _spy_add_label(repo: str, issue_number: int, label: str) -> None:
        if label == "factory:needs-human":
            label_flip_thread_alive["alive"] = captured_hb["hb"].thread.is_alive()
        real_add_label(repo, issue_number, label)

    monkeypatch.setattr(fake_gh, "add_label", _spy_add_label)

    config = _config(tmp_path)
    rc = tick(config, gh=fake_gh)
    assert rc == 0
    # The needs-human label flip must have observed a stopped heartbeat thread.
    assert "alive" in label_flip_thread_alive, "label flip never ran"
    assert label_flip_thread_alive["alive"] is False, (
        "heartbeat thread must be stopped BEFORE the factory:needs-human label flip"
    )


def test_recovery_runs_before_paused_check(
    tmp_path: Path, fake_gh: FakeGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Recovery sweep must run BEFORE the paused/budget checks each tick."""
    order: list[str] = []

    real_sweep = orchestrator.recovery.sweep

    def _spy_sweep(*args: Any, **kwargs: Any) -> dict[str, int]:
        order.append("sweep")
        return real_sweep(*args, **kwargs)

    real_paused = orchestrator._is_factory_paused

    def _spy_paused(*args: Any, **kwargs: Any) -> bool:
        order.append("paused-check")
        return real_paused(*args, **kwargs)

    monkeypatch.setattr(orchestrator.recovery, "sweep", _spy_sweep)
    monkeypatch.setattr(orchestrator, "_is_factory_paused", _spy_paused)

    config = _config(tmp_path)
    tick(config, gh=fake_gh)
    assert order.index("sweep") < order.index("paused-check")


# ---------------------------------------------------------------------
# Bug #51a regression: picker excludes PRs whose linked issue carries
# factory:needs-human (no orphaned ESCALATION work)
# ---------------------------------------------------------------------


def test_picker_skips_pr_when_issue_has_needs_human(fake_gh: FakeGh) -> None:
    """The fix-pr picker MUST not return a PR when the linked issue
    already carries ``factory:needs-human``. The PR was orphaned by a
    prior recovery sweep / coder escalation; resuming work on it would
    walk past the escalation marker the operator is meant to act on.
    """
    # Single PR with factory:needs-fix; its linked issue is escalated.
    fake_gh.prs_by_label["factory:needs-fix"] = [
        {
            "number": 24,
            "closingIssuesReferences": [{"number": 23}],
            "labels": [{"name": "factory:needs-fix"}],
        }
    ]

    # get_issue on issue 23 returns labels including factory:needs-human.
    def _get_issue(repo: str, number: int) -> dict[str, Any]:
        if number == 23:
            return {
                "number": 23,
                "labels": [
                    {"name": "factory:needs-human"},
                    {"name": "factory:in-progress"},
                ],
            }
        return {"number": number, "labels": []}

    fake_gh.get_issue = _get_issue  # type: ignore[method-assign]

    action = orchestrator._pick_next_action(fake_gh, "target/repo")
    assert action is None, (
        f"picker must skip PR with needs-human linked issue; got action={action!r}"
    )


def test_picker_implements_oldest_accepted_issue_first(fake_gh: FakeGh) -> None:
    """Dependency-order guard: with several `factory:accepted` issues, the
    picker implements the LOWEST-numbered (oldest) one first, regardless of
    the order `gh issue list` returns them in.

    `gh issue list` defaults to newest-first; the list below mimics that
    (highest number first). A dependency-ordered seed set is authored
    ops -> cli -> ui -> identity (ascending issue numbers), so the lowest
    number must build first or a consumer seed (importing a not-yet-merged
    producer) fails its gates.
    """
    fake_gh.issues_by_label["factory:accepted"] = [
        {"number": 14, "labels": []},
        {"number": 12, "labels": []},
        {"number": 11, "labels": []},  # oldest seed (ops.py)
        {"number": 13, "labels": []},
    ]
    action = orchestrator._pick_next_action(fake_gh, "target/repo")
    assert action is not None
    assert action.kind == "implement"
    assert action.issue_number == 11, (
        f"picker must implement the oldest (lowest-numbered) accepted issue; got {action!r}"
    )


def test_picker_triages_oldest_issue_first(fake_gh: FakeGh) -> None:
    """Same oldest-first ordering for the triage branch."""
    fake_gh.issues_by_label["factory:triaging"] = [
        {"number": 23, "labels": []},
        {"number": 20, "labels": []},  # oldest
        {"number": 21, "labels": []},
    ]
    action = orchestrator._pick_next_action(fake_gh, "target/repo")
    assert action is not None
    assert action.kind == "triage"
    assert action.issue_number == 20


def test_oldest_issue_number_edge_cases() -> None:
    """`_oldest_issue_number` returns the min int number, or None when the
    list is empty / carries no int `number` field."""
    assert orchestrator._oldest_issue_number([]) is None
    assert orchestrator._oldest_issue_number([{"labels": []}]) is None
    assert orchestrator._oldest_issue_number([{"number": "x"}]) is None
    assert (
        orchestrator._oldest_issue_number(
            [{"number": 9}, {"number": 3}, {"number": 7}, {"title": "no number"}]
        )
        == 3
    )


# ---------------------------------------------------------------------
# R4 (Phase 1.8): per-issue escalation ceilings (cost / time / convergence)
#
# Three gates that fire BEFORE the orchestrator dispatches the coder
# on a fix-pr action. Any trip:
#   - records an escalation_reasons row
#   - flips factory:in-progress -> factory:needs-human on the issue
#   - emits a "ceiling-<gate>" tick row
#   - SKIPS the coder dispatch
#
# Each gate has its own integration test through tick() (the
# production caller); plus a RED test confirming dispatch proceeds
# normally when no gate is tripped, plus a reason-format check.
# ---------------------------------------------------------------------


def _seed_fix_pr(fake_gh: FakeGh, pr_number: int, issue_number: int) -> None:
    """Seed ``fake_gh`` so the picker returns a ``fix-pr`` action."""
    fake_gh.prs_by_label["factory:needs-fix"] = [
        {
            "number": pr_number,
            "closingIssuesReferences": [{"number": issue_number}],
            "labels": [{"name": "factory:needs-fix"}],
        }
    ]


def _seed_cost_ledger_for_issue(
    config: Config,
    run_id: str,
    issue_number: int,
    usd_signal: float,
) -> None:
    """Write one run dir + meta.json + one cost_ledger row tying
    ``run_id`` to ``issue_number`` with ``usd_signal`` total cost."""
    config.ensure_dirs()
    run_dir = config.runs_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "meta.json").write_text(
        json.dumps(
            {
                "run_id": run_id,
                "issue_number": issue_number,
                "role": "coder",
                "started_at": datetime.now(UTC).isoformat(),
            }
        ),
        encoding="utf-8",
    )
    with config.cost_ledger_path.open("a", encoding="utf-8") as f:
        f.write(
            json.dumps(
                {
                    "ts": datetime.now(UTC).isoformat(),
                    "run_id": run_id,
                    "role": "coder",
                    "input_tokens": 1,
                    "output_tokens": 1,
                    "cache_read_tokens": 0,
                    "usd_signal": usd_signal,
                }
            )
            + "\n"
        )


def test_r4_cost_ceiling_escalates_fix_pr_before_dispatch(
    tmp_path: Path, fake_gh: FakeGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When cumulative cost for an issue >= $2.00, the fix-pr gate
    escalates to factory:needs-human and SKIPS the coder dispatch.

    Integration through tick() per the workspace rule
    ``feedback_buildstep_require_integration_test`` (each new gate
    must have an integration test that exercises the production
    caller, not just the helper).
    """
    config = _config(tmp_path)
    config.ensure_dirs()

    _seed_fix_pr(fake_gh, pr_number=24, issue_number=23)
    # Seed cost rows totaling $2.50 (>= $2.00 ceiling).
    _seed_cost_ledger_for_issue(config, run_id="run-a", issue_number=23, usd_signal=1.50)
    _seed_cost_ledger_for_issue(config, run_id="run-b", issue_number=23, usd_signal=1.00)

    dispatched: list[Any] = []

    def _spy_dispatch(*args: Any, **kwargs: Any) -> None:
        dispatched.append((args, kwargs))

    monkeypatch.setattr(orchestrator, "_dispatch_workflow", _spy_dispatch)

    rc = tick(config, gh=fake_gh)
    assert rc == 0
    assert not dispatched, "coder dispatch must be skipped when cost ceiling trips"

    # Label flip: factory:needs-human added + factory:in-progress removed on issue 23.
    add_ops = [
        op for op in fake_gh.label_ops if op == ("add", "target/repo", 23, "factory:needs-human")
    ]
    remove_ops = [
        op for op in fake_gh.label_ops if op == ("remove", "target/repo", 23, "factory:in-progress")
    ]
    assert add_ops, f"expected factory:needs-human added; got {fake_gh.label_ops}"
    assert remove_ops, f"expected factory:in-progress removed; got {fake_gh.label_ops}"

    # escalation_reasons row recorded.
    from void_furnace.state import State

    with State(config.db_path) as state:
        rows = state.list_escalation_reasons(23)
    assert len(rows) == 1
    assert rows[0]["reason"].startswith("cost_ceiling_")

    # tick row carries the ceiling decision.
    tick_rows = [
        json.loads(line)
        for line in config.ticks_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert tick_rows[-1]["action"] == "fix-pr"
    assert tick_rows[-1]["decision"] == "ceiling-cost"


def test_r4_time_ceiling_escalates_fix_pr_before_dispatch(
    tmp_path: Path, fake_gh: FakeGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the issue has been in factory:in-progress for >= 3600s,
    the time gate escalates and SKIPS the coder dispatch.
    """
    from datetime import timedelta

    from void_furnace.state import State

    config = _config(tmp_path)
    config.ensure_dirs()

    _seed_fix_pr(fake_gh, pr_number=25, issue_number=30)

    # Seed a label_transitions row stamped 2 hours ago.
    with State(config.db_path) as state:
        two_hours_ago = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
        state.conn.execute(
            "INSERT INTO label_transitions "
            "(issue_number, op, label, role, run_id, transitioned_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (30, "add", "factory:in-progress", "coder", "old-run", two_hours_ago),
        )

    dispatched: list[Any] = []

    def _spy_dispatch(*args: Any, **kwargs: Any) -> None:
        dispatched.append((args, kwargs))

    monkeypatch.setattr(orchestrator, "_dispatch_workflow", _spy_dispatch)

    rc = tick(config, gh=fake_gh)
    assert rc == 0
    assert not dispatched, "coder dispatch must be skipped when time ceiling trips"

    add_ops = [
        op for op in fake_gh.label_ops if op == ("add", "target/repo", 30, "factory:needs-human")
    ]
    remove_ops = [
        op for op in fake_gh.label_ops if op == ("remove", "target/repo", 30, "factory:in-progress")
    ]
    assert add_ops, f"expected factory:needs-human added; got {fake_gh.label_ops}"
    assert remove_ops, f"expected factory:in-progress removed; got {fake_gh.label_ops}"

    with State(config.db_path) as state:
        rows = state.list_escalation_reasons(30)
    assert len(rows) == 1
    assert rows[0]["reason"].startswith("time_ceiling_")

    tick_rows = [
        json.loads(line)
        for line in config.ticks_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert tick_rows[-1]["decision"] == "ceiling-time"


def test_r4_convergence_ceiling_escalates_fix_pr_before_dispatch(
    tmp_path: Path, fake_gh: FakeGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the two most-recent coder runs share >= 0.80 similarity, the
    convergence gate escalates and SKIPS the coder dispatch.

    Uses monkeypatch on ``_recent_coder_run_diffs`` to inject two
    synthetic run diffs (avoids creating real git clones in the test).
    """
    from void_furnace.state import State

    config = _config(tmp_path)
    config.ensure_dirs()

    _seed_fix_pr(fake_gh, pr_number=26, issue_number=40)

    # Two identical run diffs -> ratio = 1.0 -> trips.
    synthetic_diff = (
        "diff --git a/src/foo.py b/src/foo.py\n"
        "--- a/src/foo.py\n"
        "+++ b/src/foo.py\n"
        "@@ -1,3 +1,3 @@\n"
        " def foo():\n"
        "-    return 1\n"
        "+    return 2\n"
    )

    def _fake_recent(runs_dir: Path, issue_number: int, *, limit: int = 2) -> list[str]:
        return [synthetic_diff, synthetic_diff]

    monkeypatch.setattr(orchestrator, "_recent_coder_run_diffs", _fake_recent)

    dispatched: list[Any] = []

    def _spy_dispatch(*args: Any, **kwargs: Any) -> None:
        dispatched.append((args, kwargs))

    monkeypatch.setattr(orchestrator, "_dispatch_workflow", _spy_dispatch)

    rc = tick(config, gh=fake_gh)
    assert rc == 0
    assert not dispatched, "coder dispatch must be skipped when convergence ceiling trips"

    add_ops = [
        op for op in fake_gh.label_ops if op == ("add", "target/repo", 40, "factory:needs-human")
    ]
    remove_ops = [
        op for op in fake_gh.label_ops if op == ("remove", "target/repo", 40, "factory:in-progress")
    ]
    assert add_ops, f"expected factory:needs-human added; got {fake_gh.label_ops}"
    assert remove_ops, f"expected factory:in-progress removed; got {fake_gh.label_ops}"

    with State(config.db_path) as state:
        rows = state.list_escalation_reasons(40)
    assert len(rows) == 1
    assert rows[0]["reason"].startswith("convergence_")

    tick_rows = [
        json.loads(line)
        for line in config.ticks_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert tick_rows[-1]["decision"] == "ceiling-convergence"


def test_r4_convergence_skips_first_fix_pr_with_single_run(
    tmp_path: Path, fake_gh: FakeGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression (live 2026-06-01): the convergence gate must NOT fire on
    the FIRST fix-pr, when only the implement run exists on disk.

    The old gate compared the PR diff against the single most-recent run
    -- but that run IS the one that opened the PR, so it self-compared to
    ratio 1.0 and escalated #65/#66 to needs-human before the coder ever
    got a second attempt. With only one run, ``_recent_coder_run_diffs``
    returns a single-element list and the gate skips -> dispatch proceeds.
    """
    config = _config(tmp_path)
    config.ensure_dirs()
    _seed_fix_pr(fake_gh, pr_number=28, issue_number=70)

    # Only one coder run exists for this issue (the implement run).
    def _fake_recent(runs_dir: Path, issue_number: int, *, limit: int = 2) -> list[str]:
        return ["diff --git a/x b/x\n@@ -1 +1 @@\n-a\n+b\n"]

    monkeypatch.setattr(orchestrator, "_recent_coder_run_diffs", _fake_recent)

    dispatched: list[Action] = []

    def _spy_dispatch(
        action: Action,
        config: Config,
        state: Any,
        gh: Any,
        cost_ledger: Any,
        run_id: str,
        iteration_id: int | None = None,
    ) -> None:
        dispatched.append(action)

    monkeypatch.setattr(orchestrator, "_dispatch_workflow", _spy_dispatch)

    rc = tick(config, gh=fake_gh)
    assert rc == 0
    assert len(dispatched) == 1, "first fix-pr must dispatch -- convergence cannot judge one run"
    assert dispatched[0].kind == "fix-pr"

    from void_furnace.state import State

    with State(config.db_path) as state:
        assert state.list_escalation_reasons(70) == []
    nh = [op for op in fake_gh.label_ops if op[0] == "add" and op[3] == "factory:needs-human"]
    assert nh == [], "no escalation on the first fix-pr"


# ---------------------------------------------------------------------
# _recent_coder_run_diffs -- HEAD-SHA dedupe (live 2026-07-04 no_diff bug)
#
# A no_diff fix run checks out the PR branch and commits nothing, so its
# clone HEAD equals the prior run's HEAD and its `git diff master HEAD`
# is byte-identical. The gate treated it as a second DISTINCT attempt,
# computed ratio 1.0, and escalated before the budgeted second fix
# attempt dispatched (void_furnace_calc#191, run 01KWNTDZ...). The fix
# dedupes candidates by clone HEAD SHA -- distinct WORK, not distinct
# diff-content. Two REAL attempts that produce identical trees still
# have distinct HEAD SHAs and must still fire the gate.
#
# These tests build REAL tmp git repos (not monkeypatched) and call the
# helper directly. The existing R4 tests above monkeypatch the helper
# and are unaffected.
# ---------------------------------------------------------------------


def _git(cwd: Path, *args: str) -> None:
    """Run a git command in ``cwd`` with a pinned identity so it works on
    Windows and Linux CI without a global git config."""
    import subprocess

    subprocess.run(
        [
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "init.defaultBranch=master",
            *args,
        ],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        shell=False,
        check=True,
    )


def _make_base_repo(base: Path) -> str:
    """Create a git repo at ``base`` with a ``master`` initial commit and a
    ``feature`` branch carrying one extra commit. Returns the feature-tip
    commit SHA."""
    import subprocess

    base.mkdir(parents=True, exist_ok=True)
    _git(base, "init", "-q")
    (base / "a.py").write_text("def a():\n    return 1\n", encoding="utf-8")
    _git(base, "add", "-A")
    _git(base, "commit", "-q", "-m", "initial")
    _git(base, "branch", "-m", "master")  # normalise the branch name
    _git(base, "checkout", "-q", "-b", "feature")
    (base / "a.py").write_text("def a():\n    return 2\n", encoding="utf-8")
    _git(base, "add", "-A")
    _git(base, "commit", "-q", "-m", "feature work")
    head = subprocess.run(
        ["git", "-C", str(base), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        shell=False,
        check=True,
    ).stdout.strip()
    return head


def _make_run_clone(
    runs_dir: Path,
    run_id: str,
    issue_number: int,
    started_at: str,
    base_repo: Path,
    checkout_ref: str,
) -> None:
    """Create ``runs/<run_id>/`` with a meta.json and a ``clone/`` that is a
    real git clone of ``base_repo`` checked out at ``checkout_ref``. The
    clone gets a local ``master`` ref so ``git diff master HEAD`` works.
    """
    run_dir = runs_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "meta.json").write_text(
        json.dumps(
            {
                "run_id": run_id,
                "role": "coder",
                "issue_number": issue_number,
                "started_at": started_at,
            }
        ),
        encoding="utf-8",
    )
    clone = run_dir / "clone"
    _git(runs_dir, "clone", "-q", str(base_repo), str(clone))
    # Ensure a local master ref exists (clone default HEAD is master, but
    # detached-checkout below drops the branch tracking -- pin it first).
    _git(clone, "checkout", "-q", "master")
    _git(clone, "checkout", "-q", checkout_ref)


def test_recent_coder_run_diffs_dedupes_identical_head(tmp_path: Path) -> None:
    """Live 2026-07-04: a no_diff fix run's clone HEAD equals the implement
    run's HEAD, so both clones yield the byte-identical `git diff master
    HEAD`. The gate must treat them as ONE attempt (dedupe by HEAD SHA).

    RED on the pre-fix code: without the HEAD dedupe both runs are
    collected -> returns 2 identical diffs, tripping the gate at ratio
    1.0 before the budgeted second fix attempt runs.
    """
    base = tmp_path / "base"
    feature_head = _make_base_repo(base)

    runs_dir = tmp_path / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)

    # Implement run + no-op fix run: BOTH clones at the same feature tip.
    _make_run_clone(
        runs_dir,
        "run-implement",
        issue_number=191,
        started_at="2026-07-04T05:00:00+00:00",
        base_repo=base,
        checkout_ref=feature_head,
    )
    _make_run_clone(
        runs_dir,
        "run-nodiff-fix",
        issue_number=191,
        started_at="2026-07-04T05:52:00+00:00",
        base_repo=base,
        checkout_ref=feature_head,
    )

    diffs = orchestrator._recent_coder_run_diffs(runs_dir, 191, limit=2)
    assert len(diffs) == 1, (
        "no_diff fix run shares the implement run's HEAD SHA -- it did no new "
        f"work and must be deduped, but got {len(diffs)} diffs"
    )


def _rev_parse(repo: Path) -> str:
    """Return the HEAD commit SHA of ``repo``."""
    import subprocess

    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        shell=False,
        check=True,
    ).stdout.strip()


def test_recent_coder_run_diffs_keeps_distinct_head_identical_diff(tmp_path: Path) -> None:
    """DISTINGUISHING test for the design constraint: two REAL attempts with
    DISTINCT HEAD SHAs whose ``git diff master HEAD`` is BYTE-IDENTICAL must
    STILL both be collected -- identical trees from two genuine attempts are
    the strongest true-convergence signal and the gate must fire.

    Built via revert-then-reapply: attempt-1 commits change X (HEAD_1);
    attempt-2 reverts X then re-commits the identical change (a distinct
    HEAD_2, but its working tree -- and therefore ``git diff master HEAD`` --
    is byte-identical to attempt-1's).

    This is RED under a (forbidden) content-dedup implementation and GREEN
    under the shipped PRIMARY HEAD-dedup. The prior distinct-CONTENT
    companion could not distinguish the two strategies -- this one does.
    """
    base = tmp_path / "base"
    feature_head = _make_base_repo(base)  # feature tip = X applied (return 2)

    # Second attempt: revert X (back to return 1) then re-apply the identical
    # change (return 2). Distinct HEAD, byte-identical tree at the tip.
    _git(base, "checkout", "-q", "feature")
    (base / "a.py").write_text("def a():\n    return 1\n", encoding="utf-8")
    _git(base, "add", "-A")
    _git(base, "commit", "-q", "-m", "revert X")
    (base / "a.py").write_text("def a():\n    return 2\n", encoding="utf-8")
    _git(base, "add", "-A")
    _git(base, "commit", "-q", "-m", "reapply X")
    feature_head_2 = _rev_parse(base)
    assert feature_head_2 != feature_head, "revert-reapply must yield a distinct HEAD SHA"

    runs_dir = tmp_path / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)

    _make_run_clone(
        runs_dir,
        "run-attempt-1",
        issue_number=192,
        started_at="2026-07-04T05:00:00+00:00",
        base_repo=base,
        checkout_ref=feature_head,
    )
    _make_run_clone(
        runs_dir,
        "run-attempt-2",
        issue_number=192,
        started_at="2026-07-04T05:52:00+00:00",
        base_repo=base,
        checkout_ref=feature_head_2,
    )

    # Sanity: the two clones' diffs-vs-master are genuinely byte-identical
    # (so a content-dedup WOULD collapse them, but HEAD-dedup must not).
    d1 = orchestrator._git_diff_against_master(runs_dir / "run-attempt-1" / "clone")
    d2 = orchestrator._git_diff_against_master(runs_dir / "run-attempt-2" / "clone")
    assert d1 is not None and d1.strip(), "fixture must yield a non-empty diff"
    assert d1 == d2, "fixture must yield byte-identical diffs for both clones"

    diffs = orchestrator._recent_coder_run_diffs(runs_dir, 192, limit=2)
    assert len(diffs) == 2, (
        "two attempts with DISTINCT HEAD SHAs are genuine distinct work and must "
        f"both be collected even when their diffs are identical, but got {len(diffs)} diffs"
    )


def test_recent_coder_run_diffs_newest_head_none_does_not_false_escalate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HIGH-finding guard (the PRODUCTION ordering). ``git rev-parse HEAD`` and
    ``git diff master HEAD`` are independent subprocess calls with separate
    timeouts, so a run's HEAD can be unknown while its diff resolves. In the
    real 2026-07-04 bug the no_diff fix run is the NEWEST candidate, so if its
    rev-parse transiently fails (head=None) while the older implement run's
    resolves, a naive design would collect BOTH byte-identical diffs and
    reopen the convergence_1.00 false-escalation.

    Fail-closed fix: a head-None run is skipped outright. With the newest
    (no_diff) run's HEAD forced to None and the older (implement) run's HEAD
    resolving, the result must contain FEWER than 2 diffs so the convergence
    gate (len < 2 -> None) does NOT fire.

    RED before the fail-closed fix (returns 2 -> gate would escalate), GREEN
    after (the head-None newest run is dropped -> 1 diff -> gate skips).
    """
    base = tmp_path / "base"
    feature_head = _make_base_repo(base)

    runs_dir = tmp_path / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)

    _make_run_clone(
        runs_dir,
        "run-implement",
        issue_number=193,
        started_at="2026-07-04T05:00:00+00:00",
        base_repo=base,
        checkout_ref=feature_head,
    )
    _make_run_clone(
        runs_dir,
        "run-nodiff-fix",
        issue_number=193,
        started_at="2026-07-04T05:52:00+00:00",
        base_repo=base,
        checkout_ref=feature_head,
    )

    # Simulate a transient rev-parse failure on the NEWEST (no_diff) run only
    # -- the production ordering. The older implement run's HEAD resolves via
    # the real helper. Diffs still resolve normally for both clones.
    real_head_sha = orchestrator._git_head_sha

    def _flaky_head(clone: Path, **kw: object) -> str | None:
        if "nodiff" in str(clone):
            return None
        return real_head_sha(clone)

    monkeypatch.setattr(orchestrator, "_git_head_sha", _flaky_head)

    diffs = orchestrator._recent_coder_run_diffs(runs_dir, 193, limit=2)
    assert len(diffs) < 2, (
        "newest (no_diff) run's HEAD is unresolvable -- it must be fail-closed "
        "skipped so the convergence gate does not false-escalate on the "
        f"implement run's identical diff, but got {len(diffs)} diffs"
    )


def test_recent_coder_run_diffs_all_head_none_yields_no_diffs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fail-closed corollary: when NO candidate's HEAD can be resolved, every
    run is dropped and the gate gets an empty list (len < 2 -> skips). This is
    the safe degenerate case -- an unidentifiable run never trips the gate.
    """
    base = tmp_path / "base"
    feature_head = _make_base_repo(base)

    runs_dir = tmp_path / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)

    for run_id, started in (
        ("run-implement", "2026-07-04T05:00:00+00:00"),
        ("run-nodiff-fix", "2026-07-04T05:52:00+00:00"),
    ):
        _make_run_clone(
            runs_dir,
            run_id,
            issue_number=194,
            started_at=started,
            base_repo=base,
            checkout_ref=feature_head,
        )

    monkeypatch.setattr(orchestrator, "_git_head_sha", lambda clone, **kw: None)

    diffs = orchestrator._recent_coder_run_diffs(runs_dir, 194, limit=2)
    assert diffs == [], (
        "no candidate's HEAD resolves -- all runs are fail-closed skipped, so "
        f"the gate gets an empty list, but got {len(diffs)} diffs"
    )


# ---------------------------------------------------------------------
# Phase CV Step 1 -- convergence-gate reform: delta diffs + deterministic
# progress reset.
#
# The pre-CV gate scored SequenceMatcher(...).ratio() on the two CUMULATIVE
# `git diff master HEAD` diffs, which is ~0.99 for a small responsive fix on
# a large PR by construction -- it false-escalated the green, mergeable PR
# #199 as convergence_0.99. The reform (a) scores the per-round DELTA and
# (b) NEVER escalates when the last two validator runs' deterministic gate
# evidence improved (red-gate and/or pytest fail count decreased).
# ---------------------------------------------------------------------


def test_round_delta_line_count_identical_diffs_is_zero() -> None:
    """Two byte-identical cumulative diffs -> zero per-round delta: the
    coder re-emitted the same change (a true stall)."""
    diff = (
        "diff --git a/src/foo.py b/src/foo.py\n"
        "--- a/src/foo.py\n"
        "+++ b/src/foo.py\n"
        "@@ -1,3 +1,3 @@\n"
        " def foo():\n"
        "-    return 1\n"
        "+    return 2\n"
    )
    assert orchestrator._round_delta_line_count(diff, diff) == 0


def test_round_delta_line_count_small_fix_on_large_pr_is_substantive() -> None:
    """The #199 shape. A small responsive fix on a large PR leaves the two
    CUMULATIVE diffs ~99% identical (SequenceMatcher.ratio() >= 0.80, which
    the pre-CV gate read as a stall), but the per-round DELTA is substantive
    so the reformed gate does NOT mistake it for a stall.
    """
    import difflib

    header = "diff --git a/m.py b/m.py\n--- a/m.py\n+++ b/m.py\n@@ -0,0 +1,200 @@\n"
    old_lines = [
        f'+    result_{i} = compute_value(arg_{i}, factor={i}, label="item_{i}")'
        for i in range(200)
    ]
    older = header + "\n".join(old_lines) + "\n"
    # Small responsive fix: 8 of the 200 changed lines take different values.
    new_lines = list(old_lines)
    for i in range(8):
        new_lines[i] = (
            f'+    result_{i} = compute_value(arg_{i}, factor={i + 1}, label="fixed_{i}")'
        )
    newer = header + "\n".join(new_lines) + "\n"

    ratio = difflib.SequenceMatcher(None, older, newer).ratio()
    assert ratio >= 0.80, (
        "fixture must reproduce the by-construction high CUMULATIVE similarity "
        f"that false-tripped the pre-CV gate; got {ratio:.3f}"
    )
    delta = orchestrator._round_delta_line_count(older, newer)
    assert delta > orchestrator.CONVERGENCE_MIN_DELTA_LINES, (
        "a genuine responsive fix must produce a per-round delta above the "
        f"stall floor ({orchestrator.CONVERGENCE_MIN_DELTA_LINES}); got {delta}"
    )


def _make_validator_run(
    runs_dir: Path,
    run_id: str,
    pr_number: int,
    started_at: str,
    exit_codes: dict[str, int],
    *,
    pytest_summary: str | None = None,
) -> None:
    """Create a synthetic validator run-dir with the deterministic artifacts
    the progress detector reads: ``meta.json`` (role=validator, issue_number
    == pr_number, matching the real validator's run-dir init), an
    ``exit_codes.json`` (gate-command -> exit code), and -- when
    ``pytest_summary`` is given -- a ``validator_gates.txt`` carrying a pytest
    gate block (the shape ``_persist_run_artifacts`` writes)."""
    run_dir = runs_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "meta.json").write_text(
        json.dumps(
            {
                "run_id": run_id,
                "role": "validator",
                "issue_number": pr_number,
                "started_at": started_at,
            }
        ),
        encoding="utf-8",
    )
    (run_dir / "exit_codes.json").write_text(json.dumps(exit_codes), encoding="utf-8")
    if pytest_summary is not None:
        exit_code = 0 if "failed" not in pytest_summary else 1
        gates_log = (
            "$ uv run pytest -q\n"
            f"[exit_code={exit_code}]\n"
            "--- stdout ---\n"
            f"{pytest_summary}\n"
            "--- stderr ---\n"
        )
        (run_dir / "validator_gates.txt").write_text(gates_log, encoding="utf-8")


def test_pytest_fail_count_scoped_to_pytest_gate(tmp_path: Path) -> None:
    """The pytest fail count is scoped to the pytest gate's block in
    validator_gates.txt -- a "failed" token in a LATER gate's output (e.g.
    ui-smoke) must not leak into the count."""
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    gates = (
        "$ uv run pytest -q\n[exit_code=1]\n--- stdout ---\n"
        "3 failed, 82 passed in 4.0s\n--- stderr ---\n"
        "\n"
        "$ bash scripts/ui-smoke.sh\n[exit_code=1]\n--- stdout ---\n"
        "smoke step 7 failed: 99 checks failed\n--- stderr ---\n"
    )
    (run_dir / "validator_gates.txt").write_text(gates, encoding="utf-8")
    assert orchestrator._pytest_fail_count(run_dir) == 3


def test_pytest_fail_count_zero_when_all_passed(tmp_path: Path) -> None:
    """A pytest summary with only ``passed`` -> fail count 0 (not None)."""
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "validator_gates.txt").write_text(
        "$ uv run pytest -q\n[exit_code=0]\n--- stdout ---\n85 passed in 2.3s\n--- stderr ---\n",
        encoding="utf-8",
    )
    assert orchestrator._pytest_fail_count(run_dir) == 0


def test_pytest_fail_count_none_when_artifact_absent(tmp_path: Path) -> None:
    """No validator_gates.txt (early-return validator run) -> None; red-gate
    count alone then carries the signal."""
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    assert orchestrator._pytest_fail_count(run_dir) is None


def test_recent_validator_run_evidence_matches_pr_and_role(tmp_path: Path) -> None:
    """The evidence walk keeps role==validator rows matched on pr_number
    (the validator records issue_number == pr_number), newest first, and
    ignores other PRs + non-validator roles."""
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    _make_validator_run(runs_dir, "v-a", 400, "2026-07-06T05:00:00+00:00", {"uv run pytest -q": 1})
    _make_validator_run(runs_dir, "v-b", 400, "2026-07-06T05:30:00+00:00", {"uv run pytest -q": 0})
    # A validator run for a DIFFERENT pr -> ignored.
    _make_validator_run(runs_dir, "v-x", 999, "2026-07-06T05:40:00+00:00", {"uv run pytest -q": 1})
    # A coder run with the SAME number + a newer timestamp -> ignored (role).
    coder_dir = runs_dir / "c-400"
    coder_dir.mkdir()
    (coder_dir / "meta.json").write_text(
        json.dumps(
            {
                "run_id": "c-400",
                "role": "coder",
                "issue_number": 400,
                "started_at": "2026-07-06T05:45:00+00:00",
            }
        ),
        encoding="utf-8",
    )
    (coder_dir / "exit_codes.json").write_text(json.dumps({"coder": 0}), encoding="utf-8")

    ev = orchestrator._recent_validator_run_evidence(runs_dir, 400, limit=2)
    assert len(ev) == 2
    assert ev[0].red_gate_count == 0, "newest first: v-b has 0 red gates"
    assert ev[1].red_gate_count == 1, "v-a has 1 red gate"


def test_recent_validator_run_evidence_skips_run_without_exit_codes(tmp_path: Path) -> None:
    """A validator run with no exit_codes.json (early-return path) carries no
    deterministic evidence and is skipped."""
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    early = runs_dir / "v-early"
    early.mkdir()
    (early / "meta.json").write_text(
        json.dumps(
            {
                "run_id": "v-early",
                "role": "validator",
                "issue_number": 401,
                "started_at": "2026-07-06T05:30:00+00:00",
            }
        ),
        encoding="utf-8",
    )
    _make_validator_run(
        runs_dir, "v-real", 401, "2026-07-06T05:00:00+00:00", {"uv run pytest -q": 1}
    )
    ev = orchestrator._recent_validator_run_evidence(runs_dir, 401, limit=2)
    assert len(ev) == 1, "only the run with a readable exit_codes.json contributes evidence"


def test_validator_evidence_improved_red_gate_count_decreased(tmp_path: Path) -> None:
    """Red-gate count 2 -> 1 across the two most-recent validator runs -> the
    coder is making the gates greener -> improved."""
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    _make_validator_run(
        runs_dir,
        "v-old",
        200,
        "2026-07-06T05:00:00+00:00",
        {"uv run pytest -q": 1, "uv run ruff check .": 1, "bash scripts/ui-smoke.sh": 0},
    )
    _make_validator_run(
        runs_dir,
        "v-new",
        200,
        "2026-07-06T05:30:00+00:00",
        {"uv run pytest -q": 0, "uv run ruff check .": 1, "bash scripts/ui-smoke.sh": 0},
    )
    assert orchestrator._validator_evidence_improved(runs_dir, 200) is True


def test_validator_evidence_improved_pytest_fails_decreased(tmp_path: Path) -> None:
    """Red-gate count static (pytest still red) but the pytest fail count
    dropped 5 -> 2 -> improved (the OR arm)."""
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    _make_validator_run(
        runs_dir,
        "v-old",
        201,
        "2026-07-06T05:00:00+00:00",
        {"uv run pytest -q": 1},
        pytest_summary="5 failed, 80 passed in 3.2s",
    )
    _make_validator_run(
        runs_dir,
        "v-new",
        201,
        "2026-07-06T05:30:00+00:00",
        {"uv run pytest -q": 1},
        pytest_summary="2 failed, 83 passed in 3.1s",
    )
    assert orchestrator._validator_evidence_improved(runs_dir, 201) is True


def test_validator_evidence_not_improved_when_gates_static(tmp_path: Path) -> None:
    """Identical red-gate count and no readable pytest delta -> not improved."""
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    _make_validator_run(
        runs_dir,
        "v-old",
        202,
        "2026-07-06T05:00:00+00:00",
        {"uv run pytest -q": 1, "uv run ruff check .": 0},
    )
    _make_validator_run(
        runs_dir,
        "v-new",
        202,
        "2026-07-06T05:30:00+00:00",
        {"uv run pytest -q": 1, "uv run ruff check .": 0},
    )
    assert orchestrator._validator_evidence_improved(runs_dir, 202) is False


def test_validator_evidence_not_improved_when_gates_regressed(tmp_path: Path) -> None:
    """Red-gate count INCREASED (1 -> 2) -> the coder is making things worse,
    definitely not converging -> not improved (does not suppress the gate)."""
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    _make_validator_run(
        runs_dir,
        "v-old",
        204,
        "2026-07-06T05:00:00+00:00",
        {"uv run pytest -q": 1, "uv run ruff check .": 0},
    )
    _make_validator_run(
        runs_dir,
        "v-new",
        204,
        "2026-07-06T05:30:00+00:00",
        {"uv run pytest -q": 1, "uv run ruff check .": 1},
    )
    assert orchestrator._validator_evidence_improved(runs_dir, 204) is False


def test_validator_evidence_not_improved_with_single_run(tmp_path: Path) -> None:
    """Fewer than two validator runs -> no positive proof of progress ->
    not improved (fail-safe: do not suppress the gate)."""
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    _make_validator_run(
        runs_dir, "v-only", 203, "2026-07-06T05:00:00+00:00", {"uv run pytest -q": 1}
    )
    assert orchestrator._validator_evidence_improved(runs_dir, 203) is False


# ---- Integration through the production caller: _check_escalation_ceilings ----


def test_convergence_override_no_escalation_when_validator_evidence_improved(
    tmp_path: Path, fake_gh: FakeGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#195/#199 shape, integration through _check_escalation_ceilings: even
    with a stall-LOOKING zero delta between the two most-recent coder diffs,
    the gate must NOT escalate when the last two validator runs show the
    deterministic gates getting greener (red-gate 2 -> 1). The
    deterministic-progress override is authoritative and reached end-to-end
    from the production ceiling check."""
    from void_furnace.state import State

    config = _config(tmp_path)
    config.ensure_dirs()

    # Two identical coder diffs -> delta 0 (would trip the stall detector).
    stall_diff = "diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n"
    monkeypatch.setattr(
        orchestrator,
        "_recent_coder_run_diffs",
        lambda runs_dir, issue_number, *, limit=2: [stall_diff, stall_diff],
    )
    # Validator evidence for the PR (pr_number=300) improved: red gates 2 -> 1.
    _make_validator_run(
        config.runs_dir,
        "v-old",
        300,
        "2026-07-06T05:00:00+00:00",
        {"uv run pytest -q": 1, "uv run ruff check .": 1},
    )
    _make_validator_run(
        config.runs_dir,
        "v-new",
        300,
        "2026-07-06T05:30:00+00:00",
        {"uv run pytest -q": 0, "uv run ruff check .": 1},
    )

    with State(config.db_path) as state:
        result = orchestrator._check_escalation_ceilings(state, config, fake_gh, 42, 300)
    assert result is None, "improving validator evidence must veto the convergence escalation"


def test_convergence_override_via_pytest_fail_count(
    tmp_path: Path, fake_gh: FakeGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Override via the pytest fail count alone (red-gate count static, pytest
    still red, but fails 5 -> 1) through the production ceiling check."""
    from void_furnace.state import State

    config = _config(tmp_path)
    config.ensure_dirs()

    stall_diff = "diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n"
    monkeypatch.setattr(
        orchestrator,
        "_recent_coder_run_diffs",
        lambda runs_dir, issue_number, *, limit=2: [stall_diff, stall_diff],
    )
    _make_validator_run(
        config.runs_dir,
        "v-old",
        303,
        "2026-07-06T05:00:00+00:00",
        {"uv run pytest -q": 1},
        pytest_summary="5 failed, 80 passed in 3.0s",
    )
    _make_validator_run(
        config.runs_dir,
        "v-new",
        303,
        "2026-07-06T05:30:00+00:00",
        {"uv run pytest -q": 1},
        pytest_summary="1 failed, 84 passed in 3.0s",
    )

    with State(config.db_path) as state:
        result = orchestrator._check_escalation_ceilings(state, config, fake_gh, 45, 303)
    assert result is None, "a decreasing pytest fail count must veto the convergence escalation"


def test_convergence_no_escalation_for_substantive_delta(
    tmp_path: Path, fake_gh: FakeGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The delta fix ALONE (no validator evidence): a genuine responsive fix
    produces a substantive per-round DELTA even when the two CUMULATIVE diffs
    are ~99% similar, so the gate does NOT escalate."""
    from void_furnace.state import State

    config = _config(tmp_path)
    config.ensure_dirs()

    header = "diff --git a/big.py b/big.py\n--- a/big.py\n+++ b/big.py\n@@ -0,0 +1,40 @@\n"
    older = header + "".join(f"+    x{i} = {i}\n" for i in range(40))
    newer = header + "".join(f"+    x{i} = {i + 500 if i < 8 else i}\n" for i in range(40))
    # _recent_coder_run_diffs returns most-recent first: [newer, older].
    monkeypatch.setattr(
        orchestrator,
        "_recent_coder_run_diffs",
        lambda runs_dir, issue_number, *, limit=2: [newer, older],
    )

    with State(config.db_path) as state:
        result = orchestrator._check_escalation_ceilings(state, config, fake_gh, 43, 301)
    assert result is None, "a substantive per-round delta must not be read as a stall"


def test_convergence_escalates_true_stall(
    tmp_path: Path, fake_gh: FakeGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A true stall through the production ceiling check: the newer coder round
    re-emits a near-identical diff (zero delta) AND the validator gates did not
    improve -> escalate. Confirms the reform still fires on genuine stalls."""
    from void_furnace.state import State

    config = _config(tmp_path)
    config.ensure_dirs()

    stall_diff = "diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n"
    monkeypatch.setattr(
        orchestrator,
        "_recent_coder_run_diffs",
        lambda runs_dir, issue_number, *, limit=2: [stall_diff, stall_diff],
    )
    # Validator gates static across the two runs -> no improvement.
    _make_validator_run(
        config.runs_dir, "v-old", 302, "2026-07-06T05:00:00+00:00", {"uv run pytest -q": 1}
    )
    _make_validator_run(
        config.runs_dir, "v-new", 302, "2026-07-06T05:30:00+00:00", {"uv run pytest -q": 1}
    )

    with State(config.db_path) as state:
        result = orchestrator._check_escalation_ceilings(state, config, fake_gh, 44, 302)
    assert result is not None, "a true stall with no deterministic progress must escalate"
    reason, gate = result
    assert gate == "convergence"
    assert reason.startswith("convergence_delta")


def test_r4_no_ceiling_tripped_proceeds_to_dispatch(
    tmp_path: Path, fake_gh: FakeGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    """RED test: when the issue is NOT at any ceiling, the fix-pr
    action proceeds to coder dispatch normally. Confirms the gate
    doesn't escalate spuriously -- without this test a regression
    that always-escalated every fix-pr would silently pass the
    three trip tests above.

    No cost ledger seeded, no label_transitions row, no PR diff
    available -> all three gates return None -> dispatch fires.
    """
    config = _config(tmp_path)
    config.ensure_dirs()
    _seed_fix_pr(fake_gh, pr_number=27, issue_number=50)

    dispatched: list[Action] = []

    def _spy_dispatch(
        action: Action,
        config: Config,
        state: Any,
        gh: Any,
        cost_ledger: Any,
        run_id: str,
        iteration_id: int | None = None,
    ) -> None:
        dispatched.append(action)

    monkeypatch.setattr(orchestrator, "_dispatch_workflow", _spy_dispatch)

    rc = tick(config, gh=fake_gh)
    assert rc == 0
    assert len(dispatched) == 1, "coder dispatch must run when no ceiling trips"
    assert dispatched[0].kind == "fix-pr"
    assert dispatched[0].pr_number == 27
    assert dispatched[0].issue_number == 50

    # No escalation_reasons row recorded.
    from void_furnace.state import State

    with State(config.db_path) as state:
        rows = state.list_escalation_reasons(50)
    assert rows == []

    # No factory:needs-human added.
    nh = [op for op in fake_gh.label_ops if op[0] == "add" and op[3] == "factory:needs-human"]
    assert nh == []


def test_r4_reason_format_matches_gate_kind(tmp_path: Path, fake_gh: FakeGh) -> None:
    """The ``reason`` string passed to ``record_escalation_reason``
    follows the ``<gate>_<value>`` convention so retros can ``LIKE``
    filter by gate kind:
      - cost trip       -> "cost_ceiling_<USD>usd"
      - time trip       -> "time_ceiling_<SECONDS>s"
      - convergence     -> "convergence_delta<N>_sim<RATIO>"
    """
    config = _config(tmp_path)
    config.ensure_dirs()

    # Cost trip.
    _seed_cost_ledger_for_issue(config, run_id="run-cost", issue_number=100, usd_signal=2.5)
    from void_furnace.state import State

    with State(config.db_path) as state:
        ceiling = orchestrator._check_escalation_ceilings(state, config, fake_gh, 100, 200)
    assert ceiling is not None
    assert ceiling[1] == "cost"
    assert ceiling[0].startswith("cost_ceiling_")
    assert ceiling[0].endswith("usd")


# ---------------------------------------------------------------------
# Phase M Step M5 -- integration test for the harness loader pathway
#
# Per code-quality.md § "New components require an integration test
# through the production caller": the harness module is invoked by
# (a) prompt-loading sites (triage/coder/critic/retro) on every tick
# and (b) `iteration start` to stamp the iteration row. This test
# exercises both: it points VF_HARNESS_DIR at the shipped harness/v1/,
# runs `cmd_iteration_start` end-to-end, and asserts:
#
#   1. The new iteration row has harness_version_id="v1" persisted.
#   2. harness.current() loads the v1 snapshot (prompt-load pathway).
#   3. The critic prompt fetched via the holdout module matches the
#      bytes on disk (the KDD-2 holdout source is now the harness).
# ---------------------------------------------------------------------


def test_iteration_start_stamps_harness_version_id_from_active_pointer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end integration: cmd_iteration_start reads
    harness.current().version and writes it to the iteration row.
    Confirms the harness/v1/ snapshot is wired into the production
    iteration-start path.
    """
    import argparse
    import shutil

    from void_furnace import harness
    from void_furnace import main as main_module
    from void_furnace.harness import loader
    from void_furnace.state import State

    repo_root = Path(__file__).resolve().parents[1]
    src_v1 = repo_root / "harness" / "v1"
    src_lineage = repo_root / "harness" / "lineage.json"

    # Stage a tmp harness/ that mirrors the shipped layout.
    harness_dir = tmp_path / "harness"
    shutil.copytree(src_v1, harness_dir / "v1")
    (harness_dir / loader.CURRENT_POINTER).write_text("v1\n", encoding="utf-8")
    shutil.copy(src_lineage, harness_dir / "lineage.json")

    # Point production code at the staged harness + tmp state dirs.
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))
    monkeypatch.setenv("VF_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("VF_RUNS_DIR", str(tmp_path / "runs"))
    monkeypatch.setenv("VF_TELEMETRY_DIR", str(tmp_path / "telemetry"))
    monkeypatch.setenv("VF_LOCK_DIR", str(tmp_path / "lock"))

    # Suppress the gh/git version-capture round-trips so the test does
    # not depend on the workstation having a working `gh` against the
    # real target repo. The helpers return None on failure by design;
    # we replace them with no-op returns to keep the test purely about
    # the harness pathway.
    monkeypatch.setattr(main_module, "_capture_factory_version", lambda _root: "fakefac")
    monkeypatch.setattr(main_module, "_capture_target_version", lambda _repo: "faketgt")
    monkeypatch.setattr(main_module, "_capture_governance_sha", lambda _repo: "fakegov")

    args = argparse.Namespace(issues=[1], notes="m5-integration", func=None)
    rc = main_module.cmd_iteration_start(args)
    assert rc == 0

    # Sanity: harness.current() loads v1 against the tmp pointer.
    assert harness.current().version == "v1"

    # The iteration row carries harness_version_id="v1".
    from void_furnace.config import Config

    config = Config.from_env()
    with State(config.db_path) as state:
        rows = state.iteration_list()
    assert len(rows) == 1
    assert rows[0]["harness_version_id"] == "v1"


def test_holdout_critic_prompt_source_is_active_harness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The critic prompt MUST come from the active harness, not from
    a static importlib path. After flipping CURRENT to a synthetic v2
    with a marker line injected at the top of critic.md, the holdout
    builder MUST surface the marker -- proving the prompt source
    follows harness.current(), not the bundled fallback.
    """
    import shutil

    from void_furnace import holdout
    from void_furnace.harness import loader

    repo_root = Path(__file__).resolve().parents[1]
    src_v1 = repo_root / "harness" / "v1"

    # Stage v1 + synthesize v2 with a marker prepended to critic.md.
    harness_dir = tmp_path / "harness"
    shutil.copytree(src_v1, harness_dir / "v1")
    shutil.copytree(src_v1, harness_dir / "v2")
    marker = "MARKER-PHASE-M-M5-INTEGRATION"
    crit_v2 = harness_dir / "v2" / "prompts" / "critic.md"
    crit_v2.write_text(marker + "\n" + crit_v2.read_text(encoding="utf-8"), encoding="utf-8")
    (harness_dir / loader.CURRENT_POINTER).write_text("v2\n", encoding="utf-8")
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    prompt = holdout.build_critic_prompt(
        issue_body="",
        diff="",
        pytest_output="",
        ui_smoke_output="",
        ci_status="",
        gates=[],
    )
    assert marker in prompt


def _stage_marker_harness(tmp_path: Path, role: str, marker: str) -> Path:
    """Stage a tmp harness with a v1 dir whose ``prompts/<role>.md`` body
    is replaced with ``marker``. Returns the tmp harness root.

    Mirrors the marker-injection pattern from
    ``test_holdout_critic_prompt_source_is_active_harness`` but for the
    other three prompt-loading sites (triage / coder / retro). Each
    site reads its prompt via ``harness.current().prompt(role)``; the
    test asserts the production loader function returns the marker text.
    """
    import shutil

    from void_furnace.harness import loader

    repo_root = Path(__file__).resolve().parents[1]
    src_v1 = repo_root / "harness" / "v1"

    harness_dir = tmp_path / "harness"
    shutil.copytree(src_v1, harness_dir / "v1")
    # Overwrite the role's prompt with the marker so a passing test
    # proves the loader returned THIS file (not a bundled fallback or a
    # cached prior value).
    (harness_dir / "v1" / "prompts" / f"{role}.md").write_text(marker, encoding="utf-8")
    (harness_dir / loader.CURRENT_POINTER).write_text("v1\n", encoding="utf-8")
    return harness_dir


def test_triage_load_template_reads_from_active_harness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M-1: production triage prompt-loader returns harness.current()'s
    triage.md verbatim. Marker-injection proves the harness pathway is
    wired -- a regression that hardcoded the bundled importlib path
    would not surface the marker.
    """
    from void_furnace.workflows import triage

    marker = "MARKER-PHASE-M-M5-TRIAGE"
    harness_dir = _stage_marker_harness(tmp_path, "triage", marker)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    template = triage._load_template()
    assert template == marker


def test_coder_load_template_reads_from_active_harness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M-1: production coder prompt-loader returns harness.current()'s
    coder.md verbatim. See triage variant docstring for rationale.
    """
    from void_furnace.workflows import coder

    marker = "MARKER-PHASE-M-M5-CODER"
    harness_dir = _stage_marker_harness(tmp_path, "coder", marker)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    template = coder._load_template()
    assert template == marker


def test_retro_load_template_reads_from_active_harness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M-1: production retro prompt-loader returns harness.current()'s
    retro.md verbatim. See triage variant docstring for rationale.
    """
    from void_furnace.workflows import retro

    marker = "MARKER-PHASE-M-M5-RETRO"
    harness_dir = _stage_marker_harness(tmp_path, "retro", marker)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    template = retro._load_template()
    assert template == marker


def test_holdout_critic_prompt_flows_through_fallback_when_harness_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M-2: when CURRENT is missing AND no harness dir exists, the
    catastrophe fallback's bundled critic prompt MUST flow through the
    production holdout caller end-to-end. Without this test the
    fallback architecture is unit-tested in isolation but never proven
    to actually feed the holdout boundary.

    Asserts a critic-specific phrase from the bundled
    ``src/void_furnace/prompts/critic.md`` appears in the returned
    prompt -- proving the holdout builder pulled text from the
    fallback, not from a stale cached harness or an empty buffer.
    """
    from void_furnace import holdout

    # Point at a directory that does not exist on disk; the loader
    # detects missing CURRENT and synthesizes the fallback snapshot.
    missing_harness = tmp_path / "nope" / "harness"
    monkeypatch.setenv("VF_HARNESS_DIR", str(missing_harness))

    prompt = holdout.build_critic_prompt(
        issue_body="",
        diff="",
        pytest_output="",
        ui_smoke_output="",
        ci_status="",
        gates=[],
    )
    # Non-empty: a regression that returned "" from the fallback would
    # ship an empty critic prompt to the subprocess (silent failure).
    assert prompt.strip() != ""
    # Critic-specific anchor from the bundled prompt body. "Dark Factory
    # Validation" is the H1 header in src/void_furnace/prompts/critic.md
    # and would not appear in any other role's prompt; any drift would
    # fail this test loudly and let the author re-pick a stable phrase.
    assert "Dark Factory Validation" in prompt


# ---------------------------------------------------------------------
# Phase M-late ML1 (#124): _emit_tick_row stamps harness_version_id
# ---------------------------------------------------------------------


def test_emit_tick_row_stamps_harness_version_id_when_passed(tmp_path: Path) -> None:
    """ML1: ``_emit_tick_row(..., harness_version_id="v1")`` writes the
    field verbatim to the JSONL row.

    Mirrors the existing ``iteration_id`` field's pattern -- when the
    caller passes a value, the row carries it; when omitted, the row
    OMITS the key (matches the "absent = unknown" convention used by
    ``issue_number`` / ``run_id``).
    """
    config = _config(tmp_path)
    config.ensure_dirs()
    orchestrator._emit_tick_row(
        config,
        action="noop",
        decision="ml1-stamped",
        issue_number=None,
        run_id=None,
        duration_ms=5,
        harness_version_id="v1",
    )
    rows = [
        json.loads(line)
        for line in config.ticks_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(rows) == 1
    assert rows[0]["harness_version_id"] == "v1"


def test_emit_tick_row_omits_harness_version_id_when_none(tmp_path: Path) -> None:
    """ML1: omitting the kwarg leaves the key out of the row (matches
    the existing convention for the other Optional fields)."""
    config = _config(tmp_path)
    config.ensure_dirs()
    orchestrator._emit_tick_row(
        config,
        action="noop",
        decision="ml1-omitted",
        issue_number=None,
        run_id=None,
        duration_ms=5,
    )
    rows = [
        json.loads(line)
        for line in config.ticks_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(rows) == 1
    # Field is OMITTED, not None -- matches issue_number / run_id behavior.
    assert "harness_version_id" not in rows[0]


def test_emit_tick_row_stamps_fallback_literal(tmp_path: Path) -> None:
    """ML1 §6 fallback case: a ``"fallback"`` literal flows through
    verbatim (not coerced to None, not dropped). This is the
    substrate-misconfiguration audit signal -- soak forensics can grep
    for ``harness_version_id="fallback"`` to find ticks emitted while
    ``harness/CURRENT`` was missing.
    """
    config = _config(tmp_path)
    config.ensure_dirs()
    orchestrator._emit_tick_row(
        config,
        action="noop",
        decision="fallback-tick",
        issue_number=None,
        run_id=None,
        duration_ms=5,
        harness_version_id="fallback",
    )
    rows = [
        json.loads(line)
        for line in config.ticks_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert rows[-1]["harness_version_id"] == "fallback"


def test_tick_stamps_harness_version_id_on_noop_row(
    tmp_path: Path, fake_gh: FakeGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ML1 production-path: ``tick()`` resolves the harness snapshot
    once per entry and threads ``harness_version_id`` through to every
    ``_emit_tick_row`` call -- including the noop ``no-eligible-issues``
    branch (per §6 D2: stamping is unconditional).

    We can't easily mock the real harness loader without VF_HARNESS_DIR;
    pointing it at an empty dir yields the ``"fallback"`` snapshot,
    which is itself a load-bearing test case (the fallback string is
    what soak forensics greps for).
    """
    # Point harness_root() at an empty dir so current() returns the
    # fallback snapshot ("fallback" version). The orchestrator's stamp
    # path is otherwise identical to a real v1 substrate snapshot.
    empty_harness = tmp_path / "no_harness_here"
    empty_harness.mkdir()
    monkeypatch.setenv("VF_HARNESS_DIR", str(empty_harness))

    config = _config(tmp_path)
    rc = tick(config, gh=fake_gh)
    assert rc == 0
    rows = [
        json.loads(line)
        for line in config.ticks_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert rows, "tick should have emitted at least one row"
    # The fallback literal is the substrate-misconfig signal; per D2
    # the noop row carries it too.
    assert rows[-1]["harness_version_id"] == "fallback"
    assert rows[-1]["action"] == "noop"
    assert rows[-1]["decision"] == "no-eligible-issues"


def test_resolve_harness_version_id_swallows_exceptions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ML1: ``_resolve_harness_version_id`` is a last-resort guard --
    if ``harness_module.current()`` itself raises (which shouldn't
    happen under normal substrate -- it returns the fallback snapshot
    on missing CURRENT), the helper logs + returns ``None`` so the
    tick still emits its telemetry row.
    """

    def _boom() -> None:
        raise RuntimeError("harness lookup blew up")

    monkeypatch.setattr(orchestrator.harness_module, "current", _boom)
    result = orchestrator._resolve_harness_version_id()
    assert result is None


def test_tick_for_issue_stamps_harness_version_id_on_already_running_noop(
    tmp_path: Path, fake_gh: FakeGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ML1 production-path: ``tick_for_issue`` resolves the harness
    snapshot once per entry and threads ``harness_version_id`` through
    to its ``AlreadyRunning`` noop emit -- matching the symmetric stamp
    contract verified for ``tick`` above. Per §6 D2 stamping is
    unconditional, so the pinned-tick already-running row carries the
    field too.

    We force the ``AlreadyRunning`` branch by monkeypatching
    ``_tick_lockfile`` to raise; that's cheaper than spawning a holder
    subprocess and isolates the path under test.
    """
    # Point harness_root() at an empty dir so current() returns the
    # fallback snapshot ("fallback" version) -- same pattern as
    # test_tick_stamps_harness_version_id_on_noop_row above.
    empty_harness = tmp_path / "no_harness_here"
    empty_harness.mkdir()
    monkeypatch.setenv("VF_HARNESS_DIR", str(empty_harness))

    @contextmanager
    def _always_locked(_path: Path) -> Iterator[None]:
        raise AlreadyRunning("forced")
        yield  # pragma: no cover -- generator never reaches yield

    monkeypatch.setattr(orchestrator, "_tick_lockfile", _always_locked)

    config = _config(tmp_path)
    rc, _run_id, skip_reason = tick_for_issue(config, 42, gh=fake_gh)
    assert rc == 0
    assert skip_reason == orchestrator.PINNED_SKIP_LOCKED
    rows = [
        json.loads(line)
        for line in config.ticks_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert rows, "tick_for_issue should have emitted at least one row"
    # The fallback literal proves _resolve_harness_version_id() was
    # called AND its result was threaded into the already-running emit.
    assert rows[-1]["harness_version_id"] == "fallback"
    assert rows[-1]["action"] == "noop"
    assert rows[-1]["decision"] == "already-running"
    assert rows[-1]["issue_number"] == 42


def test_tick_stamps_harness_version_id_on_paused_label_row(
    tmp_path: Path, fake_gh: FakeGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ML1 non-noop _tick_inner emit: the ``factory:paused`` label
    branch emits its tick row via ``_emit_tick_row(..., action="paused",
    decision="factory-paused-label", ...)``. Iter-1 threaded
    ``harness_version_id`` through that call site (line ~1401);
    this test proves the field reaches the JSONL row.

    Same fallback-snapshot fixture pattern as the noop tests -- empty
    VF_HARNESS_DIR yields ``"fallback"`` which we then assert on the
    paused row.
    """
    empty_harness = tmp_path / "no_harness_here"
    empty_harness.mkdir()
    monkeypatch.setenv("VF_HARNESS_DIR", str(empty_harness))

    # Drive _tick_inner's paused-label branch: any open issue with
    # factory:paused makes _is_factory_paused() return True (same
    # fixture pattern as test_factory_paused_label_exits_zero above).
    fake_gh.issues_by_label["factory:paused"] = [{"number": 1, "labels": []}]

    config = _config(tmp_path)
    rc = tick(config, gh=fake_gh)
    assert rc == 0
    rows = [
        json.loads(line)
        for line in config.ticks_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert rows, "tick should have emitted a paused row"
    # The non-noop _tick_inner emit must also carry the stamp.
    assert rows[-1]["action"] == "paused"
    assert rows[-1]["decision"] == "factory-paused-label"
    assert rows[-1]["harness_version_id"] == "fallback"


# ---------------------------------------------------------------------
# Phase RG Step 3: readiness intake gate wiring (picker + dispatch)
# ---------------------------------------------------------------------


def test_picker_returns_readiness_for_unjudged_accepted_issue(
    tmp_path: Path, fake_gh: FakeGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flag ON: an accepted issue with NO recorded readiness verdict for its
    current spec-hash returns a ``readiness`` action (the gate runs before the
    coder).
    """
    from void_furnace.state import State

    monkeypatch.setenv("VF_READINESS_GATE", "1")
    config = _config(tmp_path)
    fake_gh.issues_by_label["factory:accepted"] = [
        {"number": 61, "title": "x", "body": "Add a helper.", "labels": []},
    ]
    with State(config.db_path) as state:
        action = orchestrator._pick_next_action(fake_gh, "target/repo", state)
    assert action is not None
    assert action.kind == "readiness"
    assert action.issue_number == 61


def test_picker_flag_off_skips_gate_returns_implement(
    tmp_path: Path, fake_gh: FakeGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flag OFF (default): the gate ships DARK. Even WITH state provided and NO
    recorded verdict, an unjudged accepted issue goes straight to ``implement``
    -- byte-identical to the pre-RG3 behavior (the readiness branch is skipped).
    """
    from void_furnace.state import State

    monkeypatch.delenv("VF_READINESS_GATE", raising=False)
    config = _config(tmp_path)
    fake_gh.issues_by_label["factory:accepted"] = [
        {"number": 61, "title": "x", "body": "Add a helper.", "labels": []},
    ]
    with State(config.db_path) as state:
        action = orchestrator._pick_next_action(fake_gh, "target/repo", state)
    assert action is not None
    assert action.kind == "implement"
    assert action.issue_number == 61


def test_picker_returns_implement_when_tractable_verdict_recorded(
    tmp_path: Path, fake_gh: FakeGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flag ON: a recorded readiness verdict whose spec-hash matches the issue's
    CURRENT spec means the gate already admitted it -> the picker returns
    ``implement`` (the gate does not re-block an admitted issue).
    """
    from void_furnace.readiness.gate import spec_hash, spec_text_from_issue
    from void_furnace.state import State

    monkeypatch.setenv("VF_READINESS_GATE", "1")
    config = _config(tmp_path)
    issue = {
        "number": 60,
        "title": "sub",
        "body": "Implement subtract(a: int) -> int.",
        "labels": [],
    }
    fake_gh.issues_by_label["factory:accepted"] = [issue]
    with State(config.db_path) as state:
        digest = spec_hash(spec_text_from_issue(issue))
        state.record_readiness_verdict(60, digest, "TRACTABLE", 1.0, "ok")
        action = orchestrator._pick_next_action(fake_gh, "target/repo", state)
    assert action is not None
    assert action.kind == "implement"
    assert action.issue_number == 60


def test_picker_regates_when_spec_edited(
    tmp_path: Path, fake_gh: FakeGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flag ON: a verdict recorded for a STALE spec-hash (the issue was
    re-edited) does not admit the new spec -> the picker re-gates
    (``readiness``).
    """
    from void_furnace.state import State

    monkeypatch.setenv("VF_READINESS_GATE", "1")
    config = _config(tmp_path)
    fake_gh.issues_by_label["factory:accepted"] = [
        {"number": 62, "title": "t", "body": "EDITED body.", "labels": []},
    ]
    with State(config.db_path) as state:
        state.record_readiness_verdict(62, "STALE-HASH", "TRACTABLE", 1.0, "old spec")
        action = orchestrator._pick_next_action(fake_gh, "target/repo", state)
    assert action is not None
    assert action.kind == "readiness"


@pytest.mark.parametrize(
    ("bucket", "expected_regate"),
    [
        ("TRACTABLE", False),  # admit row for the current spec -> skip gate, implement
        ("INTRACTABLE", True),  # reject row must RE-GATE, never re-admit
        ("BLOCKED", True),  # reject row must RE-GATE, never re-admit
    ],
)
def test_needs_readiness_gate_is_bucket_aware(
    tmp_path: Path, bucket: str, expected_regate: bool
) -> None:
    """Defense-in-depth: ``_needs_readiness_gate`` discriminates by verdict
    bucket even when the spec-hash matches. Only a TRACTABLE (admit) row
    short-circuits the gate (return False -> dispatch coder); an escalate-bucket
    (INTRACTABLE / BLOCKED) row must RE-GATE (return True) so a reject verdict
    can never re-admit the coder if the issue somehow re-enters the accepted
    pool (fix (b) footgun closure).
    """
    from void_furnace.readiness.gate import spec_hash, spec_text_from_issue
    from void_furnace.state import State

    issue = {
        "number": 77,
        "title": "sub",
        "body": "Implement subtract(a: int) -> int.",
        "labels": [{"name": "factory:accepted"}],
    }
    with State(tmp_path / "state.db") as state:
        digest = spec_hash(spec_text_from_issue(issue))
        state.record_readiness_verdict(77, digest, bucket, 1.0, "recorded")
        assert orchestrator._needs_readiness_gate(state, [issue], 77) is expected_regate


def test_picker_without_state_skips_gate(fake_gh: FakeGh, monkeypatch: pytest.MonkeyPatch) -> None:
    """Backward-compat: ``_pick_next_action`` with state=None (the default)
    skips the gate and returns ``implement`` -- the pre-RG3 behavior -- even
    with the flag ON (state=None short-circuits before the flag check).
    """
    monkeypatch.setenv("VF_READINESS_GATE", "1")
    fake_gh.issues_by_label["factory:accepted"] = [{"number": 63, "labels": []}]
    action = orchestrator._pick_next_action(fake_gh, "target/repo")
    assert action is not None
    assert action.kind == "implement"
    assert action.issue_number == 63


def test_tick_readiness_gate_escalates_intractable_accepted_issue_end_to_end(
    tmp_path: Path, fake_gh: FakeGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Silent-wiring guard: with the flag ON, a full production tick over an
    accepted issue whose spec is INTRACTABLE (Streamlit) picks a ``readiness``
    action, executes the REAL dispatch (no monkeypatch of the workflow), and
    reaches ``factory:needs-human`` end-to-end (label swap + comment), recording
    NO admit verdict.
    """
    from void_furnace.state import State

    monkeypatch.setenv("VF_READINESS_GATE", "1")
    config = _config(tmp_path)
    body = "Build a Streamlit UI page for the calculator."
    fake_gh.issues_by_label["factory:accepted"] = [
        {"number": 50, "title": "UI page", "body": body, "labels": [{"name": "factory:accepted"}]},
    ]

    def _get_issue(repo: str, number: int) -> dict[str, Any]:
        return {
            "number": number,
            "title": "UI page",
            "body": body,
            "labels": [{"name": "factory:accepted"}],
            "state": "OPEN",
        }

    fake_gh.get_issue = _get_issue  # type: ignore[method-assign]

    rc = tick(config, gh=fake_gh)
    assert rc == 0

    # The gate swapped accepted -> needs-human.
    assert ("add", "target/repo", 50, "factory:needs-human") in fake_gh.label_ops
    assert ("remove", "target/repo", 50, "factory:accepted") in fake_gh.label_ops
    # A reasoned verdict comment was posted.
    assert any(iss == 50 for _r, iss, _b in fake_gh.comments)

    # The dispatched tick row is the readiness action.
    rows = [
        json.loads(line)
        for line in config.ticks_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert rows[-1]["action"] == "readiness"
    assert rows[-1]["decision"] == "dispatched"

    # Forensics: the escalation records a verdict row, but only AFTER the
    # accepted -> needs-human swap succeeded (asserted above via label_ops), so
    # the picker never re-admits it. The row attributes the gate reject.
    with State(config.db_path) as state:
        row = state.get_readiness_verdict(50)
        assert row is not None
        assert row["bucket"] == "INTRACTABLE"


def test_tick_readiness_gate_admits_tractable_issue_round_trip(
    tmp_path: Path, fake_gh: FakeGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Admit -> implement round-trip across the TWO real gh readers (flag ON).

    Guards the CLAUDE.md producer-consumer-drift failure mode: the gate reads
    the spec via ``gh.get_issue`` (consumer) while the picker reads it via
    ``gh.list_issues_by_label`` (producer). Both hash the SAME title+body, so a
    TRACTABLE issue admitted by a first real ``tick()`` (which records the
    verdict keyed by ``get_issue``'s spec-hash) is seen as already-judged by a
    SECOND ``tick()``'s picker (hashing ``list_issues_by_label``'s spec) and
    routes to ``implement`` -- NOT re-gated to ``readiness``. If the two readers
    ever fetched different fields, the hashes would diverge and the issue would
    re-gate forever; this test would then fail.
    """
    from void_furnace.readiness.gate import spec_hash, spec_text_from_issue
    from void_furnace.state import State

    monkeypatch.setenv("VF_READINESS_GATE", "1")
    config = _config(tmp_path)
    title = "subtract helper"
    body = "Implement subtract(a: int, b: int) -> int in ops.py; fully annotated."
    # BOTH readers MUST return the SAME title+body so the producer (picker,
    # hashing list_issues_by_label) and consumer (gate, hashing get_issue)
    # agree on the spec-hash. The FakeGh default get_issue returns no
    # title/body -- overriding it (and seeding list_issues_by_label with the
    # same fields) is exactly the drift trap this test guards.
    accepted = {
        "number": 55,
        "title": title,
        "body": body,
        "labels": [{"name": "factory:accepted"}],
    }
    fake_gh.issues_by_label["factory:accepted"] = [accepted]

    def _get_issue(repo: str, number: int) -> dict[str, Any]:
        return {
            "number": number,
            "title": title,
            "body": body,
            "labels": [{"name": "factory:accepted"}],
            "state": "OPEN",
        }

    fake_gh.get_issue = _get_issue  # type: ignore[method-assign]

    # Tick 1: the picker returns ``readiness`` and the REAL gate dispatch runs
    # (pure -- no coder), recording a TRACTABLE verdict keyed by the spec-hash.
    rc1 = tick(config, gh=fake_gh)
    assert rc1 == 0
    rows = [
        json.loads(line)
        for line in config.ticks_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert rows[-1]["action"] == "readiness"
    assert rows[-1]["decision"] == "dispatched"

    # The admit left factory:accepted in place and recorded no escalation.
    assert not any(op[3] == "factory:needs-human" for op in fake_gh.label_ops)
    with State(config.db_path) as state:
        verdict = state.get_readiness_verdict(55)
        assert verdict is not None
        assert verdict["bucket"] == "TRACTABLE"
        expected_hash = spec_hash(spec_text_from_issue(_get_issue("target/repo", 55)))
        assert verdict["spec_hash"] == expected_hash

    # Tick 2: the picker (reading list_issues_by_label) sees the matching
    # spec-hash -> ``implement``, NOT ``readiness``. Capture the dispatched
    # action so the real coder workflow does not run.
    captured: dict[str, Any] = {}

    def _capture_dispatch(
        action: Action,
        config_: Config,
        state_: Any,
        gh_: Any,
        cost_ledger_: Any,
        run_id_: str,
        iteration_id: int | None = None,
    ) -> str | None:
        captured["kind"] = action.kind
        captured["issue"] = action.issue_number
        return None

    monkeypatch.setattr(orchestrator, "_dispatch_workflow", _capture_dispatch)
    rc2 = tick(config, gh=fake_gh)
    assert rc2 == 0
    assert captured["kind"] == "implement"
    assert captured["issue"] == 55


class _StatefulReadinessGh:
    """Single-issue stateful gh stub whose body + labels mutate in place.

    ``list_issues_by_label`` and ``get_issue`` both read the SAME issue dict, so
    an ``edit_issue_body`` performed by the enrichment gate is seen by BOTH the
    picker (producer) and the gate (consumer) on the next tick -- exactly the
    accepted -> (enriched, still accepted) -> implement convergence this test
    drives.
    """

    def __init__(self, number: int, title: str, body: str) -> None:
        self.number = number
        self.title = title
        self.body = body
        self.labels: set[str] = {"factory:accepted"}
        self.body_edits: list[tuple[str, int, str]] = []
        self.comments: list[tuple[str, int, str]] = []
        self.label_ops: list[tuple[str, str, int, str]] = []

    def list_issues_by_label(self, repo: str, label: str) -> list[dict[str, Any]]:
        if label in self.labels:
            return [self._issue()]
        return []

    def _issue(self) -> dict[str, Any]:
        return {
            "number": self.number,
            "title": self.title,
            "body": self.body,
            "labels": [{"name": n} for n in sorted(self.labels)],
            "state": "OPEN",
        }

    def get_issue(self, repo: str, number: int) -> dict[str, Any]:
        return self._issue()

    def get_pr_for_issue(self, repo: str, issue_number: int) -> dict[str, Any] | None:
        return None

    def add_label(self, repo: str, issue_number: int, label: str) -> None:
        self.labels.add(label)
        self.label_ops.append(("add", repo, issue_number, label))

    def remove_label(self, repo: str, issue_number: int, label: str) -> None:
        self.labels.discard(label)
        self.label_ops.append(("remove", repo, issue_number, label))

    def comment(self, repo: str, issue_number: int, body: str) -> None:
        self.comments.append((repo, issue_number, body))

    def edit_issue_body(self, repo: str, issue_number: int, body: str) -> None:
        self.body = body
        self.body_edits.append((repo, issue_number, body))

    def _gh_json(self, args: list[str]) -> Any:
        return []  # no open PRs in any state


def test_tick_readiness_gate_enriches_then_converges_to_implement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end convergence (flag ON): an ENRICHABLE accepted issue is
    auto-enriched (Step 4) while staying ``factory:accepted``, the enriched issue
    is re-judged TRACTABLE on the next tick, and the picker then returns
    ``implement`` -- the full accepted -> (enriched, still accepted) -> implement
    path via real ``tick()`` / ``_pick_next_action`` (no workflow monkeypatch;
    the gate dispatch is pure).
    """
    from void_furnace.readiness.gate import spec_hash, spec_text_from_issue
    from void_furnace.readiness.judge import ENRICHMENT_STRICT_MYPY
    from void_furnace.state import State

    monkeypatch.setenv("VF_READINESS_GATE", "1")
    config = _config(tmp_path)
    # ENRICHABLE spec: tractable but missing the strict-mypy annotation clause.
    original_body = "Implement a subtract(a, b) helper in ops.py."
    gh = _StatefulReadinessGh(70, "subtract helper", original_body)

    # --- Tick 1: enrich. Picker -> readiness; the real gate enriches the body. ---
    rc1 = tick(config, gh=gh)
    assert rc1 == 0
    rows = [
        json.loads(line)
        for line in config.ticks_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert rows[-1]["action"] == "readiness"
    assert rows[-1]["decision"] == "dispatched"

    # The body was rewritten with the enrichment appended; the issue stayed at
    # factory:accepted the ENTIRE time (no transient label), NOT escalated.
    assert len(gh.body_edits) == 1
    assert gh.body.startswith(original_body)
    assert ENRICHMENT_STRICT_MYPY in gh.body
    assert gh.labels == {"factory:accepted"}
    # Crash-safety: the enrichment path applied NO label op at all (accepted is
    # never removed even transiently), so a mid-enrichment crash self-heals.
    assert gh.label_ops == []

    with State(config.db_path) as state:
        # No label transitions were recorded (the gate applied none).
        assert state.list_label_transitions(70) == []
        # The loop-prevention marker exists; no admit verdict yet.
        assert state.get_readiness_enrichment(70) is not None
        assert state.get_readiness_verdict(70) is None

    # --- Tick 2: re-judge the enriched body -> TRACTABLE -> record admit verdict. ---
    rc2 = tick(config, gh=gh)
    assert rc2 == 0
    rows = [
        json.loads(line)
        for line in config.ticks_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert rows[-1]["action"] == "readiness"
    # No SECOND body edit (already enriched); the re-judge admits.
    assert len(gh.body_edits) == 1
    with State(config.db_path) as state:
        verdict = state.get_readiness_verdict(70)
        assert verdict is not None
        assert verdict["bucket"] == "TRACTABLE"
        expected_hash = spec_hash(spec_text_from_issue(gh.get_issue("target/repo", 70)))
        assert verdict["spec_hash"] == expected_hash

    # --- Picker now routes the admitted issue to implement (convergence done). ---
    with State(config.db_path) as state:
        action = orchestrator._pick_next_action(gh, "target/repo", state)
    assert action is not None
    assert action.kind == "implement"
    assert action.issue_number == 70
