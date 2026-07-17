"""Integration tests for the Flow page operator-overrides escalate button.

**Test-framework choice** (also documented in
``test_health_pause_resume.py``): ``streamlit.testing.v1.AppTest``
in-process harness rather than Playwright + browser. AppTest is the
Streamlit-recommended test surface, lower-friction than spinning a
real port + chromium, and adequate for the contract under test:
button visibility, disabled state, widget keys, ledger writes, and
``st.success`` / ``st.error`` / ``st.warning`` rendering.

**Why ``AppTest.from_string`` instead of ``from_file``:** the Flow
page's ``_render_detail_view`` is gated on
``st.session_state["flow_selected_issue"]``, which is itself wired
through a real ``st.dataframe`` row-selection event. AppTest cannot
synthesize a dataframe row click programmatically (the
``on_select="rerun"`` callback only fires on actual user input via the
browser). The test harness below imports the Flow page MODULE (via
``importlib.util.spec_from_file_location`` -- the same shape
``test_flow_detail.py`` uses) and calls
``_render_operator_overrides`` directly against a synthetic
:class:`IssueStage`. Post-collapse the Flow surface lives in
``src/void_furnace_ui/app.py`` (it IS the landing page). This still
exercises the full button-click → ``operator_actions.escalate_issue``
→ ``OperatorOverridesLedger.record_escalation`` → ``st.success`` chain
through the production caller path; it just skips the dataframe-
selection plumbing that AppTest can't drive.

Coverage:

* ``test_escalate_widgets_appear_for_in_progress_issue`` — non-terminal
  label renders the reason text_area + escalate button.
* ``test_escalate_widgets_hidden_for_terminal_label`` — terminal label
  renders neither (instead a one-line italic message).
* ``test_escalate_button_disabled_until_reason_present`` — disabled
  flips with reason content.
* ``test_escalate_button_writes_ledger_and_invokes_gh`` — happy path:
  three gh calls + JSONL row + success message.
* ``test_escalate_button_surfaces_warning_on_invalid_label_transition`` —
  ``InvalidLabelTransitionError`` from the service surfaces as
  ``st.warning``, not ``st.error`` (it's a "concurrent operator beat
  you" case per the brief).
* ``test_escalate_button_surfaces_error_on_gh_failure`` — ``EscalateError``
  → ``st.error`` and no JSONL row.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("streamlit")

from streamlit.testing.v1 import AppTest  # noqa: E402

from void_furnace import github  # noqa: E402
from void_furnace_ui.services import operator_actions  # noqa: E402

# ----------------------------------------------------------------------
# Harness: build a Streamlit script string that exercises only
# `_render_operator_overrides` against a synthetic IssueStage.
# ----------------------------------------------------------------------


def _build_harness_script(stage_label: str = "factory:in-progress") -> str:
    """Return a Streamlit script that imports app.py + calls
    ``_render_operator_overrides`` on a single fake stage.

    Parametrized by ``stage_label`` so terminal-vs-non-terminal tests
    can share the harness.
    """
    repo_root = Path(__file__).resolve().parent.parent.parent
    flow_path = repo_root / "src" / "void_furnace_ui" / "app.py"
    # Forward-slash the path so the f-string doesn't need to deal with
    # Windows backslashes (which would need doubling inside the inline
    # Python string literal).
    flow_path_str = str(flow_path).replace("\\", "/")
    return f"""
import importlib.util
from pathlib import Path
from void_furnace.config import Config
from void_furnace.operator_overrides import OperatorOverridesLedger
from void_furnace_ui.services import flow_state
from void_furnace.labels import LabelGroup

# Stub collect_issue_stages + collect_recent_completions BEFORE the
# module loads so its top-level main() call -- which fires on
# exec_module -- doesn't try to reach state.db or gh.
flow_state.collect_issue_stages = lambda *a, **k: ()
flow_state.collect_recent_completions = lambda *a, **k: ()

flow_path = Path(r"{flow_path_str}")
spec = importlib.util.spec_from_file_location("flow_under_test", flow_path)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

