"""Integration tests for the Health page Pause / Resume card.

**Test-framework choice:** these tests use
``streamlit.testing.v1.AppTest`` (in-process Streamlit headless test
harness) instead of full Playwright + browser. Rationale:

1. Playwright is not currently a project dev dependency; adding
   chromium + the browser-launch dance for two test files is
   disproportionate when AppTest can assert the same observable
   contracts (widget visibility, button-disabled state, error / success
   message rendering, JSONL row appended).
2. AppTest runs in the same process as the test, so ``monkeypatch`` of
   ``subprocess.run`` + ``shutil.which`` (the same boundary the
   ``test_operator_actions.py`` unit suite uses) bypasses the real
   ``sudo`` / ``systemctl`` binaries cleanly. No PATH manipulation, no
   shell-stub scripts, no Windows / Linux portability issues.
3. The plan §10 "tests through the production caller" requirement is
   satisfied: ``AppTest.run()`` executes the actual page-module
   ``main()`` so the wiring from button click -> ``operator_actions``
   service -> ``OperatorOverridesLedger.record_pause`` is exercised
   end-to-end.

Coverage:

* ``test_pause_button_appears_when_factory_running`` — when
  ``is_factory_paused`` returns ``False``, the page renders the pause
  text_area + pause button (and NOT the resume widgets).
* ``test_pause_button_disabled_until_reason`` — confirms the disabled
  state flips with whitespace content.
* ``test_pause_button_writes_ledger_and_invokes_systemctl`` — happy
  path: fill reason, click button, assert subprocess args include
  ``disable``, JSONL row appended with ``action=pause`` + reason.
* ``test_resume_button_writes_ledger_and_invokes_systemctl`` — same
  shape for resume.
* ``test_pause_button_surfaces_error_on_subprocess_failure`` — exit-
  nonzero subprocess returns surface a ``st.error`` call AND no JSONL
  row.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("streamlit")

from streamlit.testing.v1 import AppTest  # noqa: E402

from void_furnace_ui.services import operator_actions  # noqa: E402

_HEALTH_PAGE = (
    Path(__file__).resolve().parent.parent.parent
    / "src"
    / "void_furnace_ui"
    / "pages"
    / "2_Health.py"
)


@dataclass
class _FakeRun:
    returncode: int
    stdout: str = ""
    stderr: str = ""


def _install_state_dirs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point VF_* env vars at ``tmp_path`` subdirs and return ``state_dir``.

    The Health page's ``Config.from_env()`` reads these. Subdir layout
    matches ``Config`` defaults; lock_dir is created so the
    heartbeat_path probe doesn't crash.
    """
    state_dir = tmp_path / "state"
    runs_dir = tmp_path / "runs"
    telemetry_dir = tmp_path / "telemetry"
    lock_dir = tmp_path / "lock"
    for d in (state_dir, runs_dir, telemetry_dir, lock_dir):
        d.mkdir()
    monkeypatch.setenv("VF_STATE_DIR", str(state_dir))
    monkeypatch.setenv("VF_RUNS_DIR", str(runs_dir))
    monkeypatch.setenv("VF_TELEMETRY_DIR", str(telemetry_dir))
    monkeypatch.setenv("VF_LOCK_DIR", str(lock_dir))
    monkeypatch.setenv("VF_TARGET_REPO", "aberson/void_furnace_calc")
    return state_dir


def _install_systemctl_mocks(
    monkeypatch: pytest.MonkeyPatch,
    *,
    is_active_returncode: int,
    action_returncode: int = 0,
    action_stderr: str = "",
) -> list[list[str]]:
    """Patch ``operator_actions.subprocess.run`` + ``shutil.which`` so the
    page renders deterministically and any clicked button hits a fake
    systemctl.

    ``is_active_returncode`` controls ``is_factory_paused`` (0 -> not
    paused -> page renders the Pause widgets; non-zero -> paused -> page
    renders the Resume widgets).

    ``action_returncode`` controls the disable/enable subprocess result
    fired on the button click.

    Returns the args-list capture so callers can assert on what got
    invoked.
    """
    calls: list[list[str]] = []
    state = {"is_active_call_seen": False}

    def fake_run(args: list[str], **kwargs: Any) -> _FakeRun:
        calls.append(list(args))
        # First call on page-render is ``is-active``; subsequent
        # call (on button click) is ``disable`` or ``enable``.
        if "is-active" in args:
            state["is_active_call_seen"] = True
            return _FakeRun(returncode=is_active_returncode)
        return _FakeRun(returncode=action_returncode, stderr=action_stderr)

    monkeypatch.setattr(operator_actions.subprocess, "run", fake_run)
    monkeypatch.setattr(
        operator_actions.shutil,
        "which",
        lambda _bin: f"/usr/bin/{Path(_bin).name}",
    )
    return calls


