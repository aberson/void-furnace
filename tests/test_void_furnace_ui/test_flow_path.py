"""Unit tests for :mod:`void_furnace_ui.services.flow_path`.

The edge-precise per-issue path trail (#152 diagram follow-up): each open
issue's transition ticks are replayed through the StateGraph into the SPECIFIC
edges it traversed -- never the fork branch it skipped -- and the escalation
step is synthesized as the final edge. These tests pin the reconstruction's
fork resolution (look-ahead + current-state), escalation handling, backbone
gap-fill, and the recency-ranked merge across issues.
"""

from __future__ import annotations

from void_furnace import labels
from void_furnace.labels import LabelGroup
from void_furnace_ui.services import flow_path, state_graph
from void_furnace_ui.services.flow_state import IssueStage
from void_furnace_ui.services.state_graph import build_state_graph
from void_furnace_ui.services.tick_history import TickDecision


def _bare(label: str) -> str:
    return label.removeprefix("factory:")


TRIAGING = _bare(labels.TRIAGING)
ACCEPTED = _bare(labels.ACCEPTED)
REJECTED = _bare(labels.REJECTED)
IN_PROGRESS = _bare(labels.IN_PROGRESS)
NEEDS_REVIEW = _bare(labels.NEEDS_REVIEW)
NEEDS_FIX = _bare(labels.NEEDS_FIX)
APPROVED = _bare(labels.APPROVED)
NEEDS_HUMAN = state_graph.NEEDS_HUMAN_STATE
PAUSED = state_graph.PAUSED_STATE


def _stage(number: int, effective_state: str) -> IssueStage:
    return IssueStage(
        issue_number=number,
        title=f"issue {number}",
        labels=(),
        group=LabelGroup.UNLABELED,
        stage_label=None,
        active_run_id=None,
        active_role=None,
        most_recent_run_id=None,
        most_recent_run_started_at=None,
        fix_attempts=0,
        role_attempts={},
        last_tick_action=None,
        last_tick_decision=None,
        last_tick_at=None,
        current_label_age_seconds=None,
        current_label_status="none",
        effective_state=effective_state,
        effective_group=LabelGroup.UNLABELED,
        conflicted=False,
    )


def _tick(
    action: str, issue_number: int | None, ts: str, decision: str = "dispatched"
) -> TickDecision:
    return TickDecision(
        ts=ts, action=action, decision=decision, issue_number=issue_number, iteration_id=None
    )


# --------------------------------------------------------------------- #
# _reconstruct -- the per-issue replay
# --------------------------------------------------------------------- #


def _recon(eff_state: str, actions: list[tuple[str, str]]) -> list[tuple[str, str]]:
    graph = build_state_graph()
    seq = flow_path._reconstruct(
        eff_state, actions, graph, flow_path._edges_from(graph), flow_path._reachable(graph)
    )
    return [edge for edge, _ts in seq]


def test_reconstruct_clean_merge_path_resolves_validate_to_approved() -> None:
    """triage -> implement -> validate, now APPROVED: validate took approved."""
    edges = _recon(APPROVED, [("triage", "1"), ("implement", "2"), ("validate", "3")])
    assert (NEEDS_REVIEW, APPROVED) in edges
    assert (NEEDS_REVIEW, NEEDS_FIX) not in edges  # the branch NOT taken
    assert (TRIAGING, ACCEPTED) in edges
    assert (TRIAGING, REJECTED) not in edges


def test_reconstruct_needs_human_appends_escalation_edge() -> None:
    """A looping issue ending at needs-human gets a synthesized escalation edge."""
    actions = [
        ("triage", "1"),
        ("implement", "2"),
        ("validate", "3"),
        ("fix-pr", "4"),
        ("validate", "5"),
    ]
    edges = _recon(NEEDS_HUMAN, actions)
    # The final escalation step (from its last lifecycle state) is present.
    assert (NEEDS_FIX, NEEDS_HUMAN) in edges
    # The loop edges are traced.
    assert (NEEDS_REVIEW, NEEDS_FIX) in edges
    assert (NEEDS_FIX, NEEDS_REVIEW) in edges
    # The approved branch was never taken.
    assert (NEEDS_REVIEW, APPROVED) not in edges