config = Config.from_env()
ledger = OperatorOverridesLedger(config.state_dir / "operator_overrides.jsonl")
stage = flow_state.IssueStage(
    issue_number=42,
    title="test issue",
    labels=("{stage_label}",),
    group=LabelGroup.IN_FLIGHT,
    stage_label="{stage_label}",
    active_run_id=None,
    active_role=None,
    most_recent_run_id=None,
    most_recent_run_started_at=None,
    fix_attempts=0,
    role_attempts={{}},
    last_tick_action=None,
    last_tick_decision=None,
    last_tick_at=None,
    current_label_age_seconds=None,
    current_label_status="none",
    effective_state="in-progress",
    effective_group=LabelGroup.IN_FLIGHT,
    conflicted=False,
)
mod._render_operator_overrides(stage, config, ledger)
"""


def _install_state_dirs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Mirror of the Health-test fixture: VF_* env -> tmp_path.

    Also pins ``is_factory_paused`` to ``False`` so the Flow page's
    top-level ``main()`` (which exec_module fires on harness import)
    doesn't render an unrelated pause banner. The banner's render
    path is exercised separately by ``test_health_pause_resume`` and
    by the unit tests in ``test_operator_overrides.py``; pinning it
    off here keeps the escalate-specific assertions clean.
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
    monkeypatch.setattr(operator_actions, "is_factory_paused", lambda **_kw: False)
    return state_dir


def _install_fake_gh(
    monkeypatch: pytest.MonkeyPatch,
    *,
    returncode: int = 0,
    stderr: str = "",
) -> list[list[str]]:
    """Patch ``github._gh`` so the three escalate calls don't reach the
    real ``gh`` binary. Mirrors the same fixture in
    ``test_operator_actions.py``.

    Also patches ``operator_actions.shutil.which`` to claim gh is
    available -- otherwise the page would raise ``GhUnavailable``
    before any subprocess is even attempted.
    """
    captured: list[list[str]] = []

    def fake_gh(args: list[str], cwd: Any = None, timeout_s: int = 30) -> str:
        captured.append(list(args))
        if returncode != 0:
            raise github.GhError(["gh", *args], returncode, stderr)
        return ""

    monkeypatch.setattr(github, "_gh", fake_gh)
    monkeypatch.setattr(operator_actions.shutil, "which", lambda _bin: "/usr/bin/gh")
    return captured


def _read_ledger_rows(state_dir: Path) -> list[dict[str, Any]]:
    path = state_dir / "operator_overrides.jsonl"
    if not path.exists():
        return []
    return [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


# ----------------------------------------------------------------------
# Tests
# ----------------------------------------------------------------------


def test_escalate_widgets_appear_for_in_progress_issue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-terminal label -> reason + button widgets are present.

    Keys are issue-number-suffixed per ``_render_operator_overrides``'s
    contract (prevents duplicate-element-key crashes when multiple
    detail views are open).
    """
    _install_state_dirs(monkeypatch, tmp_path)
    _install_fake_gh(monkeypatch)

    at = AppTest.from_string(_build_harness_script("factory:in-progress"), default_timeout=10)
    at.run()

    button_keys = [b.key for b in at.button]
    text_area_keys = [t.key for t in at.text_area]
    assert "overrides_escalate_btn_42" in button_keys
    assert "overrides_reason_42" in text_area_keys


@pytest.mark.parametrize(
    "terminal_label",
    ["factory:needs-human", "factory:approved", "factory:closed"],
)
def test_escalate_widgets_hidden_for_terminal_label(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    terminal_label: str,
) -> None:
    """Terminal label -> no escalate button, no reason text_area.

    Per the brief §D1: "Hide the escalation button entirely" when the
    label is needs-human / approved / closed; render a one-line
    italic message instead.
    """
    _install_state_dirs(monkeypatch, tmp_path)
    _install_fake_gh(monkeypatch)

    at = AppTest.from_string(_build_harness_script(terminal_label), default_timeout=10)
    at.run()

    button_keys = [b.key for b in at.button]
    text_area_keys = [t.key for t in at.text_area]
    assert "overrides_escalate_btn_42" not in button_keys
    assert "overrides_reason_42" not in text_area_keys
    # The italic message renders via st.markdown -- look for the marker.
    markdown_texts = [m.value for m in at.markdown]
    assert any("no override actions available" in t for t in markdown_texts), (
        f"expected 'no override actions available' message; got {markdown_texts}"
    )


