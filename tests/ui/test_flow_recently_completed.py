"""Tests for the Flow "Recently completed" section (#127).

Uses the same ``streamlit.testing.v1.AppTest.from_string`` harness as
``test_flow_escalate_button.py``: stubs ``collect_issue_stages`` AND
``collect_recent_completions`` BEFORE importing ``app.py`` so the
top-level ``main()`` triggered at exec_module time doesn't reach the
real state.db / gh / ticks substrate. Then directly invokes the
``_render_recently_completed`` helper under test with synthetic
:class:`RecentCompletion` data.

Coverage:

* ``test_empty_renders_caption`` — empty completions tuple renders
  the "No factory-touched issues recently closed." caption (not the
  dataframe), so the operator still sees the section.
* ``test_populated_renders_subheader_caption_and_dataframe`` — a
  non-empty tuple renders the subheader + per-row caption + a
  dataframe element.
* ``test_outcome_emoji_picked_by_label_group`` — the dataframe row's
  Outcome column reflects the per-LabelGroup emoji prefix.
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("streamlit")

from streamlit.testing.v1 import AppTest  # noqa: E402


def _build_harness_script(populated: bool, *, two_rows: bool = False) -> str:
    """Return a Streamlit script that imports app.py + calls
    ``_render_recently_completed`` with either an empty or populated
    completions tuple.

    Three modes:
      - empty (``populated=False``) -> ``()``
      - one row (``populated=True``, ``two_rows=False``) ->
        single rejected completion
      - two rows (``populated=True``, ``two_rows=True``) ->
        one rejected + one approved, exercising LabelGroup emoji mapping
    """
    repo_root = Path(__file__).resolve().parent.parent.parent
    flow_path = repo_root / "src" / "void_furnace_ui" / "app.py"
    flow_path_str = str(flow_path).replace("\\", "/")

    if not populated:
        completions_expr = "()"
    elif two_rows:
        completions_expr = """(
    flow_state.RecentCompletion(
        issue_number=55,
        title="[soak-v1] CLI: add --version",
        labels=("factory:rejected",),
        final_factory_label="factory:rejected",
        final_factory_group=LabelGroup.TERMINAL_REJECTED,
        closed_at="2026-05-29T20:42:01Z",
        last_factory_role="triage",
        last_iteration_id=4,
    ),
    flow_state.RecentCompletion(
        issue_number=12,
        title="Approve a shipped PR",
        labels=("factory:approved",),
        final_factory_label="factory:approved",
        final_factory_group=LabelGroup.TERMINAL_OK,
        closed_at="2026-05-29T19:00:00Z",
        last_factory_role="validator",
        last_iteration_id=4,
    ),
)"""
    else:
        completions_expr = """(
    flow_state.RecentCompletion(
        issue_number=55,
        title="[soak-v1] CLI: add --version",
        labels=("factory:rejected",),
        final_factory_label="factory:rejected",
        final_factory_group=LabelGroup.TERMINAL_REJECTED,
        closed_at="2026-05-29T20:42:01Z",
        last_factory_role="triage",
        last_iteration_id=4,
    ),
)"""

    return f"""
import importlib.util
from pathlib import Path
from void_furnace_ui.services import flow_state
from void_furnace.labels import LabelGroup

# Stub BOTH collect calls BEFORE the module loads so the top-level
# main() call -- which fires on exec_module -- doesn't try to reach
# state.db or gh.
flow_state.collect_issue_stages = lambda *a, **k: ()
flow_state.collect_recent_completions = lambda *a, **k: ()

flow_path = Path(r"{flow_path_str}")
spec = importlib.util.spec_from_file_location("flow_under_test", flow_path)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

# Now call the helper directly with our synthetic completions.
completions = {completions_expr}
mod._render_recently_completed(completions, "aberson/void_furnace_calc")
"""


def _install_state_dirs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Mirror of the escalate-button harness: VF_* env -> tmp_path.

    Required so the page module's top-level ``Config.from_env()`` /
    ``OperatorOverridesLedger`` paths resolve without reaching the
    operator's real substrate during exec_module.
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


def test_empty_renders_caption(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Empty completions -> "No factory-touched issues recently closed." caption.

    The subheader still renders (so the operator sees the section is
    there during soak silence), but the dataframe does NOT.
    """
    _install_state_dirs(monkeypatch, tmp_path)

    at = AppTest.from_string(_build_harness_script(populated=False))
    at.run(timeout=10)

    assert not at.exception
    captions = [c.value for c in at.caption]
    assert any("No factory-touched issues recently closed" in c for c in captions)
    # Subheader still present.
    subheaders = [s.value for s in at.subheader]
    assert "Recently completed" in subheaders
    # Dataframe NOT rendered for the empty path.
    assert len(at.dataframe) == 0


def test_populated_renders_subheader_caption_and_dataframe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One completion -> subheader + per-row caption + 1 dataframe element."""
    _install_state_dirs(monkeypatch, tmp_path)

    at = AppTest.from_string(_build_harness_script(populated=True))
    at.run(timeout=10)

    assert not at.exception
    # Subheader.
    subheaders = [s.value for s in at.subheader]
    assert "Recently completed" in subheaders
    # Per-row caption ("Last 1 factory-touched issue(s), ...").
    captions = [c.value for c in at.caption]
    assert any("Last 1 factory-touched issue" in c for c in captions)
    # One dataframe element rendered.
    assert len(at.dataframe) == 1


def test_outcome_emoji_picked_by_label_group(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two completions with different LabelGroups -> different Outcome chips.

    Pulls the dataframe value off the Streamlit element and inspects
    the per-row Outcome column. The rejected row's Outcome must start
    with ``"2"`` (rank prefix) + the ❌ glyph; the approved row's must
    start with ``"6"`` + the ✅ glyph.
    """
    _install_state_dirs(monkeypatch, tmp_path)

    at = AppTest.from_string(_build_harness_script(populated=True, two_rows=True))
    at.run(timeout=10)

    assert not at.exception
    assert len(at.dataframe) == 1

    # AppTest's ``dataframe[*].value`` returns a pandas DataFrame
    # (regardless of what we passed to ``st.dataframe``). Convert to a
    # list[dict] via ``.to_dict(orient="records")`` then key by issue
    # number for stable assertions.
    df = at.dataframe[0].value
    rows = df.to_dict(orient="records")
    by_num = {row["#"]: row for row in rows}
    assert "❌" in by_num[55]["Outcome"]
    assert by_num[55]["Outcome"].startswith("2")
    assert "✅" in by_num[12]["Outcome"]
    assert by_num[12]["Outcome"].startswith("6")
    # Sanity: Iter + role columns surface.
    assert by_num[55]["Last role"] == "triage"
    assert by_num[55]["Iter"] == "4"
    assert by_num[12]["Last role"] == "validator"
