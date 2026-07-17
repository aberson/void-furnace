"""Tests for ``void_furnace_ui.services.state_graph`` (Phase F F0).

Two concerns:

  1. **Construction** -- ``build_state_graph`` derives exactly one node
     per ``labels.ALL_LABELS`` label (plus ``merged`` / ``unknown``),
     wires the canonical edges, and tags ``label_owner`` correctly.
  2. **Drift** (the load-bearing test) -- a ``ticks.jsonl`` fixture
     shaped from the verified producer ``_emit_tick_row``
     (``src/void_furnace/orchestrator.py``) is replayed against the
     graph: every dispatched ``action`` must map to a known edge, every
     non-dispatch ``decision`` must be a recognized idle decision, and
     every label must appear as a node. A future drift (new label not
     added to the graph, or a new dispatched action) turns this RED.

The fixture rows are shaped from the verified ``_emit_tick_row``
producer + the existing tick-row fixtures in
``tests/test_void_furnace_ui/test_flow_state.py``, since the live
substrate ``ticks.jsonl`` (``/var/lib/void_furnace/telemetry/``) is not
reachable from this Windows build host.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from void_furnace import labels
from void_furnace_ui.services import state_graph
from void_furnace_ui.services.state_graph import (
    MERGED_STATE,
    TRANSITION_ACTIONS,
    UNKNOWN_STATE,
    build_state_graph,
)


def _bare(label: str) -> str:
    """Local mirror of ``state_graph._bare`` for assertion clarity."""
    return label.removeprefix("factory:")


# ---------------------------------------------------------------------------
# Tick fixtures (shaped from orchestrator._emit_tick_row).
#
# Transition rows: action in {triage, implement, validate, fix-pr,
# auto-merge}, decision == "dispatched". Idle rows: action in
# {noop, paused}, decision in the recognized idle set.
# ---------------------------------------------------------------------------


def _transition_row(action: str, issue_number: int) -> dict[str, Any]:
    """A dispatched-transition tick row (decision == 'dispatched')."""
    return {
        "ts": "2026-05-30T12:00:00+00:00",
        "action": action,
        "decision": "dispatched",
        "duration_ms": 1234,
        "issue_number": issue_number,
        "run_id": "01KSXE88B085AY8MY70SM85KF5",
        "iteration_id": 5,
        "harness_version_id": "v1",
    }


def _idle_row(action: str, decision: str) -> dict[str, Any]:
    """An idle/global tick row (no issue dispatched, no edge)."""
    return {
        "ts": "2026-05-30T12:05:00+00:00",
        "action": action,
        "decision": decision,
        "duration_ms": 7,
        "harness_version_id": "v1",
    }


def _fixture_rows() -> list[dict[str, Any]]:
    """At least one row per transition action + representative idle rows."""
    rows: list[dict[str, Any]] = [
        _transition_row("triage", 101),
        _transition_row("implement", 102),
        _transition_row("validate", 103),
        _transition_row("fix-pr", 104),
        _transition_row("auto-merge", 105),
        # auto-merge that emitted the auto_merge_outcome field.
        {**_transition_row("auto-merge", 106), "auto_merge_outcome": "MERGED"},
        # Idle / global rows -- one per recognized decision shape.
        _idle_row("noop", "no-eligible-issues"),
        _idle_row("noop", "already-running"),
        _idle_row("noop", "autoresearch-held"),
        _idle_row("paused", "factory-paused-label"),
        _idle_row("paused", "budget-exceeded"),
        _idle_row("auto-merge", "subprocess-unkillable"),
        # Pinned-skip no-action rows (orchestrator.PINNED_SKIP_*): action
        # "noop", decision is the skip reason. Exercises the pinned-issue-*
        # entries added to IDLE_DECISIONS.
        _idle_row("noop", "pinned-issue-closed"),
        _idle_row("noop", "pinned-issue-escalated"),
        _idle_row("noop", "pinned-issue-not-runnable"),
        # ceiling-* family (suffix varies by gate).
        {**_transition_row("fix-pr", 107), "decision": "ceiling-fix-attempts"},
    ]
    return rows


def _write_ticks(tmp_path: Path, rows: list[dict[str, Any]]) -> Path:
    """Write ``rows`` as a JSONL file matching the append-only producer."""
    path = tmp_path / "ticks.jsonl"
    path.write_text(
        "".join(json.dumps(row) + "\n" for row in rows),
        encoding="utf-8",
    )
    return path


def _read_ticks(path: Path) -> list[dict[str, Any]]:
    """Parse a ticks.jsonl file into row dicts (skips blank lines)."""
    out: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            out.append(json.loads(line))
    return out


# ---------------------------------------------------------------------------
# Construction tests.
# ---------------------------------------------------------------------------


def test_label_nodes_are_exactly_all_labels() -> None:
    """Every ``ALL_LABELS`` label is a ``kind='label'`` node, no more, no less.

    This is the coupling that makes the drift test work: a new label
    added to ``ALL_LABELS`` auto-appears as a node, so this exact-equality
    assertion fails the moment the two drift apart in either direction.
    """
    graph = build_state_graph()
    expected = frozenset(_bare(label) for label in labels.ALL_LABELS)
    assert graph.label_node_states == expected


def test_each_label_node_carries_its_group() -> None:
    """Each ``kind='label'`` node's ``group`` matches ``LABEL_TO_GROUP``."""
    graph = build_state_graph()
    by_state = {node.state: node for node in graph.nodes if node.kind == "label"}
    for label, group in labels.LABEL_TO_GROUP.items():
        node = by_state[_bare(label)]
        assert node.group is group