def test_reconstruct_validate_fork_resolved_by_lookahead() -> None:
    """A ``validate`` followed by ``fix-pr`` must have gone to needs-fix."""
    actions = [
        ("triage", "1"),
        ("implement", "2"),
        ("validate", "3"),
        ("fix-pr", "4"),
    ]
    edges = _recon(NEEDS_REVIEW, actions)
    assert (NEEDS_REVIEW, NEEDS_FIX) in edges  # validate -> needs-fix (look-ahead)
    assert (NEEDS_FIX, NEEDS_REVIEW) in edges  # then fix-pr back


def test_reconstruct_no_ticks_falls_back_to_backbone() -> None:
    """No tick history: reconstruct the forced backbone to the current state."""
    edges = _recon(IN_PROGRESS, [])
    assert (TRIAGING, ACCEPTED) in edges
    assert (ACCEPTED, IN_PROGRESS) in edges
    assert (TRIAGING, REJECTED) not in edges


def test_reconstruct_single_implement_tick_fills_chain_via_fast_forward() -> None:
    """One ``implement`` tick + a later ``validate`` fills the in-progress chain.

    The coder's single dispatch sets in-progress then opens the PR; the
    in-progress -> needs-review link has no own tick, so the fast-forward fill
    bridges it before ``validate``.
    """
    edges = _recon(NEEDS_FIX, [("triage", "1"), ("implement", "2"), ("validate", "3")])
    assert (ACCEPTED, IN_PROGRESS) in edges
    assert (IN_PROGRESS, NEEDS_REVIEW) in edges
    assert (NEEDS_REVIEW, NEEDS_FIX) in edges


# --------------------------------------------------------------------- #
# trail_edge_highlights -- the public recency-ranked merge
# --------------------------------------------------------------------- #


def test_reconstruct_redispatch_does_not_overadvance() -> None:
    """Repeated implement ticks while parked at in-progress must NOT advance.

    Recovery re-dispatches the coder on a stranded issue (case 1), emitting
    multiple ``implement`` ticks. The issue never leaves in-progress, so the
    trail must end at ``accepted->in-progress`` -- it must NOT light
    ``in-progress->needs-review`` (the operator-reported red-arrow bug).
    """
    edges = _recon(IN_PROGRESS, [("triage", "1"), ("implement", "2"), ("implement", "3")])
    assert (ACCEPTED, IN_PROGRESS) in edges
    assert (IN_PROGRESS, NEEDS_REVIEW) not in edges


def test_reconstruct_loop_still_traced_after_guard() -> None:
    """The re-dispatch guard must not break a genuine needs-review<->needs-fix loop."""
    edges = _recon(
        NEEDS_REVIEW,
        [("triage", "1"), ("implement", "2"), ("validate", "3"), ("fix-pr", "4")],
    )
    assert (IN_PROGRESS, NEEDS_REVIEW) in edges  # genuinely reached needs-review
    assert (NEEDS_REVIEW, NEEDS_FIX) in edges
    assert (NEEDS_FIX, NEEDS_REVIEW) in edges


def test_trail_empty_stages_returns_empty() -> None:
    graph = build_state_graph()
    assert flow_path.trail_edge_highlights(graph, (), ()) == {}


def test_trail_redispatch_brightest_is_incoming_edge() -> None:
    """An in-progress issue's brightest (rank-0) edge is its INCOMING edge.

    Operator-reported screenshot: a re-dispatched in-progress issue wrongly lit
    ``in-progress->needs-review`` as rank 0. With the re-dispatch guard the
    rank-0 edge is ``accepted->in-progress`` and the outgoing edge is unlit.
    """
    graph = build_state_graph()
    stages = (_stage(61, IN_PROGRESS),)
    recent = (
        _tick("implement", 61, "2026-06-01T00:00:03Z"),
        _tick("implement", 61, "2026-06-01T00:00:02Z"),
        _tick("triage", 61, "2026-06-01T00:00:01Z"),
    )
    hl = flow_path.trail_edge_highlights(graph, stages, recent)
    assert hl.get((ACCEPTED, IN_PROGRESS)) == 0
    assert (IN_PROGRESS, NEEDS_REVIEW) not in hl


