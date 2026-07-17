"""Behavior tests for operator_actions.escalate_issue / pause_factory
/ resume_factory / is_factory_paused.

Pattern: monkeypatch ``subprocess.run`` and ``shutil.which`` at the
module boundary, capture the args lists, assert order and content. We
do NOT spawn real shell stubs (``fake_gh.sh`` / ``fake_sudo.sh``)
because:

* Monkeypatch + capture is the canonical pattern in this repo's UI
  service tests. Shell stubs add OS-portability pain on Windows for
  zero correctness gain over the monkeypatch.
* The KDD-13 invariant under test is "``args=[...]`` shape, ``shell=False``",
  which the monkeypatch captures directly.

Covers 25 distinct test ids per build-step B2 Done-when.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from void_furnace import github
from void_furnace.operator_overrides import OperatorOverridesLedger
from void_furnace_ui.services import operator_actions
from void_furnace_ui.services.operator_actions import (
    EscalateError,
    EscalateResult,
    GhUnavailable,
    InvalidLabelTransitionError,
    PauseError,
    PauseResult,
    ResumeError,
    ResumeResult,
    SystemctlUnavailable,
    escalate_issue,
    is_factory_paused,
    pause_factory,
    resume_factory,
)

# ----------------------------------------------------------------------
# Shared fakes
# ----------------------------------------------------------------------


@dataclass
class _FakeRun:
    """Stand-in for ``subprocess.CompletedProcess``."""

    returncode: int
    stdout: str = ""
    stderr: str = ""


def _make_ledger(tmp_path: Path) -> OperatorOverridesLedger:
    """Construct an OperatorOverridesLedger pointing at a real JSONL
    inside ``tmp_path``. The ledger validates on append, so we exercise
    the real validator end-to-end."""
    return OperatorOverridesLedger(tmp_path / "operator_overrides.jsonl")


def _read_ledger_rows(tmp_path: Path) -> list[dict[str, Any]]:
    """Read the ledger JSONL and parse each line into a dict.

    Replaces the substring-grep pattern (`'"action": "escalate"' in row`)
    with structured-field assertions in the call sites.
    """
    text = (tmp_path / "operator_overrides.jsonl").read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


# ----------------------------------------------------------------------
# escalate_issue
# ----------------------------------------------------------------------


def _install_fake_gh(
    monkeypatch: pytest.MonkeyPatch,
    *,
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
    timeout: bool = False,
) -> list[list[str]]:
    """Patch ``github._gh`` so the three escalate calls don't reach the
    real ``gh`` binary. Returns a list-of-arg-lists capture so tests
    can assert order + content of the three calls.

    The third call (``github.comment``) puts the markdown body as the
    last positional arg (``"--body"``, ``<body>``), so the body is
    recoverable from ``captured[2][-1]`` without a separate hook.
    """
    captured: list[list[str]] = []

    def fake_gh(args: list[str], cwd: Any = None, timeout_s: int = 30) -> str:
        captured.append(list(args))
        if timeout:
            raise subprocess.TimeoutExpired(cmd=["gh", *args], timeout=timeout_s)
        if returncode != 0:
            raise github.GhError(["gh", *args], returncode, stderr)
        return stdout

    monkeypatch.setattr(github, "_gh", fake_gh)
    monkeypatch.setattr(operator_actions.shutil, "which", lambda _bin: "/usr/bin/gh")
    return captured


@pytest.mark.parametrize(
    "current_label",
    ["factory:triaging", "factory:in-progress", "factory:coding"],
)
def test_escalate_issue_happy_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    current_label: str,
) -> None:
    """Exit 0 on all three gh calls + ledger row written + result populated.

    Parametrized over the 3 non-terminal ``factory:*`` labels — the
    contract is "any non-terminal factory:* label is escalatable",
    not "only triaging is escalatable".
    """
    reason = "needs human eyes on the spec"
    calls = _install_fake_gh(monkeypatch, returncode=0)
    ledger = _make_ledger(tmp_path)

    result = escalate_issue(
        repo="aberson/void_furnace_calc",
        issue_number=42,
        current_label=current_label,
        reason=reason,
        ledger=ledger,
    )

    assert isinstance(result, EscalateResult)
    assert result.issue_number == 42
    assert result.repo == "aberson/void_furnace_calc"
    assert result.prev_label == current_label
    assert result.new_label == "factory:needs-human"
    assert result.comment_url is None
    assert isinstance(result.ledger_row_ulid, str) and result.ledger_row_ulid

    # Three calls in order: add-label, remove-label, comment.
    assert len(calls) == 3
    assert calls[0][0] == "issue" and "--add-label" in calls[0]
    assert "factory:needs-human" in calls[0]
    assert calls[1][0] == "issue" and "--remove-label" in calls[1]
    assert current_label in calls[1]
    assert calls[2][0] == "issue" and calls[2][1] == "comment"
    # KDD-13: every call uses args=[...] list (we captured a list).
    for call in calls:
        assert isinstance(call, list)

    # Comment body content: reason verbatim + "Operator override" marker.
    # github.comment(...) sends ["issue", "comment", N, "--repo", R, "--body", BODY],
    # so the comment body is the last arg of the third gh call.
    body = calls[2][-1]
    assert reason in body
    assert "Operator override" in body

    # Ledger has exactly one row, with structured fields matching call args.
    rows = _read_ledger_rows(tmp_path)
    assert len(rows) == 1
    row = rows[0]
    assert row["action"] == "escalate"
    assert row["reason"] == reason
    assert row["issue_number"] == 42
    assert row["repo"] == "aberson/void_furnace_calc"
    assert row["prev_label"] == current_label
    assert row["operator"] == "operator"


@pytest.mark.parametrize(
    "terminal_label",
    ["factory:needs-human", "factory:approved", "factory:closed"],
)
def test_escalate_issue_rejects_terminal_labels(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    terminal_label: str,
) -> None:
    """current_label in terminal-set -> InvalidLabelTransitionError BEFORE
    any subprocess.run call. Asserts capture list is empty."""
    calls = _install_fake_gh(monkeypatch, returncode=0)
    ledger = _make_ledger(tmp_path)

    with pytest.raises(InvalidLabelTransitionError):
        escalate_issue(
            repo="x/y",
            issue_number=1,
            current_label=terminal_label,
            reason="any reason",
            ledger=ledger,
        )

    assert calls == []
    # Ledger file should not even exist (no append happened).
    assert not (tmp_path / "operator_overrides.jsonl").exists()


@pytest.mark.parametrize("empty_label", ["", " ", "\t", "\n  "])
def test_escalate_issue_rejects_empty_current_label(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    empty_label: str,
) -> None:
    """Empty / whitespace ``current_label`` -> InvalidLabelTransitionError
    BEFORE any subprocess call.

    Defense-in-depth: the Flow page's ``_render_operator_overrides``
    treats an unlabeled issue as "no actions available" and never
    reaches this path, but a future caller bypassing the page-side
    guard would otherwise crash mid-way through the three-call gh
    sequence (``add_label`` succeeds → ``remove_label(repo, n, "")``
    fails → comment + ledger never fire) leaving the issue with the
    ``factory:needs-human`` label added but no audit row.
    """
    calls = _install_fake_gh(monkeypatch, returncode=0)
    ledger = _make_ledger(tmp_path)

    with pytest.raises(InvalidLabelTransitionError):
        escalate_issue(
            repo="x/y",
            issue_number=1,
            current_label=empty_label,
            reason="r",
            ledger=ledger,
        )

    # No gh call fired -- the guard short-circuits before any GitHub state changes.
    assert calls == []
    # Ledger file should not even exist (no append happened).
    assert not (tmp_path / "operator_overrides.jsonl").exists()


def test_escalate_issue_propagates_gh_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """github.add_label exit 1 -> EscalateError."""
    _install_fake_gh(monkeypatch, returncode=1, stderr="HTTP 422")
    ledger = _make_ledger(tmp_path)

    with pytest.raises(EscalateError) as exc_info:
        escalate_issue(
            repo="x/y",
            issue_number=1,
            current_label="factory:triaging",
            reason="r",
            ledger=ledger,
        )

    assert "add-label failed" in str(exc_info.value)


def test_escalate_issue_handles_gh_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """github._gh raising raw TimeoutExpired -> EscalateError.

    ``escalate_issue`` explicitly catches ``subprocess.TimeoutExpired``
    around each ``github.*`` helper call so the UI surfaces a clean
    ``EscalateError`` rather than a raw subprocess exception.
    """
    _install_fake_gh(monkeypatch, timeout=True)
    ledger = _make_ledger(tmp_path)

    with pytest.raises(EscalateError) as exc_info:
        escalate_issue(
            repo="x/y",
            issue_number=1,
            current_label="factory:triaging",
            reason="r",
            ledger=ledger,
        )

    assert "timed out" in str(exc_info.value)


def test_escalate_issue_handles_ledger_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ledger record_escalation raises OSError -> EscalateError with the
    'ledger append failed AFTER github state change' marker."""
    _install_fake_gh(monkeypatch, returncode=0)
    ledger = _make_ledger(tmp_path)

    def boom(**_kwargs: Any) -> Any:
        raise OSError("disk full")

    monkeypatch.setattr(ledger, "record_escalation", boom)

    with pytest.raises(EscalateError) as exc_info:
        escalate_issue(
            repo="x/y",
            issue_number=1,
            current_label="factory:triaging",
            reason="r",
            ledger=ledger,
        )

    assert "ledger append failed AFTER github state change" in str(exc_info.value)