def test_terminal_and_sentinel_nodes_present() -> None:
    """The ``merged`` terminal and ``unknown`` sentinel nodes exist with no group."""
    graph = build_state_graph()
    by_state = {node.state: node for node in graph.nodes}

    assert MERGED_STATE in by_state
    assert by_state[MERGED_STATE].kind == "terminal"
    assert by_state[MERGED_STATE].group is None

    assert UNKNOWN_STATE in by_state
    assert by_state[UNKNOWN_STATE].kind == "sentinel"
    assert by_state[UNKNOWN_STATE].group is None


def test_node_count_is_labels_plus_two_sentinels() -> None:
    """Exactly ``len(ALL_LABELS) + 2`` nodes (labels + merged + unknown)."""
    graph = build_state_graph()
    assert len(graph.nodes) == len(labels.ALL_LABELS) + 2
    # No duplicate states.
    assert len(graph.node_states) == len(graph.nodes)


def test_all_transition_actions_appear_as_edge_tags() -> None:
    """All 5 dispatched actions appear as edge ``decision_tag``s."""
    graph = build_state_graph()
    assert TRANSITION_ACTIONS <= graph.decision_tags
    # And the graph introduces no edge tag outside the known action set.
    assert graph.decision_tags == TRANSITION_ACTIONS


def test_representative_edge_label_owners() -> None:
    """``validate`` edges scan PR labels; ``triage`` edges scan issue labels."""
    graph = build_state_graph()

    validate_edges = graph.edges_for_decision("validate")
    assert validate_edges
    assert all(edge.label_owner == "pr" for edge in validate_edges)

    triage_edges = graph.edges_for_decision("triage")
    assert triage_edges
    assert all(edge.label_owner == "issue" for edge in triage_edges)

    # auto-merge / fix-pr scan PR labels; implement scans issue labels.
    # Each guard precedes its all(...) so the check can't pass vacuously
    # if the edge family regressed to empty.
    assert graph.edges_for_decision("auto-merge")
    assert all(e.label_owner == "pr" for e in graph.edges_for_decision("auto-merge"))
    assert graph.edges_for_decision("fix-pr")
    assert all(e.label_owner == "pr" for e in graph.edges_for_decision("fix-pr"))
    assert graph.edges_for_decision("implement")
    assert all(e.label_owner == "issue" for e in graph.edges_for_decision("implement"))


def test_key_lifecycle_edges_exist() -> None:
    """The canonical happy-path + branch edges are present."""
    graph = build_state_graph()
    pairs = {(edge.from_state, edge.to_state) for edge in graph.edges}
    assert (_bare(labels.TRIAGING), _bare(labels.ACCEPTED)) in pairs
    assert (_bare(labels.ACCEPTED), _bare(labels.IN_PROGRESS)) in pairs
    assert (_bare(labels.IN_PROGRESS), _bare(labels.NEEDS_REVIEW)) in pairs
    assert (_bare(labels.NEEDS_REVIEW), _bare(labels.APPROVED)) in pairs
    assert (_bare(labels.APPROVED), MERGED_STATE) in pairs
    # Branches.
    assert (_bare(labels.TRIAGING), _bare(labels.REJECTED)) in pairs
    assert (_bare(labels.NEEDS_REVIEW), _bare(labels.NEEDS_FIX)) in pairs
    assert (_bare(labels.NEEDS_FIX), _bare(labels.NEEDS_REVIEW)) in pairs
    # Revert path (auto_merge.py:154).
    assert (_bare(labels.APPROVED), _bare(labels.NEEDS_FIX)) in pairs


