"""Tests for the Flow page graphical state-machine view (Phase F F2/F3).

Uses the same ``streamlit.testing.v1.AppTest.from_string`` harness as
``test_flow_recently_completed.py`` / ``test_flow_escalate_button.py``:
stubs ``collect_issue_stages`` AND ``collect_recent_completions`` BEFORE
importing ``app.py`` so the top-level ``main()`` triggered at exec_module
time doesn't reach the real state.db / gh / ticks substrate. Then directly
invokes the ``_render_graphical_view`` helper under test with the real
``build_state_graph()`` topology.

The emitted graphviz DOT is captured by monkeypatching
``streamlit.graphviz_chart`` inside the harness script to record its first
positional arg (the dot string) into ``st.session_state`` before delegating
to the real call. The test then asserts every ``labels.ALL_LABELS`` node
(by bare state name) plus the ``merged`` terminal and ``unknown`` sentinel
appears in that captured dot — a headless check that the production helper
emits a topologically complete diagram.

Coverage:

* ``test_graphical_view_renders_without_error`` — the section renders with
  no exception (no duplicate-autorefresh-key crash) and a graphviz element
  is present.
* ``test_emitted_dot_contains_every_node`` — the captured dot contains every
  ``ALL_LABELS`` node (bare name) + ``merged`` + ``unknown``.
* ``test_f3_counts_and_conflict_land_on_right_nodes`` — **the F3
  producer→consumer smoke gate.** Real :class:`IssueStage` objects (full
  field set, genuine ``effective_state`` / ``effective_group`` / ``conflicted``)
  across several states — including the ``unknown`` sentinel and one
  conflicted issue — flow through the real
  ``Counter(effective_state) → dot_source`` path with NO mock of that
  boundary, and the captured dot is asserted to carry the per-node counts on
  the right nodes, the sentinel's count, and the conflict marker.
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("streamlit")

from streamlit.testing.v1 import AppTest  # noqa: E402

from void_furnace import labels  # noqa: E402
from void_furnace_ui.services.state_graph import (  # noqa: E402
    _EDGE_RECENCY_COLORS,
    CONFLICT_MARKER,
    MERGED_STATE,
    UNKNOWN_STATE,
    _bare,
)


def _build_harness_script(
    stages_setup: str = "()",
    recent_setup: str = "()",
    completions_setup: str = "()",
) -> str:
    """Return a Streamlit script that imports app.py + calls
    ``_render_graphical_view(build_state_graph(), <stages>, <recent>)``
    through the production render helper, capturing the emitted dot string.

    ``stages_setup`` is a Python expression (evaluated inside the harness
    script) yielding the ``stages`` tuple passed to the render helper. It
    defaults to an empty tuple (the F2 topology-only path). The F3 smoke
    gate passes a real-``IssueStage`` builder expression instead, so the
    full ``IssueStage.effective_state → Counter → dot_source`` producer→
    consumer path runs unmocked.

    ``recent_setup`` is a Python expression yielding the newest-first
    ``tuple[TickDecision, ...]`` passed as the F5 3rd arg. Defaults to an
    empty tuple (no highlights, no overlay) so the F2/F3 cases keep their
    pre-F5 behavior. The F5 cases pass a ``_tick(...)`` builder expression to
    drive edge highlighting + the overlay banner through the real
    ``recent → highlights/dot_source`` path.

    ``streamlit.graphviz_chart`` is monkeypatched to stash its first
    positional arg in ``st.session_state["captured_dot"]`` (then delegate to
    the real implementation so the element still renders for the
    no-exception assertion).
    """
    repo_root = Path(__file__).resolve().parent.parent.parent
    flow_path = repo_root / "src" / "void_furnace_ui" / "app.py"
    flow_path_str = str(flow_path).replace("\\", "/")
    return f"""
import importlib.util
from pathlib import Path
import streamlit as st
from void_furnace import labels
from void_furnace.labels import LABEL_TO_GROUP, LabelGroup
from void_furnace_ui.services import flow_state
from void_furnace_ui.services.flow_state import IssueStage, RecentCompletion
from void_furnace_ui.services.state_graph import build_state_graph
from void_furnace_ui.services.tick_history import TickDecision


def _bare(label):
    return label.removeprefix("factory:")