@pytest.mark.parametrize("bad_reason", ["", "   ", "\t\n"])
def test_escalate_issue_rejects_empty_reason(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_reason: str,
) -> None:
    """Empty / whitespace reason -> ValueError BEFORE any subprocess
    call (whitespace-bypass mitigation per plan §9)."""
    calls = _install_fake_gh(monkeypatch, returncode=0)
    ledger = _make_ledger(tmp_path)

    with pytest.raises(ValueError):
        escalate_issue(
            repo="x/y",
            issue_number=1,
            current_label="factory:triaging",
            reason=bad_reason,
            ledger=ledger,
        )

    # No GitHub state changed.
    assert calls == []


def test_escalate_issue_gh_unavailable_raised_before_subprocess(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """shutil.which returns None -> GhUnavailable, github._gh never called."""
    captured: list[list[str]] = []

    def fake_gh(args: list[str], **_kw: Any) -> str:  # pragma: no cover -- must not run
        captured.append(list(args))
        raise AssertionError("github._gh must not be called when gh is unavailable")

    monkeypatch.setattr(github, "_gh", fake_gh)
    monkeypatch.setattr(operator_actions.shutil, "which", lambda _bin: None)
    ledger = _make_ledger(tmp_path)

    with pytest.raises(GhUnavailable):
        escalate_issue(
            repo="x/y",
            issue_number=1,
            current_label="factory:triaging",
            reason="r",
            ledger=ledger,
        )

    assert captured == []


# ----------------------------------------------------------------------
# pause_factory / resume_factory
# ----------------------------------------------------------------------


def _install_fake_subprocess_for_systemctl(
    monkeypatch: pytest.MonkeyPatch,
    *,
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
    timeout: bool = False,
) -> list[list[str]]:
    """Patch operator_actions.subprocess.run and shutil.which so the
    systemctl-flavored calls don't reach the real binaries. Returns
    args-list capture."""
    calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: Any) -> _FakeRun:
        calls.append(list(args))
        if timeout:
            raise subprocess.TimeoutExpired(cmd=args, timeout=kwargs.get("timeout", 10))
        return _FakeRun(returncode=returncode, stdout=stdout, stderr=stderr)

    monkeypatch.setattr(operator_actions.subprocess, "run", fake_run)
    monkeypatch.setattr(
        operator_actions.shutil,
        "which",
        lambda _bin: f"/usr/bin/{Path(_bin).name}",
    )
    return calls