def test_trail_lights_only_the_taken_branch() -> None:
    """The over-lighting fix: only the branch the issue took appears."""
    graph = build_state_graph()
    stages = (_stage(301, NEEDS_FIX),)
    recent = (
        _tick("validate", 301, "2026-05-30T00:00:03Z"),
        _tick("implement", 301, "2026-05-30T00:00:02Z"),
        _tick("triage", 301, "2026-05-30T00:00:01Z"),
    )
    hl = flow_path.trail_edge_highlights(graph, stages, recent)
    assert (NEEDS_REVIEW, NEEDS_FIX) in hl
    assert (NEEDS_REVIEW, APPROVED) not in hl
    assert (TRIAGING, ACCEPTED) in hl
    assert (TRIAGING, REJECTED) not in hl
    # The freshest edge (validate) is rank 0.
    assert hl[(NEEDS_REVIEW, NEEDS_FIX)] == 0


def test_trail_ranks_clamped_into_ramp() -> None:
    """Every rank stays within the colour ramp so the full trail is visible."""
    graph = build_state_graph()
    stages = (_stage(301, NEEDS_HUMAN),)
    recent = (
        _tick("validate", 301, "2026-05-30T00:00:05Z"),
        _tick("fix-pr", 301, "2026-05-30T00:00:04Z"),
        _tick("validate", 301, "2026-05-30T00:00:03Z"),
        _tick("implement", 301, "2026-05-30T00:00:02Z"),
        _tick("triage", 301, "2026-05-30T00:00:01Z"),
    )
    hl = flow_path.trail_edge_highlights(graph, stages, recent)
    cap = len(state_graph._EDGE_RECENCY_COLORS) - 1
    assert hl  # non-empty
    assert all(0 <= rank <= cap for rank in hl.values())
    # The escalation edge into needs-human is the most recent (brightest).
    assert hl[(NEEDS_FIX, NEEDS_HUMAN)] == 0


def test_trail_paused_synthesizes_escalation_edge() -> None:
    """An issue parked at ``paused`` gets a synthesized edge from its last state."""
    graph = build_state_graph()
    stages = (_stage(301, PAUSED),)
    recent = (
        _tick("implement", 301, "2026-05-30T00:00:02Z"),
        _tick("triage", 301, "2026-05-30T00:00:01Z"),
    )
    hl = flow_path.trail_edge_highlights(graph, stages, recent)
    # Last lifecycle state before pause was in-progress -> synthetic edge.
    assert (IN_PROGRESS, PAUSED) in hl


def test_trail_merges_multiple_issues() -> None:
    """Two issues on different paths both contribute their edges."""
    graph = build_state_graph()
    stages = (_stage(301, NEEDS_FIX), _stage(302, IN_PROGRESS))
    recent = (
        _tick("validate", 301, "2026-05-30T00:00:04Z"),
        _tick("implement", 301, "2026-05-30T00:00:03Z"),
        _tick("triage", 301, "2026-05-30T00:00:02Z"),
        _tick("implement", 302, "2026-05-30T00:00:02Z"),
        _tick("triage", 302, "2026-05-30T00:00:01Z"),
    )
    hl = flow_path.trail_edge_highlights(graph, stages, recent)
    assert (NEEDS_REVIEW, NEEDS_FIX) in hl  # issue 301's path
    assert (ACCEPTED, IN_PROGRESS) in hl  # both issues' path
    assert (NEEDS_REVIEW, APPROVED) not in hl  # neither took it


def test_trail_idle_ticks_do_not_fire_edges() -> None:
    """A ``noop`` idle tick (decision != dispatched) contributes no edge."""
    graph = build_state_graph()
    stages = (_stage(301, ACCEPTED),)
    recent = (
        _tick("noop", None, "2026-05-30T00:00:02Z", decision="no-eligible-issues"),
        _tick("triage", 301, "2026-05-30T00:00:01Z"),
    )
    hl = flow_path.trail_edge_highlights(graph, stages, recent)
    assert (TRIAGING, ACCEPTED) in hl
    # No spurious edges from the idle tick.
    assert all(edge in {(TRIAGING, ACCEPTED)} for edge in hl)