def _stage(
    number,
    effective_state,
    effective_group,
    *,
    conflicted=False,
    active_run_id=None,
    active_role=None,
    started_at=None,
):
    \"\"\"Build a genuine IssueStage with the FULL field set.

    effective_state / effective_group / conflicted vary across the F3
    fixture; active_run_id / active_role / started_at vary for the
    heartbeat test (a held lock => a role running now). The rest are
    realistic constants.
    \"\"\"
    return IssueStage(
        issue_number=number,
        title=f"issue {{number}}",
        labels=(),
        group=LabelGroup.UNLABELED,
        stage_label=None,
        active_run_id=active_run_id,
        active_role=active_role,
        most_recent_run_id=active_run_id,
        most_recent_run_started_at=started_at,
        fix_attempts=0,
        role_attempts={{}},
        last_tick_action=None,
        last_tick_decision=None,
        last_tick_at=None,
        current_label_age_seconds=None,
        current_label_status="none",
        effective_state=effective_state,
        effective_group=effective_group,
        conflicted=conflicted,
    )


def _completion(number, final_factory_label, final_factory_group):
    \"\"\"Build a genuine RecentCompletion (a closed factory-touched issue).\"\"\"
    return RecentCompletion(
        issue_number=number,
        title=f"closed issue {{number}}",
        labels=(final_factory_label,),
        final_factory_label=final_factory_label,
        final_factory_group=final_factory_group,
        closed_at="2026-05-30T00:00:00Z",
        last_factory_role="triage",
        last_iteration_id=None,
    )


def _tick(action, decision, *, issue_number=None, iteration_id=None, ts="2026-05-30T00:00:00Z"):
    \"\"\"Build a genuine TickDecision (the F4 producer type) for F5 fixtures.

    A transition tick is ``_tick("validate", "dispatched")`` (action == edge
    tag, decision == "dispatched"); an idle tick is
    ``_tick("noop", "no-eligible-issues")``.
    \"\"\"
    return TickDecision(
        ts=ts,
        action=action,
        decision=decision,
        issue_number=issue_number,
        iteration_id=iteration_id,
    )


# Stub BOTH collect calls BEFORE the module loads so the top-level main()
# call -- which fires on exec_module -- doesn't try to reach state.db or gh.
flow_state.collect_issue_stages = lambda *a, **k: ()
flow_state.collect_recent_completions = lambda *a, **k: ()

flow_path = Path(r"{flow_path_str}")
spec = importlib.util.spec_from_file_location("flow_under_test", flow_path)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

# Capture the dot string passed to st.graphviz_chart, then delegate to the
# real implementation so the element still renders.
_real_graphviz_chart = st.graphviz_chart


def _capturing_graphviz_chart(figure_or_dot, *args, **kwargs):
    st.session_state["captured_dot"] = figure_or_dot
    return _real_graphviz_chart(figure_or_dot, *args, **kwargs)


st.graphviz_chart = _capturing_graphviz_chart

_stages = {stages_setup}
_recent = {recent_setup}
_completions = {completions_setup}
mod._render_graphical_view(build_state_graph(), _stages, _recent, _completions)
# Also exercise the journal watcher through the production renderer so every
# graphical-view case gives it no-exception integration coverage; pass stages
# so the heartbeat (running-now / last-tick) path runs too.
mod._render_journal_watcher(_recent, _stages)
"""


def _install_state_dirs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Mirror of the recently-completed harness: VF_* env -> tmp_path.

    Required so the page module's top-level ``Config.from_env()`` /
    ``OperatorOverridesLedger`` paths resolve without reaching the operator's
    real substrate during exec_module.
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


def test_graphical_view_renders_without_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The graphical section renders cleanly — no exception (no duplicate
    ``st_autorefresh`` key crash) and a graphviz element is present.
    """
    _install_state_dirs(monkeypatch, tmp_path)

    at = AppTest.from_string(_build_harness_script())
    at.run(timeout=10)

    assert not at.exception
    # Section header renders.
    subheaders = [s.value for s in at.subheader]
    assert "Factory state machine" in subheaders
    # The graphviz element rendered — captured-dot presence in session_state
    # (set by the harness's graphviz_chart capture shim) proves the
    # production helper reached the st.graphviz_chart call. AppTest exposes no
    # dedicated graphviz_chart accessor, so we assert on the capture instead.
    assert "captured_dot" in at.session_state
    assert isinstance(at.session_state["captured_dot"], str)