def test_pause_factory_happy_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reason = "manual pause for retro"
    calls = _install_fake_subprocess_for_systemctl(monkeypatch, returncode=0)
    ledger = _make_ledger(tmp_path)

    result = pause_factory(reason=reason, ledger=ledger)

    assert isinstance(result, PauseResult)
    assert result.systemctl_action == "disable"
    assert isinstance(result.ledger_row_ulid, str) and result.ledger_row_ulid

    assert len(calls) == 1
    args = calls[0]
    # KDD-13: list-shape, no shell interpolation.
    assert isinstance(args, list)
    # ['sudo', '-n', '/bin/systemctl', 'disable', '--now', 'void_furnace.timer']
    assert args[0] == "sudo"
    assert args[1] == "-n"
    assert args[2] == "/bin/systemctl"
    assert args[3] == "disable"
    assert args[4] == "--now"
    assert args[5] == "void_furnace.timer"

    rows = _read_ledger_rows(tmp_path)
    assert len(rows) == 1
    row = rows[0]
    assert row["action"] == "pause"
    assert row["reason"] == reason
    assert row["operator"] == "operator"
    # Pause rows omit issue_number / repo / prev_label.
    assert "issue_number" not in row
    assert "repo" not in row
    assert "prev_label" not in row


def test_pause_factory_propagates_systemctl_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fake_subprocess_for_systemctl(
        monkeypatch,
        returncode=1,
        stderr="sudo: a password is required\n",
    )
    ledger = _make_ledger(tmp_path)

    with pytest.raises(PauseError) as exc_info:
        pause_factory(reason="r", ledger=ledger)

    assert "exit 1" in str(exc_info.value)
    assert "password is required" in str(exc_info.value)
    # Ledger file should not exist (no append on failure).
    assert not (tmp_path / "operator_overrides.jsonl").exists()