def test_rejected_is_triage_only_no_needs_review_edge() -> None:
    """Reject-invariant (settled 2026-07-02): `rejected` is reachable ONLY from
    `triaging` (a bad seed, before any code is written). The validator never
    terminally rejects a BUILT PR -- a model REJECT is downgraded to NEEDS_FIX
    (`validator._reject_to_needs_fix`) -- so there is NO `needs-review ->
    rejected` edge and the `validate` step never reaches `rejected`.

    Pins the graph so re-introducing that edge (the abandoned `8516f1a` on
    `fix/flow-state-machine`) turns this RED.
    """
    graph = build_state_graph()
    rejected = _bare(labels.REJECTED)
    # Only the triage fork arrives at `rejected`.
    incoming = [(e.from_state, e.decision_tag) for e in graph.edges if e.to_state == rejected]
    assert incoming == [(_bare(labels.TRIAGING), "triage")]
    # `validate` (needs-review -> ...) reaches only approved / needs-fix.
    validate_targets = {e.to_state for e in graph.edges_for_decision("validate")}
    assert rejected not in validate_targets
    assert validate_targets == {_bare(labels.APPROVED), _bare(labels.NEEDS_FIX)}
    # The specific edge the fix makes impossible must be absent.
    pairs = {(e.from_state, e.to_state) for e in graph.edges}
    assert (_bare(labels.NEEDS_REVIEW), rejected) not in pairs


def test_every_edge_endpoint_is_a_node() -> None:
    """No edge references a state that is not also a node."""
    graph = build_state_graph()
    states = graph.node_states
    for edge in graph.edges:
        assert edge.from_state in states, edge
        assert edge.to_state in states, edge


def test_incoming_decision_tags() -> None:
    """``incoming_decision_tags`` returns the action(s) that ARRIVE at a state.

    Drives the live-frontier edge highlight (the arrow into where an issue
    currently sits). ``in-progress`` is reached only via ``implement``;
    ``needs-review`` via ``implement`` OR ``fix-pr``; start/sentinel/escalation
    states have no incoming edge.
    """
    graph = build_state_graph()
    assert graph.incoming_decision_tags(_bare(labels.IN_PROGRESS)) == frozenset({"implement"})
    assert graph.incoming_decision_tags(_bare(labels.NEEDS_REVIEW)) == frozenset(
        {"implement", "fix-pr"}
    )
    assert graph.incoming_decision_tags(_bare(labels.ACCEPTED)) == frozenset({"triage"})
    # Start state + sentinel + escalation node have no incoming edge.
    assert graph.incoming_decision_tags(_bare(labels.TRIAGING)) == frozenset()
    assert graph.incoming_decision_tags(UNKNOWN_STATE) == frozenset()
    assert graph.incoming_decision_tags(_bare(labels.NEEDS_HUMAN)) == frozenset()


def test_escalation_nodes_are_orphans() -> None:
    """``needs-human`` and ``paused`` are present but have zero edges.

    Both are operator-owned escalation/pause states the factory never
    auto-transitions out of, so they are intentional orphan nodes: present
    as ``kind="label"`` nodes (the operator can still see an issue parked
    there) but referenced by NO edge. This pins that design decision as a
    checked spec for the F2-F5 renderer, which must draw them as orphans.
    """
    graph = build_state_graph()
    by_state = {node.state: node for node in graph.nodes}

    for state in (_bare(labels.NEEDS_HUMAN), _bare(labels.PAUSED)):
        assert state in by_state, state
        assert by_state[state].kind == "label", state
        for edge in graph.edges:
            assert edge.from_state != state, edge
            assert edge.to_state != state, edge


# ---------------------------------------------------------------------------
# Idle-decision vocabulary tests.
# ---------------------------------------------------------------------------


def test_dispatched_is_not_an_idle_decision() -> None:
    """``"dispatched"`` is a transition marker, never an idle decision."""
    assert not state_graph.is_idle_decision("dispatched")


def test_unknown_decision_is_not_idle() -> None:
    """An unrecognized decision returns False (not accidentally permissive)."""
    assert not state_graph.is_idle_decision("bogus-decision")