def test_emitted_dot_contains_every_node(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The emitted DOT contains every ``ALL_LABELS`` node (bare name) plus
    the ``merged`` terminal and ``unknown`` sentinel — a headless assertion
    that the production helper draws a topologically complete diagram.
    """
    _install_state_dirs(monkeypatch, tmp_path)

    at = AppTest.from_string(_build_harness_script())
    at.run(timeout=10)

    assert not at.exception
    dot = at.session_state["captured_dot"]
    assert isinstance(dot, str)
    assert dot.startswith("digraph")

    # Every label node, by its bare (prefix-stripped) state name.
    for label in labels.ALL_LABELS:
        state = _bare(label)
        assert f'"{state}"' in dot, f"missing node {state!r} in dot:\n{dot}"

    # Terminal + sentinel nodes.
    assert f'"{MERGED_STATE}"' in dot
    assert f'"{UNKNOWN_STATE}"' in dot


# The IssueStage fixture for the F3 smoke gate, expressed as a Python tuple
# literal evaluated INSIDE the harness script (so it shares the harness's
# imports of IssueStage / labels / LABEL_TO_GROUP / LabelGroup). Five genuine
# IssueStage objects:
#   - two at needs-review            -> node "needs-review (2)"
#   - one at in-progress             -> node "in-progress (1)"
#   - one at the unknown sentinel    -> node "unknown (1)"  (real signal)
#   - one at needs-fix, conflicted   -> node carries the conflict marker
# The effective_state / effective_group / conflicted fields are set DIRECTLY
# to the desired test values (the build brief permits this for a render test);
# they then flow through the REAL Counter(effective_state) -> dot_source path
# in _render_graphical_view with no boundary mock — the producer→consumer gate.
_F3_STAGES_SETUP = (
    "(\n"
    "    _stage(201, _bare(labels.NEEDS_REVIEW), LABEL_TO_GROUP[labels.NEEDS_REVIEW]),\n"
    "    _stage(202, _bare(labels.NEEDS_REVIEW), LABEL_TO_GROUP[labels.NEEDS_REVIEW]),\n"
    "    _stage(203, _bare(labels.IN_PROGRESS), LABEL_TO_GROUP[labels.IN_PROGRESS]),\n"
    "    _stage(204, 'unknown', LabelGroup.UNLABELED),\n"
    "    _stage(205, _bare(labels.NEEDS_FIX), LABEL_TO_GROUP[labels.NEEDS_FIX], conflicted=True),\n"
    ")"
)


def test_f3_counts_and_conflict_land_on_right_nodes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F3 PRODUCER→CONSUMER SMOKE GATE.

    Builds REAL ``IssueStage`` objects (full field set) across several
    ``effective_state`` values — two at ``needs-review``, one at
    ``in-progress``, one at the ``unknown`` sentinel, one conflicted at
    ``needs-fix`` — and runs them through the production
    ``_render_graphical_view`` with NO mock of the
    ``IssueStage.effective_state → Counter → dot_source`` boundary. Asserts
    the captured dot shows:

      * the count landing on the right node (``needs-review (2)``, the two
        needs-review issues grouped),
      * the ``in-progress (1)`` single-issue count,
      * the ``unknown`` sentinel carrying its own count (``unknown (1)``) —
        not silently dropped,
      * the conflicted issue's node (``needs-fix``) carrying the conflict
        marker, and a non-conflicted node NOT carrying it.
    """
    _install_state_dirs(monkeypatch, tmp_path)

    at = AppTest.from_string(_build_harness_script(_F3_STAGES_SETUP))
    at.run(timeout=10)

    assert not at.exception, at.exception
    dot = at.session_state["captured_dot"]
    assert isinstance(dot, str)
    assert dot.startswith("digraph")

    needs_review = _bare(labels.NEEDS_REVIEW)
    in_progress = _bare(labels.IN_PROGRESS)
    needs_fix = _bare(labels.NEEDS_FIX)
    approved = _bare(labels.APPROVED)

    # Two issues grouped onto the needs-review node -> count of 2 on the
    # right node (the real Counter over real effective_state, no mock).
    assert f'label="{needs_review} (2)"' in dot, dot
    # Single-issue node count.
    assert f'label="{in_progress} (1)"' in dot, dot
    # The unknown sentinel surfaces its count — a real classification signal.
    assert f'label="{UNKNOWN_STATE} (1)"' in dot, dot
    # The conflicted issue's node carries the conflict marker (count 1 + marker).
    assert f"{needs_fix} (1){CONFLICT_MARKER}" in dot, dot
    # A node with NO issues at it shows neither a count nor the conflict marker.
    assert f"{approved} (" not in dot
    assert f"{approved}{CONFLICT_MARKER}" not in dot


# ---------------------------------------------------------------------------
# F5: edge recency highlighting + idle/paused/budget overlay banner.
# ---------------------------------------------------------------------------


def _edge_line(dot: str, frm: str, to: str) -> str:
    """Return the single DOT edge line for ``frm -> to`` (asserts it's present)."""
    needle = f'"{frm}" -> "{to}"'
    for line in dot.splitlines():
        if needle in line:
            return line
    raise AssertionError(f"edge {needle} not found in dot:\n{dot}")


# One OPEN issue (301) whose per-issue tick history traces a real path:
# triage -> implement -> validate, now parked at needs-fix. The edge-precise
# trail (#152) replays THIS issue's ticks and lights only the edges it took --
# never the branch it skipped. ts increases so `validate` is the freshest
# (rank 0). The interleaved idle `noop` tick fires no edge.
_TRAIL_STAGE = (
    "(_stage(301, _bare(labels.NEEDS_FIX), LABEL_TO_GROUP[labels.NEEDS_FIX], "
    "active_run_id='01TRAIL', active_role='coder'),)"
)
_TRAIL_RECENT = (
    "(\n"
    "    _tick('validate', 'dispatched', issue_number=301, ts='2026-05-30T00:00:03Z'),\n"
    "    _tick('noop', 'no-eligible-issues', ts='2026-05-30T00:00:02Z'),\n"
    "    _tick('implement', 'dispatched', issue_number=301, ts='2026-05-30T00:00:02Z'),\n"
    "    _tick('triage', 'dispatched', issue_number=301, ts='2026-05-30T00:00:01Z'),\n"
    ")"
)


def _ramp_lit(dot: str, frm: str, to: str) -> bool:
    """True if the ``frm -> to`` edge line carries any recency ramp colour."""
    line = _edge_line(dot, frm, to)
    return any(c in line for c in _EDGE_RECENCY_COLORS)


def test_trail_lights_only_the_path_the_issue_took(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#152 edge-precise trail: only the branch the issue took is lit.

    Issue 301's ticks (triage -> implement -> validate, now at needs-fix) are
    replayed into its ACTUAL path. The taken backbone edges light (validate
    freshest = rank 0); the NOT-taken fork branches
    (``triaging -> rejected`` and ``needs-review -> approved``) carry no
    recency colour. This is the over-lighting the operator reported, gone.
    """
    _install_state_dirs(monkeypatch, tmp_path)

    at = AppTest.from_string(
        _build_harness_script(stages_setup=_TRAIL_STAGE, recent_setup=_TRAIL_RECENT)
    )
    at.run(timeout=10)

    assert not at.exception, at.exception
    dot = at.session_state["captured_dot"]
    assert isinstance(dot, str)

    triaging = _bare(labels.TRIAGING)
    accepted = _bare(labels.ACCEPTED)
    rejected = _bare(labels.REJECTED)
    in_progress = _bare(labels.IN_PROGRESS)
    needs_review = _bare(labels.NEEDS_REVIEW)
    needs_fix = _bare(labels.NEEDS_FIX)
    approved = _bare(labels.APPROVED)
    rank0_color = _EDGE_RECENCY_COLORS[0]

    # The freshest edge (validate -> needs-fix) is rank-0 bright.
    assert f'color="{rank0_color}"' in _edge_line(dot, needs_review, needs_fix)
    # Every TAKEN backbone edge is lit.
    for frm, to in ((triaging, accepted), (accepted, in_progress), (in_progress, needs_review)):
        assert _ramp_lit(dot, frm, to), _edge_line(dot, frm, to)
    # The NOT-taken fork branches carry NO recency colour (edge-precise fix).
    assert not _ramp_lit(dot, triaging, rejected), _edge_line(dot, triaging, rejected)
    assert not _ramp_lit(dot, needs_review, approved), _edge_line(dot, needs_review, approved)
    # Gradient steps down: the oldest taken edge is lit but NOT the brightest.
    assert f'color="{rank0_color}"' not in _edge_line(dot, triaging, accepted)


def test_drained_flow_clears_edge_highlights_despite_recent_ticks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Operator report — Big Red Button leaves no colored arrows.

    The shutdown closes every issue (so ``stages`` drains to empty) and stops
    the timer, but it never touches ``ticks.jsonl`` — the pre-shutdown
    dispatched transitions stay in the last-K window forever. With no open
    issues, the trail reconstructs nothing: zero recency-styled edges. A
    recent dispatched ``validate`` tick (for a now-closed issue) must NOT
    light anything. The dashed escalation affordance edges are always present
    but carry no ramp colour / penwidth.
    """
    _install_state_dirs(monkeypatch, tmp_path)

    recent_setup = "(_tick('validate', 'dispatched', issue_number=301),)"
    at = AppTest.from_string(_build_harness_script(recent_setup=recent_setup))
    at.run(timeout=10)

    assert not at.exception, at.exception
    dot = at.session_state["captured_dot"]
    # No open issues => no edge picks up a recency colour or penwidth.
    for ramp_color in _EDGE_RECENCY_COLORS:
        assert ramp_color not in dot, dot
    assert "penwidth=" not in dot, dot


def test_f5_no_recent_ticks_leaves_edges_unstyled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty ``recent`` tuple + no open issues leaves every edge unlit.

    No tick history and nothing in flight must not invent highlights — no
    lifecycle edge carries a recency colour or penwidth (only the always-on
    dashed escalation affordance remains).
    """
    _install_state_dirs(monkeypatch, tmp_path)

    at = AppTest.from_string(_build_harness_script())  # stages + recent default to ()
    at.run(timeout=10)

    assert not at.exception, at.exception
    dot = at.session_state["captured_dot"]
    for ramp_color in _EDGE_RECENCY_COLORS:
        assert ramp_color not in dot, dot
    assert "penwidth=" not in dot


def test_f5_budget_exceeded_renders_paused_banner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A most-recent ``budget-exceeded`` tick renders a prominent error banner.

    The overlay keys off ``recent[0].decision`` (the idle/global reason, NOT
    the per-edge ``action``). ``budget-exceeded`` -> ``st.error`` above the
    diagram. Asserts an error element is present and names the budget pause.
    """
    _install_state_dirs(monkeypatch, tmp_path)

    recent_setup = "(_tick('paused', 'budget-exceeded'),)"
    at = AppTest.from_string(_build_harness_script(recent_setup=recent_setup))
    at.run(timeout=10)

    assert not at.exception, at.exception
    errors = [e.value for e in at.error]
    assert errors, "expected an st.error banner for budget-exceeded"
    assert any("budget" in msg.lower() for msg in errors), errors


def test_f5_factory_paused_label_renders_warning_banner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A most-recent ``factory-paused-label`` tick renders a warning banner."""
    _install_state_dirs(monkeypatch, tmp_path)

    recent_setup = "(_tick('paused', 'factory-paused-label'),)"
    at = AppTest.from_string(_build_harness_script(recent_setup=recent_setup))
    at.run(timeout=10)

    assert not at.exception, at.exception
    warnings = [w.value for w in at.warning]
    assert warnings, "expected an st.warning banner for factory-paused-label"
    assert any("paused" in msg.lower() for msg in warnings), warnings


def test_f5_no_eligible_issues_renders_idle_caption(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A trailing run of ``no-eligible-issues`` ticks renders an idle caption
    with the consecutive-idle-tick count.
    """
    _install_state_dirs(monkeypatch, tmp_path)

    # Two consecutive idle ticks at the front -> "last 2 tick(s)".
    recent_setup = (
        "(\n"
        "    _tick('noop', 'no-eligible-issues'),\n"
        "    _tick('noop', 'no-eligible-issues'),\n"
        "    _tick('validate', 'dispatched', issue_number=301),\n"
        ")"
    )
    at = AppTest.from_string(_build_harness_script(recent_setup=recent_setup))
    at.run(timeout=10)

    assert not at.exception, at.exception
    captions = [c.value for c in at.caption]
    assert any("idle" in c.lower() and "2 tick" in c.lower() for c in captions), captions
    # No open issues here (stages defaults to ()), so the drained-flow guard
    # suppresses ALL edge highlights regardless of the recent ticks — the
    # triage edge in particular must stay default-styled.
    dot = at.session_state["captured_dot"]
    triaging = _bare(labels.TRIAGING)
    accepted = _bare(labels.ACCEPTED)
    line = _edge_line(dot, triaging, accepted)
    assert "color=" not in line, line


# Live-frontier regression (operator report): an issue sits at in-progress (the
# coder just moved it there) while the most-recent COMPLETED tick was triage.
# The implement edge (accepted -> in-progress) must light up from the LIVE
# frontier — brightest (rank 0) — instead of the highlight lagging on triage.
_FRONTIER_STAGES_SETUP = (
    "(_stage(601, _bare(labels.IN_PROGRESS), LABEL_TO_GROUP[labels.IN_PROGRESS], "
    "active_run_id='01FRONT', active_role='coder'),)"
)
_FRONTIER_RECENT_SETUP = "(_tick('triage', 'dispatched', issue_number=601),)"


def test_live_frontier_highlights_current_position_not_last_tick(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The red arrow tracks WHERE an issue currently sits, not just the last
    completed tick. An in-progress issue + a most-recent ``triage`` tick must
    highlight the ``implement`` edge (``accepted -> in-progress``) at rank 0
    (brightest) — the live frontier wins over the lagging recent tick.
    """
    _install_state_dirs(monkeypatch, tmp_path)

    at = AppTest.from_string(_build_harness_script(_FRONTIER_STAGES_SETUP, _FRONTIER_RECENT_SETUP))
    at.run(timeout=10)

    assert not at.exception, at.exception
    dot = at.session_state["captured_dot"]
    accepted = _bare(labels.ACCEPTED)
    in_progress = _bare(labels.IN_PROGRESS)
    triaging = _bare(labels.TRIAGING)

    rank0_color = _EDGE_RECENCY_COLORS[0]
    rank1_color = _EDGE_RECENCY_COLORS[1]

    # implement (accepted -> in-progress) is the live frontier -> rank 0,
    # even though the most-recent dispatched TICK was triage.
    impl_line = _edge_line(dot, accepted, in_progress)
    assert f'color="{rank0_color}"' in impl_line, impl_line
    # triage still shows (it fired recently) but DIMMER (rank 1).
    triage_line = _edge_line(dot, triaging, accepted)
    assert f'color="{rank1_color}"' in triage_line, triage_line


# ---------------------------------------------------------------------------
# Bug 3a: recently-CLOSED terminal outcomes fold into the graphic's terminal
# node counts (a triage REJECT must show as `rejected (1)`, not vanish).
# ---------------------------------------------------------------------------


def test_rejected_completion_counts_on_terminal_node(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recently-CLOSED rejected issue shows as ``rejected (1)`` on the
    terminal node — it no longer vanishes from the diagram (operator report:
    #67 was rejected but the graphic showed only 3 of 4 issues).
    """
    _install_state_dirs(monkeypatch, tmp_path)

    completions_setup = "(_completion(67, labels.REJECTED, LabelGroup.TERMINAL_REJECTED),)"
    at = AppTest.from_string(_build_harness_script(completions_setup=completions_setup))
    at.run(timeout=10)

    assert not at.exception, at.exception
    dot = at.session_state["captured_dot"]
    rejected = _bare(labels.REJECTED)
    assert f'label="{rejected} (1)"' in dot, dot


def test_merged_completion_counts_on_terminal_node(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recently-CLOSED merged issue shows as ``merged (1)`` on the terminal
    node (the TERMINAL_OK fold), mirroring the rejected case."""
    _install_state_dirs(monkeypatch, tmp_path)

    completions_setup = "(_completion(65, labels.APPROVED, LabelGroup.TERMINAL_OK),)"
    at = AppTest.from_string(_build_harness_script(completions_setup=completions_setup))
    at.run(timeout=10)

    assert not at.exception, at.exception
    dot = at.session_state["captured_dot"]
    assert f'label="{MERGED_STATE} (1)"' in dot, dot


# ---------------------------------------------------------------------------
# Heartbeat: distinguish "a role is running now" (held lock) from a stall.
# ---------------------------------------------------------------------------


def test_heartbeat_shows_running_now_for_active_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When an open issue holds the per-target lock (``active_run_id`` set), the
    journal watcher shows a 'running now' heartbeat naming the role + issue —
    so a multi-minute coder run reads as healthy, not frozen.
    """
    _install_state_dirs(monkeypatch, tmp_path)

    stages_setup = (
        "(_stage(701, _bare(labels.IN_PROGRESS), LABEL_TO_GROUP[labels.IN_PROGRESS], "
        "active_run_id='01RUNXYZ', active_role='coder', started_at='2026-05-30T00:00:00Z'),)"
    )
    at = AppTest.from_string(_build_harness_script(stages_setup=stages_setup))
    at.run(timeout=10)

    assert not at.exception, at.exception
    captions = [c.value for c in at.caption]
    assert any("running now" in c and "#701" in c and "coder" in c for c in captions), captions


# ---------------------------------------------------------------------------
# Active-only trail: light ONLY the trail of the issue being worked NOW
# (active_run_id / lock held), not every open issue's path (operator focus).
# ---------------------------------------------------------------------------

# Two open issues: #801 in-progress with the lock held (coder running NOW), and
# #802 parked at needs-human (escalated, NOT active). Both have triage+implement
# ticks, so without the active filter both trails would light. With it, only
# #801's backbone lights; #802's escalate edge to needs-human stays default.
_ACTIVE_ONLY_STAGES = (
    "(\n"
    "    _stage(801, _bare(labels.IN_PROGRESS), LABEL_TO_GROUP[labels.IN_PROGRESS], "
    "active_run_id='01ACTIVE', active_role='coder'),\n"
    "    _stage(802, _bare(labels.NEEDS_HUMAN), LABEL_TO_GROUP[labels.NEEDS_HUMAN]),\n"
    ")"
)
_ACTIVE_ONLY_RECENT = (
    "(\n"
    "    _tick('implement', 'dispatched', issue_number=801, ts='2026-05-30T00:00:04Z'),\n"
    "    _tick('implement', 'dispatched', issue_number=802, ts='2026-05-30T00:00:03Z'),\n"
    "    _tick('triage', 'dispatched', issue_number=801, ts='2026-05-30T00:00:02Z'),\n"
    "    _tick('triage', 'dispatched', issue_number=802, ts='2026-05-30T00:00:01Z'),\n"
    ")"
)


def test_only_active_issue_trail_is_lit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the actively-worked issue's trail lights; other open issues' trails
    stay default (operator report — over-lit graph). #801 (lock held) lights its
    triage+implement backbone; #802 (parked at needs-human, no lock) contributes
    no lit edge — its escalate arrow to needs-human stays the default affordance.
    """
    _install_state_dirs(monkeypatch, tmp_path)

    at = AppTest.from_string(_build_harness_script(_ACTIVE_ONLY_STAGES, _ACTIVE_ONLY_RECENT))
    at.run(timeout=10)

    assert not at.exception, at.exception
    dot = at.session_state["captured_dot"]
    triaging = _bare(labels.TRIAGING)
    accepted = _bare(labels.ACCEPTED)
    in_progress = _bare(labels.IN_PROGRESS)
    needs_human = _bare(labels.NEEDS_HUMAN)

    # Active issue #801's backbone IS lit.
    assert _ramp_lit(dot, accepted, in_progress), _edge_line(dot, accepted, in_progress)
    assert _ramp_lit(dot, triaging, accepted), _edge_line(dot, triaging, accepted)
    # Inactive escalated #802 contributes NO lit edge: its escalate arrow to
    # needs-human stays default (no recency ramp colour).
    assert not _ramp_lit(dot, in_progress, needs_human), _edge_line(dot, in_progress, needs_human)


def test_no_active_issue_leaves_all_edges_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Open issues exist but NONE holds the lock (between ticks): no edges lit.
    The occupied-node ovals still show where items sit; arrows go quiet.
    """
    _install_state_dirs(monkeypatch, tmp_path)

    stages = "(_stage(810, _bare(labels.NEEDS_REVIEW), LABEL_TO_GROUP[labels.NEEDS_REVIEW]),)"
    recent = "(_tick('implement', 'dispatched', issue_number=810),)"
    at = AppTest.from_string(_build_harness_script(stages, recent))
    at.run(timeout=10)

    assert not at.exception, at.exception
    dot = at.session_state["captured_dot"]
    # Check EDGE lines specifically: the rank-0 ramp hex doubles as the
    # occupied-node outline colour, and #810 is an occupied node, so a
    # whole-dot scan would false-positive on its red oval.
    edge_lines = [ln for ln in dot.splitlines() if " -> " in ln]
    for ln in edge_lines:
        for ramp_color in _EDGE_RECENCY_COLORS:
            assert ramp_color not in ln, ln


# ---------------------------------------------------------------------------
# Merged-node bridge: a just-merged issue (recent auto-merge tick, no longer
# open, not yet in completions) shows on `merged` immediately, closing the
# ~12s window where the cached completions query hasn't caught up.
# ---------------------------------------------------------------------------


def test_merged_bridge_counts_just_merged_issue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recent auto-merge tick for an issue that's neither open nor yet in
    completions bridges onto the merged node as ``merged (1)``."""
    _install_state_dirs(monkeypatch, tmp_path)

    recent_setup = "(_tick('auto-merge', 'dispatched', issue_number=90),)"
    at = AppTest.from_string(_build_harness_script(recent_setup=recent_setup))
    at.run(timeout=10)

    assert not at.exception, at.exception
    dot = at.session_state["captured_dot"]
    assert f'label="{MERGED_STATE} (1)"' in dot, dot


def test_merged_bridge_skips_still_open_issue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An auto-merge tick whose issue is STILL open (e.g. reverted to needs-fix)
    is NOT bridged onto merged — the open `stages` membership excludes it."""
    _install_state_dirs(monkeypatch, tmp_path)

    stages_setup = "(_stage(91, _bare(labels.NEEDS_FIX), LABEL_TO_GROUP[labels.NEEDS_FIX]),)"
    recent_setup = "(_tick('auto-merge', 'dispatched', issue_number=91),)"
    at = AppTest.from_string(_build_harness_script(stages_setup, recent_setup))
    at.run(timeout=10)

    assert not at.exception, at.exception
    dot = at.session_state["captured_dot"]
    assert f'label="{MERGED_STATE} (1)"' not in dot, dot


def test_merged_bridge_dedups_against_completions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An issue that's BOTH a recent auto-merge tick AND already in completions
    is counted ONCE on merged (the bridge dedups against completions)."""
    _install_state_dirs(monkeypatch, tmp_path)

    completions_setup = "(_completion(92, labels.APPROVED, LabelGroup.TERMINAL_OK),)"
    recent_setup = "(_tick('auto-merge', 'dispatched', issue_number=92),)"
    at = AppTest.from_string(
        _build_harness_script(recent_setup=recent_setup, completions_setup=completions_setup)
    )
    at.run(timeout=10)

    assert not at.exception, at.exception
    dot = at.session_state["captured_dot"]
    assert f'label="{MERGED_STATE} (1)"' in dot, dot
    assert f'label="{MERGED_STATE} (2)"' not in dot, dot


# ---------------------------------------------------------------------------
# Per-step model/code provenance table (transparency: "what runs each step").
# Rendered under the diagram by _render_model_provenance via the production
# _render_graphical_view path. On the build host no VF_HARNESS_DIR is set, so
# the harness loader's catastrophe fallback supplies a deterministic config
# (version "fallback", unified validator) -- enough to prove the table renders.
# ---------------------------------------------------------------------------


def test_model_provenance_table_renders_under_diagram(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The provenance caption + table render beneath the state-machine diagram.

    Exercises the real _render_graphical_view -> _render_model_provenance ->
    build_provenance_rows -> harness.loader.current() path with no mock. The
    loader falls back to the bundled-prompts snapshot (no VF_HARNESS_DIR on the
    build host), so the caption names the active harness and a table element is
    present -- a headless check that the transparency widget wires up without
    crashing the Flow page.
    """
    _install_state_dirs(monkeypatch, tmp_path)

    at = AppTest.from_string(_build_harness_script())
    at.run(timeout=10)

    assert not at.exception, at.exception
    captions = [c.value for c in at.caption]
    assert any("Models & code per step" in c for c in captions), captions
    assert any("active harness" in c for c in captions), captions
    # The provenance table rendered as st.table (distinct from st.dataframe so
    # it doesn't perturb other sections' dataframe-count assertions). It carries
    # one row per dispatched action (validate fans out in split-critic configs).
    assert len(at.table) >= 1
    steps = list(at.table[0].value["Step"])
    assert {"triage", "implement", "validate", "fix-pr", "auto-merge"} <= set(steps), steps
