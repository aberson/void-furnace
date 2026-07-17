"""Behavior tests for red_flags.collect_red_flags().

Each substrate surface (GH labels, heartbeat file, systemctl,
journalctl, ticks.jsonl, cost_ledger.jsonl) is exercised independently
in an "absent" state to verify the function never raises and
populates safe defaults.
"""

from __future__ import annotations

import json
import subprocess
import time
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from void_furnace.config import Config
from void_furnace_ui.services import red_flags
from void_furnace_ui.services._gh import GhIssue, GhRunner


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
    """Inject canned issue results without subprocess.run."""

    def __init__(self, issues: tuple[GhIssue, ...]) -> None:
        super().__init__(gh_bin="gh")  # never actually invoked
        self._issues = issues

    def list_issues(self, repo: str) -> tuple[GhIssue, ...]:  # type: ignore[override]
        return self._issues


def _patch_substrate(
    monkeypatch: pytest.MonkeyPatch,
    *,
    systemctl_returncode: int = 0,
    systemctl_stdout: str = "inactive\n",
    journal_returncode: int = 1,
    journal_stdout: str = "",
) -> None:
    """Patch red_flags' subprocess.run to return canned systemctl/journalctl results."""

    def fake_run(args: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        bin_name = args[0]
        if bin_name == "systemctl":
            return subprocess.CompletedProcess(
                args=args, returncode=systemctl_returncode, stdout=systemctl_stdout, stderr=""
            )
        if bin_name == "journalctl":
            return subprocess.CompletedProcess(
                args=args, returncode=journal_returncode, stdout=journal_stdout, stderr=""
            )
        return subprocess.CompletedProcess(args=args, returncode=1, stdout="", stderr="")

    monkeypatch.setattr(red_flags.subprocess, "run", fake_run)


def test_all_surfaces_absent_returns_safe_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No state.db, no ticks.jsonl, no heartbeat, no journal, no systemctl."""

    def fake_run(args: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        # Simulate unavailable binaries with non-zero exit.
        return subprocess.CompletedProcess(args=args, returncode=1, stdout="", stderr="")

    monkeypatch.setattr(red_flags.subprocess, "run", fake_run)

    config = _config(tmp_path)
    gh = _StubGhRunner(())

    flags = red_flags.collect_red_flags(config, gh, today_utc=date(2026, 5, 15))

    assert flags.needs_human_count == 0
    assert flags.paused_count == 0
    assert flags.unkillable_24h_count == 0
    # systemctl returncode=1 with empty stdout -- we treat unrecognized
    # output as "uncheckable" (None), not "definitely inactive" (False).
    # The Health page renders an explicit "uncheckable" indicator when
    # this is None, vs. red dot for False -- a tester sitting on a
    # Windows host needs to distinguish "systemctl missing" from "timer
    # known to be off".
    assert flags.timer_active is None
    assert flags.last_heartbeat_age_s is None
    assert flags.last_heartbeat_payload is None
    assert flags.last_tick_at is None
    assert flags.usd_signal_today == 0.0


def test_gh_label_counts_pick_up_escalation_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_substrate(monkeypatch)
    issues = (
        GhIssue(
            number=10,
            title="needs human",
            labels=("factory:needs-human",),
            created_at="2026-05-13T00:00:00Z",
            updated_at="2026-05-13T00:00:00Z",
        ),
        GhIssue(
            number=11,
            title="paused",
            labels=("factory:paused",),
            created_at="2026-05-13T00:00:00Z",
            updated_at="2026-05-13T00:00:00Z",
        ),
        GhIssue(
            number=12,
            title="both",
            labels=("factory:paused", "factory:needs-human"),
            created_at="2026-05-13T00:00:00Z",
            updated_at="2026-05-13T00:00:00Z",
        ),
        GhIssue(
            number=13,
            title="happy",
            labels=("factory:triaging",),
            created_at="2026-05-13T00:00:00Z",
            updated_at="2026-05-13T00:00:00Z",
        ),
    )
    gh = _StubGhRunner(issues)
    config = _config(tmp_path)

    flags = red_flags.collect_red_flags(config, gh, today_utc=date(2026, 5, 15))

    # Issue 12 counts for BOTH (it has both labels).
    assert flags.needs_human_count == 2
    assert flags.paused_count == 2


def test_heartbeat_file_present_returns_age_and_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_substrate(monkeypatch)
    config = _config(tmp_path)
    config.lock_dir.mkdir(parents=True, exist_ok=True)
    hb_path = config.heartbeat_path
    payload = {"pid": 1234, "tick_start_ts": "2026-05-15T12:00:00+00:00"}
    hb_path.write_text(json.dumps(payload), encoding="utf-8")

    # Set mtime to 60s in the past so age_s is deterministic.
    sixty_s_ago = time.time() - 60
    hb_path.touch()
    import os as _os

    _os.utime(hb_path, (sixty_s_ago, sixty_s_ago))

    gh = _StubGhRunner(())
    flags = red_flags.collect_red_flags(config, gh, today_utc=date(2026, 5, 15))

    assert flags.last_heartbeat_age_s is not None
    assert 55 <= flags.last_heartbeat_age_s <= 65  # ~60s, allow CI drift
    assert flags.last_heartbeat_payload == payload


def test_malformed_heartbeat_returns_none_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_substrate(monkeypatch)
    config = _config(tmp_path)
    config.lock_dir.mkdir(parents=True, exist_ok=True)
    config.heartbeat_path.write_text("not-json{{{", encoding="utf-8")

    flags = red_flags.collect_red_flags(config, _StubGhRunner(()), today_utc=date(2026, 5, 15))

    # Age still computed (file exists), but payload is None.
    assert flags.last_heartbeat_age_s is not None
    assert flags.last_heartbeat_payload is None


def test_systemctl_active_sets_timer_true(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_substrate(monkeypatch, systemctl_stdout="active\n")
    flags = red_flags.collect_red_flags(
        _config(tmp_path), _StubGhRunner(()), today_utc=date(2026, 5, 15)
    )
    assert flags.timer_active is True


def test_systemctl_missing_returns_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """OSError from `systemctl` (binary missing on Windows host) -> timer_active=None."""

    def fake_run(args: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args[0] == "systemctl":
            raise OSError("[Errno 2] No such file or directory: 'systemctl'")
        return subprocess.CompletedProcess(args=args, returncode=1, stdout="", stderr="")

    monkeypatch.setattr(red_flags.subprocess, "run", fake_run)

    flags = red_flags.collect_red_flags(
        _config(tmp_path), _StubGhRunner(()), today_utc=date(2026, 5, 15)
    )

    assert flags.timer_active is None


def test_journal_grep_counts_lines(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    journal_stdout = (
        "2026-05-14 SubprocessUnkillable: coder timed out\n"
        "2026-05-14 SubprocessUnkillable: validator timed out\n"
        "2026-05-15 SubprocessUnkillable: triage timed out\n"
    )
    _patch_substrate(
        monkeypatch,
        journal_returncode=0,
        journal_stdout=journal_stdout,
    )
    flags = red_flags.collect_red_flags(
        _config(tmp_path), _StubGhRunner(()), today_utc=date(2026, 5, 15)
    )
    assert flags.unkillable_24h_count == 3


def test_last_tick_at_reads_most_recent_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_substrate(monkeypatch)
    config = _config(tmp_path)
    config.telemetry_dir.mkdir(parents=True, exist_ok=True)
    config.ticks_path.write_text(
        json.dumps({"ts": "2026-05-13T10:00:00+00:00", "action": "x", "decision": "y"})
        + "\n"
        + json.dumps({"ts": "2026-05-15T12:00:00+00:00", "action": "z", "decision": "ok"})
        + "\n",
        encoding="utf-8",
    )
    flags = red_flags.collect_red_flags(config, _StubGhRunner(()), today_utc=date(2026, 5, 15))
    assert flags.last_tick_at == "2026-05-15T12:00:00+00:00"


def test_usd_signal_today_sums_only_today(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_substrate(monkeypatch)
    config = _config(tmp_path)
    config.telemetry_dir.mkdir(parents=True, exist_ok=True)
    rows = [
        {"ts": "2026-05-14T12:00:00+00:00", "usd_signal": 9.99},  # not today
        {"ts": "2026-05-15T01:00:00+00:00", "usd_signal": 1.25},  # today
        {"ts": "2026-05-15T08:00:00+00:00", "usd_signal": 0.75},  # today
        {"ts": "garbage", "usd_signal": 100.0},  # skipped
        {"ts": "2026-05-15T09:00:00+00:00", "usd_signal": "not-a-float"},  # skipped
    ]
    config.cost_ledger_path.write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n",
        encoding="utf-8",
    )
    flags = red_flags.collect_red_flags(config, _StubGhRunner(()), today_utc=date(2026, 5, 15))
    assert flags.usd_signal_today == pytest.approx(2.0)


def test_malformed_ticks_lines_are_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_substrate(monkeypatch)
    config = _config(tmp_path)
    config.telemetry_dir.mkdir(parents=True, exist_ok=True)
    config.ticks_path.write_text(
        "not json\n"
        + json.dumps({"ts": "2026-05-15T12:00:00+00:00", "action": "tick", "decision": "ok"})
        + "\n"
        + "{not closed\n",
        encoding="utf-8",
    )
    flags = red_flags.collect_red_flags(config, _StubGhRunner(()), today_utc=date(2026, 5, 15))
    assert flags.last_tick_at == "2026-05-15T12:00:00+00:00"