def test_pinned_skip_decisions_are_idle() -> None:
    """The three pinned-skip reasons are recognized idle decisions.

    These mirror ``orchestrator.PINNED_SKIP_CLOSED`` / ``_ESCALATED`` /
    ``_NOT_RUNNABLE`` -- the only non-dispatch decisions the producer
    emits that were previously missing from :data:`IDLE_DECISIONS`.
    """
    assert state_graph.is_idle_decision("pinned-issue-closed")
    assert state_graph.is_idle_decision("pinned-issue-escalated")
    assert state_graph.is_idle_decision("pinned-issue-not-runnable")


def test_is_idle_decision_recognizes_ceiling_family() -> None:
    """The ``ceiling-*`` family is recognized via prefix match."""
    assert state_graph.is_idle_decision("ceiling-fix-attempts")
    assert state_graph.is_idle_decision("ceiling-role-attempts")
    for decision in state_graph.IDLE_DECISIONS:
        assert state_graph.is_idle_decision(decision)


# ---------------------------------------------------------------------------
# Drift test (load-bearing).
# ---------------------------------------------------------------------------


def test_drift_dispatched_actions_map_to_known_edges(tmp_path: Path) -> None:
    """(a) Every dispatched-tick ``action`` is a known edge ``decision_tag``."""
    graph = build_state_graph()
    rows = _read_ticks(_write_ticks(tmp_path, _fixture_rows()))

    dispatched = [r for r in rows if r["decision"] == "dispatched"]
    assert dispatched, "fixture must contain at least one dispatched row"
    for row in dispatched:
        assert row["action"] in graph.decision_tags, row


def test_drift_non_dispatched_decisions_are_recognized(tmp_path: Path) -> None:
    """(b) Every non-dispatch ``decision`` is a recognized idle decision."""
    rows = _read_ticks(_write_ticks(tmp_path, _fixture_rows()))

    non_dispatched = [r for r in rows if r["decision"] != "dispatched"]
    assert non_dispatched, "fixture must contain at least one non-dispatch row"
    for row in non_dispatched:
        assert state_graph.is_idle_decision(row["decision"]), row


def test_drift_unknown_action_is_detected(tmp_path: Path) -> None:
    """A rogue dispatched action makes the PRODUCTION drift check RED.

    Runs a forged tick row (``action="teleport"``, ``decision="dispatched"``)
    through the *exact* assertion loop that
    ``test_drift_dispatched_actions_map_to_known_edges`` uses against the
    real producer fixture -- proving the production
    ``graph.decision_tags`` membership check actually flags an unknown
    dispatched action, not merely that the literal ``"teleport"`` is
    absent from a local set.
    """
    graph = build_state_graph()
    rows = _read_ticks(_write_ticks(tmp_path, [*_fixture_rows(), _transition_row("teleport", 999)]))

    dispatched = [r for r in rows if r["decision"] == "dispatched"]
    unmapped = [r["action"] for r in dispatched if r["action"] not in graph.decision_tags]
    assert unmapped == ["teleport"], unmapped

    # The same loop the real drift test runs must now RAISE on the rogue row.
    with pytest.raises(AssertionError):
        for row in dispatched:
            assert row["action"] in graph.decision_tags, row


def test_transition_actions_constant_matches_graph_edges() -> None:
    """``TRANSITION_ACTIONS`` and the graph's edge tags agree exactly.

    The module-level constant and the constructed graph must not drift:
    every declared transition action has at least one edge, and the
    graph adds no edge tag outside the constant.
    """
    graph = build_state_graph()
    assert graph.decision_tags == TRANSITION_ACTIONS
    for action in TRANSITION_ACTIONS:
        assert graph.edges_for_decision(action), action


# ---------------------------------------------------------------------------
# dot_source stub.
# ---------------------------------------------------------------------------


def test_dot_source_contains_every_node_and_edge() -> None:
    """The DOT stub emits a valid-ish digraph with every node + edge."""
    graph = build_state_graph()
    dot = state_graph.dot_source(graph)

    assert dot.startswith("digraph")
    assert dot.rstrip().endswith("}")
    for node in graph.nodes:
        assert f'"{node.state}"' in dot
    for edge in graph.edges:
        assert f'"{edge.from_state}" -> "{edge.to_state}"' in dot
        assert edge.decision_tag in dot