def test_pause_factory_handles_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_subprocess_for_systemctl(monkeypatch, timeout=True)
    ledger = _make_ledger(tmp_path)

    with pytest.raises(PauseError) as exc_info:
        pause_factory(reason="r", ledger=ledger, timeout_s=1)

    assert "timed out" in str(exc_info.value)


def test_pause_factory_rejects_empty_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Empty reason -> ValueError BEFORE subprocess.run."""
    calls = _install_fake_subprocess_for_systemctl(monkeypatch, returncode=0)
    ledger = _make_ledger(tmp_path)

    with pytest.raises(ValueError):
        pause_factory(reason="   ", ledger=ledger)

    assert calls == []


def test_pause_factory_sudo_unavailable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """shutil.which(sudo) -> None -> SystemctlUnavailable."""

    def fake_run(*_a: Any, **_kw: Any) -> Any:  # pragma: no cover
        raise AssertionError("subprocess.run must not be called when sudo is unavailable")

    monkeypatch.setattr(operator_actions.subprocess, "run", fake_run)
    monkeypatch.setattr(operator_actions.shutil, "which", lambda _bin: None)
    ledger = _make_ledger(tmp_path)

    with pytest.raises(SystemctlUnavailable):
        pause_factory(reason="r", ledger=ledger)


def test_resume_factory_happy_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reason = "resume after retro"
    calls = _install_fake_subprocess_for_systemctl(monkeypatch, returncode=0)
    ledger = _make_ledger(tmp_path)

    result = resume_factory(reason=reason, ledger=ledger)

    assert isinstance(result, ResumeResult)
    assert result.systemctl_action == "enable"
    assert isinstance(result.ledger_row_ulid, str) and result.ledger_row_ulid
    assert len(calls) == 1
    assert calls[0][3] == "enable"

    rows = _read_ledger_rows(tmp_path)
    assert len(rows) == 1
    row = rows[0]
    assert row["action"] == "resume"
    assert row["reason"] == reason
    assert row["operator"] == "operator"
    # Resume rows omit issue_number / repo / prev_label.
    assert "issue_number" not in row
    assert "repo" not in row
    assert "prev_label" not in row


def test_resume_factory_propagates_systemctl_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fake_subprocess_for_systemctl(
        monkeypatch,
        returncode=1,
        stderr="Failed to enable unit\n",
    )
    ledger = _make_ledger(tmp_path)

    with pytest.raises(ResumeError):
        resume_factory(reason="r", ledger=ledger)


# ----------------------------------------------------------------------
# is_factory_paused
# ----------------------------------------------------------------------


def test_is_factory_paused_returns_true_when_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """systemctl is-active exit non-zero (inactive) -> True (paused)."""
    _install_fake_subprocess_for_systemctl(
        monkeypatch,
        returncode=3,
        stdout="inactive\n",
    )

    assert is_factory_paused() is True


def test_is_factory_paused_returns_false_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """systemctl is-active exit 0 (active) -> False (NOT paused)."""
    _install_fake_subprocess_for_systemctl(
        monkeypatch,
        returncode=0,
        stdout="active\n",
    )

    assert is_factory_paused() is False


@pytest.mark.parametrize("failure_mode", ["filenotfound", "timeout", "no_binary"])
def test_is_factory_paused_assumes_paused_on_any_failure(
    monkeypatch: pytest.MonkeyPatch,
    failure_mode: str,
) -> None:
    """Any subprocess failure mode -> True (assume paused).

    Folds three previous one-assertion tests into one parametrized
    contract test. Documented direction: fail-safe-for-banner is
    'assume paused' — covers binary-missing (FileNotFoundError),
    timeout (subprocess.TimeoutExpired), and which()-returns-None.
    """
    if failure_mode == "filenotfound":

        def fake_run(*_a: Any, **_kw: Any) -> Any:
            raise FileNotFoundError("sudo")

        monkeypatch.setattr(operator_actions.subprocess, "run", fake_run)
        monkeypatch.setattr(
            operator_actions.shutil,
            "which",
            lambda _bin: f"/usr/bin/{Path(_bin).name}",
        )
    elif failure_mode == "timeout":
        _install_fake_subprocess_for_systemctl(monkeypatch, timeout=True)
    elif failure_mode == "no_binary":

        def fake_run_unreachable(*_a: Any, **_kw: Any) -> Any:  # pragma: no cover
            raise AssertionError("subprocess.run must not be called when binaries are missing")

        monkeypatch.setattr(operator_actions.subprocess, "run", fake_run_unreachable)
        monkeypatch.setattr(operator_actions.shutil, "which", lambda _bin: None)
    else:  # pragma: no cover -- guarded by parametrize
        raise AssertionError(f"unknown failure_mode: {failure_mode}")

    assert is_factory_paused() is True