def test_escalate_button_disabled_until_reason_present(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Empty / whitespace reason -> escalate button disabled.

    Mirrors the server-side whitespace-bypass mitigation in
    :func:`validate_reason`. The button is a UI cosmetic; the real
    gate is in the service.
    """
    _install_state_dirs(monkeypatch, tmp_path)
    _install_fake_gh(monkeypatch)

    at = AppTest.from_string(_build_harness_script("factory:in-progress"), default_timeout=10)
    at.run()

    btn = at.button(key="overrides_escalate_btn_42")
    assert btn.disabled is True

    # Whitespace-only reason -> still disabled.
    at.text_area(key="overrides_reason_42").set_value("   \n\t  ")
    at.run()
    assert at.button(key="overrides_escalate_btn_42").disabled is True

    # Non-empty reason -> enabled.
    at.text_area(key="overrides_reason_42").set_value("needs human eyes")
    at.run()
    assert at.button(key="overrides_escalate_btn_42").disabled is False


def test_escalate_button_writes_ledger_and_invokes_gh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Happy path: click escalate -> three gh calls + JSONL row + success.

    Asserts the same shape as ``test_operator_actions.py::
    test_escalate_issue_happy_path`` but driven through the actual
    page button.
    """
    state_dir = _install_state_dirs(monkeypatch, tmp_path)
    captured_gh_calls = _install_fake_gh(monkeypatch)

    at = AppTest.from_string(_build_harness_script("factory:in-progress"), default_timeout=10)
    at.run()

    at.text_area(key="overrides_reason_42").set_value("validator stuck on cross-scope")
    at.button(key="overrides_escalate_btn_42").click()
    at.run()

    # Three gh calls (add-label, remove-label, comment).
    assert len(captured_gh_calls) == 3
    assert "--add-label" in captured_gh_calls[0]
    assert "factory:needs-human" in captured_gh_calls[0]
    assert "--remove-label" in captured_gh_calls[1]
    assert "factory:in-progress" in captured_gh_calls[1]
    assert captured_gh_calls[2][1] == "comment"
    # Reason embedded in the comment body (last positional).
    assert "validator stuck on cross-scope" in captured_gh_calls[2][-1]

    # JSONL ledger has the row.
    rows = _read_ledger_rows(state_dir)
    assert len(rows) == 1
    row = rows[0]
    assert row["action"] == "escalate"
    assert row["issue_number"] == 42
    assert row["repo"] == "aberson/void_furnace_calc"
    assert row["prev_label"] == "factory:in-progress"
    assert row["reason"] == "validator stuck on cross-scope"
    assert row["operator"] == "operator"

    # st.success rendered.
    success_texts = [e.value for e in at.success]
    assert any("Escalated #42" in t for t in success_texts), success_texts


def test_escalate_button_surfaces_warning_on_invalid_label_transition(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``InvalidLabelTransitionError`` (concurrent operator beat you) ->
    ``st.warning`` (not error -- the brief is explicit).

    Simulated by monkeypatching ``escalate_issue`` itself to raise the
    error. We avoid the simpler "render with terminal label" approach
    because that branch hides the button entirely; here we want to
    exercise the click-handler's error-handling code path.
    """
    _install_state_dirs(monkeypatch, tmp_path)

    def raise_invalid(**_kwargs: Any) -> Any:
        raise operator_actions.InvalidLabelTransitionError(
            "cannot escalate from 'factory:needs-human'"
        )

    monkeypatch.setattr(operator_actions, "escalate_issue", raise_invalid)

    at = AppTest.from_string(_build_harness_script("factory:in-progress"), default_timeout=10)
    at.run()

    at.text_area(key="overrides_reason_42").set_value("retry escalation")
    at.button(key="overrides_escalate_btn_42").click()
    at.run()

    # No success.
    assert at.success == []
    # Warning, not error -- "concurrent operator beat you" surfaces as a
    # warning per §D1. The pause banner is pinned-off by the
    # ``_install_state_dirs`` fixture so any st.error here must come
    # from the escalation path (and we expect none).
    warning_texts = [w.value for w in at.warning]
    error_texts = [e.value for e in at.error]
    assert any("Label transition rejected" in t for t in warning_texts), warning_texts
    assert error_texts == [], error_texts


def test_escalate_button_surfaces_error_on_gh_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``EscalateError`` from the service -> ``st.error`` rendered, no JSONL row.

    Drives gh through the same fake fixture as the happy-path test but
    with ``returncode=1`` so the first gh call (add-label) fails. The
    page should surface this as ``st.error`` and the ledger should
    remain empty.
    """
    state_dir = _install_state_dirs(monkeypatch, tmp_path)
    _install_fake_gh(monkeypatch, returncode=1, stderr="HTTP 422 Unprocessable")

    at = AppTest.from_string(_build_harness_script("factory:in-progress"), default_timeout=10)
    at.run()

    at.text_area(key="overrides_reason_42").set_value("attempt escalation")
    at.button(key="overrides_escalate_btn_42").click()
    at.run()

    # No ledger row (gh call failed before we got to the ledger append).
    assert _read_ledger_rows(state_dir) == []

    # st.error rendered.
    error_texts = [e.value for e in at.error]
    assert any("Escalation failed" in t for t in error_texts), error_texts