def test_dot_source_validate_judges_annotates_edge() -> None:
    """Phase FP: ``validate_judges`` appends the active profile's judge count to
    the validate edge labels (robust=2 -> ``validate (2 judges)``; local-only=1
    -> ``validate (1 judge)``). ``None`` keeps the bare ``validate`` label so the
    topology-only output stays byte-identical to the pre-annotation stub."""
    graph = build_state_graph()

    dual = state_graph.dot_source(graph, validate_judges=2)
    single = state_graph.dot_source(graph, validate_judges=1)
    bare = state_graph.dot_source(graph)

    assert 'label="validate (2 judges)"' in dual
    assert "validate (2 judges)" not in single
    # Singular unit for exactly one judge, not "1 judges".
    assert 'label="validate (1 judge)"' in single
    assert "1 judges" not in single
    # The default (None) is byte-identical to the pre-annotation output.
    assert "judge" not in bare
    assert dual != bare
    # Non-validate edges keep their plain tag even when annotating.
    assert 'label="triage"' in dual


def test_validate_decision_tag_pinned_to_real_edge() -> None:
    """The annotation constant matches an ACTUAL validate edge, so a
    decision-tag rename can't silently disable the badge (one-source guard)."""
    graph = build_state_graph()
    assert state_graph._VALIDATE_DECISION_TAG in graph.decision_tags
    assert graph.edges_for_decision(state_graph._VALIDATE_DECISION_TAG)


def test_dot_source_counts_append_per_node_badge() -> None:
    """F3: a non-zero ``counts`` entry appends ``"(n)"`` to that node's label.

    The F0 stub IGNORED ``counts``; F3 implements the deferred behavior. So
    this test now asserts ``counts`` CHANGES the output (it no longer codifies
    the stub's "counts ignored" contract). The count rides the graphviz
    ``label="..."`` attribute; the node *id* stays the bare state so edges
    still resolve.
    """
    graph = build_state_graph()
    needs_review = _bare(labels.NEEDS_REVIEW)

    with_count = state_graph.dot_source(graph, counts={needs_review: 3})
    bare = state_graph.dot_source(graph)

    # The count now MATERIALLY changes the output (no longer ignored).
    assert with_count != bare
    # The displayed label carries the count badge...
    assert f'label="{needs_review} (3)"' in with_count
    # ...while the node id (used by edge endpoints) stays the bare state.
    assert f'"{needs_review}"' in with_count
    assert f'"{needs_review}" ->' in with_count or f'-> "{needs_review}"' in with_count


def test_dot_source_zero_or_absent_count_has_no_badge() -> None:
    """A state absent from ``counts`` (or present with 0) renders no count suffix.

    Both the omitted-key case and the explicit-0 case fall back to the bare
    node line — no ``(0)`` noise on idle nodes.
    """
    graph = build_state_graph()
    accepted = _bare(labels.ACCEPTED)
    triaging = _bare(labels.TRIAGING)

    # accepted present-but-0; triaging absent from the dict entirely.
    dot = state_graph.dot_source(graph, counts={accepted: 0})

    # Neither node gets a count badge; both emit the bare topology line.
    assert f'  "{accepted}";' in dot
    assert f'  "{triaging}";' in dot
    assert f"{accepted} (" not in dot
    assert f"{triaging} (" not in dot


def test_dot_source_dark_theme_matches_log_box() -> None:
    """The diagram carries the dark-gray bg + light text/line/font defaults.

    Operator request: make the state machine match the ``st.code`` log box
    (dark bg, light monospace text + light default lines).
    """
    dot = state_graph.dot_source(build_state_graph())
    assert f'bgcolor="{state_graph._DIAGRAM_BG}";' in dot
    assert f'node [fontcolor="{state_graph._DIAGRAM_FG}"' in dot
    assert f'edge [color="{state_graph._DIAGRAM_FG}"' in dot
    assert f'fontname="{state_graph._DIAGRAM_FONT}"' in dot


def test_dot_source_occupied_node_gets_red_outline() -> None:
    """A node with count > 0 gets a red outline; an empty node stays bare."""
    graph = build_state_graph()
    needs_review = _bare(labels.NEEDS_REVIEW)
    accepted = _bare(labels.ACCEPTED)

    dot = state_graph.dot_source(graph, counts={needs_review: 2})

    # The occupied node's line carries the count badge + the red outline.
    review_line = next(line for line in dot.splitlines() if f'"{needs_review}" [' in line)
    assert f"{needs_review} (2)" in review_line
    assert 'color="#d62728"' in review_line
    assert "penwidth=2" in review_line
    # An empty node (accepted absent from counts) emits the bare node line.
    assert f'  "{accepted}";' in dot