def _read_ledger_rows(state_dir: Path) -> list[dict[str, Any]]:
    """Read the canonical operator_overrides.jsonl as parsed dicts."""
    path = state_dir / "operator_overrides.jsonl"
    if not path.exists():
        return []
    return [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


# ----------------------------------------------------------------------
# Tests
# ----------------------------------------------------------------------


def test_pause_button_appears_when_factory_running(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """is-active returns 0 -> page renders pause_btn + pause_reason."""
    _install_state_dirs(monkeypatch, tmp_path)
    _install_systemctl_mocks(monkeypatch, is_active_returncode=0)

    at = AppTest.from_file(str(_HEALTH_PAGE), default_timeout=10)
    at.run()

    button_keys = [b.key for b in at.button]
    text_area_keys = [t.key for t in at.text_area]
    # Pause widgets are present, resume widgets are NOT.
    assert "pause_btn" in button_keys
    assert "pause_reason" in text_area_keys
    assert "resume_btn" not in button_keys
    assert "resume_reason" not in text_area_keys


def test_resume_button_appears_when_factory_paused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """is-active returns non-zero -> page renders resume_btn + resume_reason.

    Inverse of the previous test. Together they pin the if/else branch
    in ``_render_pause_resume_card`` to the systemctl boolean.
    """
    _install_state_dirs(monkeypatch, tmp_path)
    _install_systemctl_mocks(monkeypatch, is_active_returncode=1)

    at = AppTest.from_file(str(_HEALTH_PAGE), default_timeout=10)
    at.run()

    button_keys = [b.key for b in at.button]
    text_area_keys = [t.key for t in at.text_area]
    assert "resume_btn" in button_keys
    assert "resume_reason" in text_area_keys
    assert "pause_btn" not in button_keys
    assert "pause_reason" not in text_area_keys


def test_pause_button_disabled_until_reason_present(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Empty / whitespace reason -> pause_btn.disabled True.

    Mirrors the server-side ``validate_reason`` whitespace-bypass
    mitigation (plan §9 risks row 3). The UI disable is cosmetic; the
    server side is the real gate but the UI matters for the operator's
    perception of "did I forget to type a reason?".
    """
    _install_state_dirs(monkeypatch, tmp_path)
    _install_systemctl_mocks(monkeypatch, is_active_returncode=0)

    at = AppTest.from_file(str(_HEALTH_PAGE), default_timeout=10)
    at.run()

    btn = at.button(key="pause_btn")
    # Empty reason -> disabled.
    assert btn.disabled is True

    # Whitespace-only reason -> still disabled.
    at.text_area(key="pause_reason").set_value("   \n\t  ")
    at.run()
    assert at.button(key="pause_btn").disabled is True

    # Non-empty reason -> enabled.
    at.text_area(key="pause_reason").set_value("manual pause for retro")
    at.run()
    assert at.button(key="pause_btn").disabled is False


def test_pause_button_writes_ledger_and_invokes_systemctl(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Happy-path click: pause button fires sudo systemctl disable + JSONL row.

    Asserts:
      1. ``sudo -n /bin/systemctl disable --now void_furnace.timer`` was
         invoked (KDD-13 list-shape args).
      2. JSONL ledger has one row with action="pause" + matching reason.
      3. A ``st.success`` element rendered in the result (operator UX).

    The page also fires subprocess.run for ``gh``, ``journalctl``, and
    plain ``systemctl is-active`` outside of ``operator_actions``; the
    fake captures every subprocess.run system-wide (since the patch is
    on the shared ``subprocess`` module). The ``disable``/``enable``
    filter below isolates the operator-action call.
    """
    state_dir = _install_state_dirs(monkeypatch, tmp_path)
    calls = _install_systemctl_mocks(monkeypatch, is_active_returncode=0)

    at = AppTest.from_file(str(_HEALTH_PAGE), default_timeout=10)
    at.run()

    at.text_area(key="pause_reason").set_value("retro pause")
    at.button(key="pause_btn").click()
    at.run()

    # Filter to the operator-action systemctl invocations (skip gh /
    # journalctl / systemctl-is-active that other UI services emit).
    action_calls = [
        c
        for c in calls
        if len(c) >= 4 and c[0] == "sudo" and "--now" in c and c[3] in {"disable", "enable"}
    ]
    assert len(action_calls) == 1
    args = action_calls[0]
    assert args[0] == "sudo"
    assert args[1] == "-n"
    assert args[2] == "/bin/systemctl"
    assert args[3] == "disable"
    assert args[4] == "--now"
    assert args[5] == "void_furnace.timer"
    # KDD-13: list-shape, no shell interpolation.
    assert isinstance(args, list)

    # JSONL ledger appended with the expected row.
    rows = _read_ledger_rows(state_dir)
    assert len(rows) == 1
    row = rows[0]
    assert row["action"] == "pause"
    assert row["reason"] == "retro pause"
    assert row["operator"] == "operator"
    # Pause rows omit issue_number/repo/prev_label.
    assert "issue_number" not in row
    assert "repo" not in row

    # st.success rendered.
    success_texts = [e.value for e in at.success]
    assert any("Paused factory.timer" in t for t in success_texts), success_texts


def test_resume_button_writes_ledger_and_invokes_systemctl(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Resume happy-path: enable invocation + ledger row + success."""
    state_dir = _install_state_dirs(monkeypatch, tmp_path)
    calls = _install_systemctl_mocks(monkeypatch, is_active_returncode=1)

    at = AppTest.from_file(str(_HEALTH_PAGE), default_timeout=10)
    at.run()

    at.text_area(key="resume_reason").set_value("ready to roll")
    at.button(key="resume_btn").click()
    at.run()

    action_calls = [
        c
        for c in calls
        if len(c) >= 4 and c[0] == "sudo" and "--now" in c and c[3] in {"disable", "enable"}
    ]
    assert len(action_calls) == 1
    assert action_calls[0][3] == "enable"

    rows = _read_ledger_rows(state_dir)
    assert len(rows) == 1
    assert rows[0]["action"] == "resume"
    assert rows[0]["reason"] == "ready to roll"

    success_texts = [e.value for e in at.success]
    assert any("Resumed factory.timer" in t for t in success_texts), success_texts


def test_pause_button_surfaces_error_on_subprocess_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """systemctl disable exit 1 -> st.error rendered, no JSONL row.

    Per plan §B2's contract: the ledger append happens AFTER the
    subprocess succeeds. A non-zero exit raises ``PauseError`` before
    the ``record_pause`` call, so no audit row should land.

    Implementation note: the fake dispatches on the systemctl verb
    (``is-active`` vs ``disable``) rather than a call counter. The
    AppTest page may rerun ``is-active`` arbitrarily many times across
    ``at.run()`` invocations, so verb-based dispatch is the only way to
    keep the action-call assertion deterministic.
    """
    state_dir = _install_state_dirs(monkeypatch, tmp_path)

    def fake_run(args: list[str], **_kw: Any) -> _FakeRun:
        if "is-active" in args:
            return _FakeRun(returncode=0)
        # Any disable/enable call: fail.
        return _FakeRun(returncode=1, stderr="sudo: a password is required\n")

    monkeypatch.setattr(operator_actions.subprocess, "run", fake_run)
    monkeypatch.setattr(
        operator_actions.shutil,
        "which",
        lambda _bin: f"/usr/bin/{Path(_bin).name}",
    )

    at = AppTest.from_file(str(_HEALTH_PAGE), default_timeout=10)
    at.run()
    at.text_area(key="pause_reason").set_value("attempt pause")
    at.button(key="pause_btn").click()
    at.run()

    # No JSONL row written.
    assert _read_ledger_rows(state_dir) == []

    # Surfaced via st.error.
    error_texts = [e.value for e in at.error]
    assert any("Pause failed" in t for t in error_texts), error_texts


def test_pause_button_handles_subprocess_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Subprocess TimeoutExpired -> st.error rendered, no JSONL row.

    Plan §9 risks row 4 doesn't cover this exact path (it's about
    Playwright autorefresh races), but the timeout handling in
    ``pause_factory`` is part of B2's contract -- exercising it from
    the UI side via AppTest pins the wiring.
    """
    state_dir = _install_state_dirs(monkeypatch, tmp_path)

    def fake_run(args: list[str], **kwargs: Any) -> _FakeRun:
        if "is-active" in args:
            return _FakeRun(returncode=0)
        raise subprocess.TimeoutExpired(cmd=args, timeout=kwargs.get("timeout", 10))

    monkeypatch.setattr(operator_actions.subprocess, "run", fake_run)
    monkeypatch.setattr(
        operator_actions.shutil,
        "which",
        lambda _bin: f"/usr/bin/{Path(_bin).name}",
    )

    at = AppTest.from_file(str(_HEALTH_PAGE), default_timeout=10)
    at.run()
    at.text_area(key="pause_reason").set_value("test timeout")
    at.button(key="pause_btn").click()
    at.run()

    assert _read_ledger_rows(state_dir) == []
    error_texts = [e.value for e in at.error]
    assert any("timed out" in t for t in error_texts), error_texts