def test_dot_source_unknown_sentinel_count_renders() -> None:
    """The ``unknown`` sentinel shows its count when issues pile up there.

    Unclassifiable issues at the sentinel are a real signal, so the count
    must render on it like any other node.
    """
    graph = build_state_graph()
    dot = state_graph.dot_source(graph, counts={UNKNOWN_STATE: 2})
    assert f'label="{UNKNOWN_STATE} (2)"' in dot


def test_dot_source_conflicted_state_gets_marker() -> None:
    """F3: a state in ``conflicted_states`` gets the conflict marker; others don't.

    The marker is a bare substring (``CONFLICT_MARKER``) so it's headlessly
    assertable. A state NOT in the set must not pick it up.
    """
    graph = build_state_graph()
    needs_fix = _bare(labels.NEEDS_FIX)
    approved = _bare(labels.APPROVED)

    dot = state_graph.dot_source(graph, conflicted_states=frozenset({needs_fix}))

    # The conflicted node's label carries the marker...
    assert f"{needs_fix}{state_graph.CONFLICT_MARKER}" in dot
    # ...and a non-conflicted node's label does not.
    assert f"{approved}{state_graph.CONFLICT_MARKER}" not in dot


def test_dot_source_count_and_conflict_compose_on_one_node() -> None:
    """A node that is BOTH counted and conflicted shows ``"(n)"`` then the marker."""
    graph = build_state_graph()
    needs_review = _bare(labels.NEEDS_REVIEW)

    dot = state_graph.dot_source(
        graph,
        counts={needs_review: 4},
        conflicted_states=frozenset({needs_review}),
    )
    assert f'label="{needs_review} (4){state_graph.CONFLICT_MARKER}"' in dot


def _edge_line(dot: str, frm: str, to: str) -> str:
    """Return the single DOT edge line for ``frm -> to`` (asserts present)."""
    needle = f'"{frm}" -> "{to}"'
    for line in dot.splitlines():
        if needle in line:
            return line
    raise AssertionError(f"edge {needle} not found in dot:\n{dot}")


def test_dot_source_edge_highlights_restyle_only_the_named_edge() -> None:
    """#152: ``edge_highlights`` lights the SPECIFIC ``(from, to)`` edge only.

    The prior tag-keyed contract lit every edge sharing a ``decision_tag`` --
    so highlighting ``triage`` glowed BOTH ``triaging -> accepted`` and
    ``triaging -> rejected``. Edge-keyed highlighting lights only the branch
    an issue actually took: highlighting ``(triaging, accepted)`` must NOT
    bleed onto ``(triaging, rejected)`` even though they share the tag.
    """
    graph = build_state_graph()
    triaging = _bare(labels.TRIAGING)
    accepted = _bare(labels.ACCEPTED)
    rejected = _bare(labels.REJECTED)

    dot = state_graph.dot_source(graph, edge_highlights={(triaging, accepted): 0})

    rank0_color = state_graph._EDGE_RECENCY_COLORS[0]
    taken = _edge_line(dot, triaging, accepted)
    assert f'color="{rank0_color}"' in taken, taken
    assert "penwidth=" in taken, taken
    # The sibling fork branch is NOT lit (no recency color on its line).
    not_taken = _edge_line(dot, triaging, rejected)
    for ramp_color in state_graph._EDGE_RECENCY_COLORS:
        assert ramp_color not in not_taken, not_taken


def test_dot_source_edge_highlights_recency_gradient() -> None:
    """#152: recency rank drives the gradient — rank 0 differs from rank 1."""
    graph = build_state_graph()
    needs_review = _bare(labels.NEEDS_REVIEW)
    needs_fix = _bare(labels.NEEDS_FIX)
    accepted = _bare(labels.ACCEPTED)
    triaging = _bare(labels.TRIAGING)

    dot = state_graph.dot_source(
        graph,
        edge_highlights={(needs_review, needs_fix): 0, (triaging, accepted): 1},
    )

    rank0_color = state_graph._EDGE_RECENCY_COLORS[0]
    rank1_color = state_graph._EDGE_RECENCY_COLORS[1]
    assert rank0_color != rank1_color
    assert f'color="{rank0_color}"' in _edge_line(dot, needs_review, needs_fix)
    assert f'color="{rank1_color}"' in _edge_line(dot, triaging, accepted)


def test_dot_source_edge_highlights_rank_beyond_ramp_unstyled() -> None:
    """A rank >= the ramp length carries no recency attribute on that edge.

    ``flow_path`` clamps ranks into the ramp, but ``dot_source`` itself still
    treats an out-of-ramp rank as un-highlighted (defensive on the contract).
    """
    graph = build_state_graph()
    ramp_len = len(state_graph._EDGE_RECENCY_COLORS)
    assert ramp_len == 5
    triaging = _bare(labels.TRIAGING)
    accepted = _bare(labels.ACCEPTED)

    dot = state_graph.dot_source(graph, edge_highlights={(triaging, accepted): ramp_len})
    line = _edge_line(dot, triaging, accepted)
    for ramp_color in state_graph._EDGE_RECENCY_COLORS:
        assert ramp_color not in line, line


def test_dot_source_edge_highlights_empty_or_none_unchanged() -> None:
    """``None`` / ``{}`` ``edge_highlights`` produce identical output.

    A quiet factory's diagram must not invent recency styling; the only edge
    styling without highlights is the dashed escalation affordance (always
    present), so the three calls agree byte-for-byte.
    """
    graph = build_state_graph()
    bare = state_graph.dot_source(graph)
    assert state_graph.dot_source(graph, edge_highlights=None) == bare
    assert state_graph.dot_source(graph, edge_highlights={}) == bare
    # No ramp (recency) colour appears when nothing is lit.
    for ramp_color in state_graph._EDGE_RECENCY_COLORS:
        assert ramp_color not in bare


def test_dot_source_draws_escalation_edges_and_outcome_row() -> None:
    """Render-layer escalation edges + the aligned bottom outcome row exist.

    needs-human is reached by the recovery DLQ (no dispatched action), so it
    is drawn as a dashed affordance from each escalation source. The terminal
    outcomes are pinned into one ``rank=same`` row so issues visibly end there.
    """
    graph = build_state_graph()
    dot = state_graph.dot_source(graph)

    needs_human = state_graph.NEEDS_HUMAN_STATE
    # Every static escalation source draws a dashed edge into needs-human.
    for frm, to in state_graph.static_escalation_edges():
        line = _edge_line(dot, frm, to)
        assert to == needs_human
        assert "style=dashed" in line, line
        assert f'label="{state_graph.ESCALATION_TAG}"' in line, line

    # The aligned bottom outcome row pins the terminal nodes together.
    assert "{ rank=same;" in dot
    for state in state_graph._OUTCOME_ROW_STATES:
        assert f'"{state}"' in dot


def test_dot_source_draws_intake_gate_affordances() -> None:
    """Render-layer readiness-gate (Phase RG) intake edges connect ``refining``.

    ``factory:refining`` is a reserved label the gate never applies (enrichment
    keeps issues at ``accepted``), so it maps to no telemetry edge and would
    otherwise be an islanded node. ``dot_source`` draws it via
    ``static_intake_gate_edges`` as dashed affordances: ``accepted -> refining``
    ("enrich") + ``refining -> accepted`` ("recheck") give it an in- AND
    out-arrow, and ``accepted -> needs-human`` ("escalate") draws the gate's
    reject path (``accepted`` is not a recovery-DLQ escalation source, so it is
    otherwise unshown).
    """
    graph = build_state_graph()
    dot = state_graph.dot_source(graph)

    accepted = state_graph.ACCEPTED_STATE
    refining = state_graph.REFINING_STATE
    needs_human = state_graph.NEEDS_HUMAN_STATE

    # `refining` now has an incoming AND an outgoing affordance -- no island.
    into_refining = _edge_line(dot, accepted, refining)
    assert f'label="{state_graph.ENRICH_TAG}"' in into_refining
    assert "style=dashed" in into_refining
    out_of_refining = _edge_line(dot, refining, accepted)
    assert f'label="{state_graph.REJUDGE_TAG}"' in out_of_refining
    assert "style=dashed" in out_of_refining

    # The gate's reject path (accepted -> needs-human) is drawn dashed.
    reject = _edge_line(dot, accepted, needs_human)
    assert f'label="{state_graph.ESCALATION_TAG}"' in reject
    assert "style=dashed" in reject


def test_intake_gate_edges_endpoints_are_nodes() -> None:
    """Every intake-gate affordance endpoint resolves to a real node."""
    graph = build_state_graph()
    states = graph.node_states
    for frm, to, _tag in state_graph.static_intake_gate_edges():
        assert frm in states, frm
        assert to in states, to


def test_dot_source_lit_escalation_edge_picks_up_recency() -> None:
    """An escalation edge an issue's trail took is recency-coloured, not gray."""
    graph = build_state_graph()
    needs_fix = _bare(labels.NEEDS_FIX)
    needs_human = state_graph.NEEDS_HUMAN_STATE

    dot = state_graph.dot_source(graph, edge_highlights={(needs_fix, needs_human): 0})
    line = _edge_line(dot, needs_fix, needs_human)
    assert f'color="{state_graph._EDGE_RECENCY_COLORS[0]}"' in line, line


def test_dot_source_synthetic_paused_edge_is_drawn() -> None:
    """A highlight into ``paused`` (no static source) is drawn as a synthetic edge.

    ``paused`` is operator-applied from anywhere, so it has no static
    escalation edge; the per-issue trail synthesizes the arrow from the
    issue's last state, and ``dot_source`` must emit it.
    """
    graph = build_state_graph()
    in_progress = _bare(labels.IN_PROGRESS)
    paused = state_graph.PAUSED_STATE

    dot = state_graph.dot_source(graph, edge_highlights={(in_progress, paused): 0})
    line = _edge_line(dot, in_progress, paused)
    assert f'label="{state_graph.ESCALATION_TAG}"' in line, line
    assert f'color="{state_graph._EDGE_RECENCY_COLORS[0]}"' in line, line


def test_dot_escape_neutralizes_quote_and_backslash() -> None:
    """A value containing ``"`` / ``\\`` / newline cannot break the DOT token.

    At F0 all interpolated values are controlled label-derived strings, so
    this only exercises the helper directly -- but F2-F5 route counts and
    possibly gh-fetched values through the same path, so the escaping must
    hold before any untrusted text reaches it.
    """
    assert state_graph._dot_escape('a"b') == 'a\\"b'
    assert state_graph._dot_escape("a\\b") == "a\\\\b"
    assert state_graph._dot_escape("a\nb") == "a b"
    # A would-be breakout token stays inside the quotes once escaped.
    escaped = state_graph._dot_escape('evil" ]; rogue [x="')
    assert '"' not in escaped.replace('\\"', "")


# ---------------------------------------------------------------------------
# STEP_PROVENANCE drift tests (per-step model/code table).
#
# The provenance map must stay pinned to the dispatched-action vocabulary
# (TRANSITION_ACTIONS) and reference only real role slots + real workflow
# modules, so a renamed workflow or a new action can't silently desync the
# Flow page's "models & code per step" table from the orchestrator.
# ---------------------------------------------------------------------------


def test_step_provenance_keys_match_transition_actions() -> None:
    """Every dispatched action has provenance, and no extra/stale keys exist.

    Pins ``STEP_PROVENANCE`` keys to :data:`TRANSITION_ACTIONS` (the edge-tag
    vocabulary). Adding a new dispatched action without giving it provenance
    here -- or leaving a stale key after removing an action -- turns this RED.
    """
    assert set(state_graph.STEP_PROVENANCE) == set(TRANSITION_ACTIONS)


def test_step_provenance_roles_are_known_model_roles() -> None:
    """Every candidate role is a real ``models.toml`` slot.

    Guards against a typo'd role slot that would silently never join against
    the live harness config (the table would just show the mechanical/unconfigured
    placeholder forever).
    """
    from void_furnace.models.config import KNOWN_ROLES

    for action, prov in state_graph.STEP_PROVENANCE.items():
        for role in prov.candidate_roles:
            assert role in KNOWN_ROLES, f"{action!r} -> unknown role {role!r}"


def test_step_provenance_code_modules_exist() -> None:
    """Each ``code_module`` resolves to a real file under ``src/void_furnace/``.

    Catches a workflow rename/move that would leave the table pointing at a
    file that no longer exists.
    """
    repo = Path(__file__).resolve().parent.parent.parent
    workflows_root = repo / "src" / "void_furnace"
    for action, prov in state_graph.STEP_PROVENANCE.items():
        target = workflows_root / prov.code_module
        assert target.is_file(), f"{action!r} -> missing code module {target}"


def test_auto_merge_step_carries_no_role() -> None:
    """``auto-merge`` is mechanical -- it must declare no model role.

    Pins the one action with no LLM in the loop so a future edit that wires a
    model into the merge path has to update this intentionally.
    """
    assert state_graph.STEP_PROVENANCE["auto-merge"].candidate_roles == ()
