"""Canonical issue-state machine encoded as pure DATA (Phase F F0).

The void_furnace factory drives each target-repo issue through a
label-driven lifecycle (`triaging -> accepted -> in-progress ->
needs-review -> approved -> merged`, plus `rejected` / `needs-fix` /
`needs-human` / `paused` branches). That state machine lives
*imperatively* across the orchestrator picker, the role workflows, and
the recovery sweep -- there is no single declarative description of it.
This module is that description: a :class:`StateGraph` of
:class:`StateNode` + :class:`StateEdge` derived from the single label
source of truth (``void_furnace.labels``), with NO I/O, NO ``gh``, and
NO streamlit. Later Phase F steps (F2-F5) consume it to render a
``st.graphviz_chart`` Flow diagram.

A companion drift test
(``tests/test_void_furnace_ui/test_state_graph.py``) pins this data to
the real tick telemetry: every dispatched ``action`` seen in
``ticks.jsonl`` must map to a known edge, every non-dispatch
``decision`` must be a recognized idle/global decision, and every
``labels.ALL_LABELS`` label must appear as a node. Adding a new label
or a new dispatched action without updating this module turns the drift
test RED.

Node states are derived by stripping the ``factory:`` prefix off
``labels.ALL_LABELS`` entries (the ``_bare`` helper), so NO
``"factory:..."`` literal appears in this file -- a new label
auto-appears as a node, and the AST regression guard
(``tests/test_labels.py``) stays green.

Tick schema (verified against the producer ``_emit_tick_row`` in
``src/void_furnace/orchestrator.py``):

  - A **transition** tick carries ``action`` in
    :data:`TRANSITION_ACTIONS` and ``decision == "dispatched"``. The
    ``action`` field is the edge tag; ``decision`` is always
    ``"dispatched"`` for a successful transition (it never equals one
    of the action names).
  - An **idle/global** tick carries ``action`` in
    :data:`NON_ACTION_KINDS` (``noop`` / ``paused``) and a ``decision``
    in :data:`IDLE_DECISIONS`. These map to no edge.

NOTE: this module MUST NOT import streamlit -- enforced by
``tests/test_void_furnace_ui/test_no_streamlit_in_services.py``.
"""

from __future__ import annotations

from typing import Final

from void_furnace import labels

# The per-step provenance map AND the canonical state-machine DATA layer were
# MOVED factory-side to ``void_furnace.factory_spec`` (Phase FP Steps 1-2) -- both
# are pure factory knowledge, not a render concern, so the harness
# ``FactoryProfile`` assembler can own them without the factory package importing
# the UI package. This module keeps the RENDER layer (``dot_source`` + styling)
# and re-exports the data layer so existing consumers (``model_provenance``,
# ``app``, ``test_state_graph``) keep importing these from ``state_graph``
# unchanged. The ``X as X`` form marks each as an intentional public re-export.
from void_furnace.factory_spec import (
    MERGED_STATE as MERGED_STATE,
)
from void_furnace.factory_spec import (
    STEP_PROVENANCE as STEP_PROVENANCE,
)
from void_furnace.factory_spec import (
    UNKNOWN_STATE as UNKNOWN_STATE,
)
from void_furnace.factory_spec import (
    StateEdge as StateEdge,
)
from void_furnace.factory_spec import (
    StateGraph as StateGraph,
)
from void_furnace.factory_spec import (
    StateNode as StateNode,
)
from void_furnace.factory_spec import (
    StepProvenance as StepProvenance,
)
from void_furnace.factory_spec import (
    _bare as _bare,
)
from void_furnace.factory_spec import (
    build_state_graph as build_state_graph,
)

# ---------------------------------------------------------------------------
# Tick-schema vocabulary (verified against orchestrator._emit_tick_row).
# ---------------------------------------------------------------------------

#: ``action`` values that name a dispatched transition. These equal the
#: ``Action.kind`` literals in ``orchestrator.py`` and are the edge tags
#: (the ``decision`` field for these rows is ``"dispatched"``).
TRANSITION_ACTIONS: Final[frozenset[str]] = frozenset(
    {"triage", "implement", "validate", "fix-pr", "auto-merge"}
)

#: ``action`` values that name a non-dispatch (idle/global) tick. No edge
#: maps to these; their ``decision`` lives in :data:`IDLE_DECISIONS`.
NON_ACTION_KINDS: Final[frozenset[str]] = frozenset({"noop", "paused"})

#: ``decision`` values that are NOT transitions -- i.e. recognized
#: idle/global decisions that map to no edge. A successful transition
#: instead carries ``decision == "dispatched"`` (the ``action`` field is
#: the edge tag), so ``"dispatched"`` is deliberately absent here.
#: ``ceiling-*`` decisions (e.g. ``ceiling-fix-attempts``) are matched by
#: prefix via :func:`is_idle_decision`, not enumerated, since the gate
#: suffix varies.
#:
#: This set is the consumer side of a producer-consumer contract: it MUST
#: cover EVERY non-dispatch ``decision`` value emitted by the producer
#: ``orchestrator._emit_tick_row``. The complete enumeration of producer
#: ``decision=`` arguments (verified against
#: ``src/void_furnace/orchestrator.py``):
#:
#:   - ``already-running`` / ``autoresearch-held`` / ``factory-paused-label``
#:     / ``budget-exceeded`` / ``subprocess-unkillable`` / ``no-eligible-issues``
#:     -- enumerated below.
#:   - ``pinned-issue-closed`` / ``pinned-issue-escalated`` /
#:     ``pinned-issue-not-runnable`` -- the pinned-skip reasons
#:     (``orchestrator.PINNED_SKIP_CLOSED`` / ``_ESCALATED`` /
#:     ``_NOT_RUNNABLE``) surfaced as the ``decision`` on the no-action
#:     pinned-tick row (orchestrator.py ~line 1485). Enumerated below.
#:   - ``ceiling-*`` -- matched by prefix via :func:`is_idle_decision`.
#:   - ``dispatched`` -- the transition marker (deliberately NOT idle).
#:
#: ``orchestrator.PINNED_SKIP_LOCKED`` (``"orchestrator-locked"``) is
#: deliberately ABSENT: it is returned as ``tick_for_issue``'s third
#: tuple element only, never passed as a ``decision=`` to
#: ``_emit_tick_row`` (the lock-held path emits ``decision="already-running"``).
IDLE_DECISIONS: Final[frozenset[str]] = frozenset(
    {
        "already-running",
        "autoresearch-held",
        "no-eligible-issues",
        "factory-paused-label",
        "budget-exceeded",
        "subprocess-unkillable",
        # Pinned-skip reasons (orchestrator.PINNED_SKIP_*) surfaced as the
        # decision on the no-action pinned-tick row.
        "pinned-issue-closed",
        "pinned-issue-escalated",
        "pinned-issue-not-runnable",
    }
)

#: Prefix for the family of ceiling-escalation idle decisions
#: (``ceiling-fix-attempts`` / ``ceiling-role-attempts`` / etc.). The
#: suffix is the gate name and varies, so we match by prefix.
_CEILING_DECISION_PREFIX: Final[str] = "ceiling-"

#: Bare state name of the terminal "rejected" node (triage REJECT closes the
#: issue here). Derived from the label constant so no ``factory:*`` literal
#: appears. Exposed so the Flow UI can fold recently-CLOSED rejected issues
#: into this node's count -- open issues never sit at ``rejected`` (the issue
#: is closed), so the diagram would otherwise show a rejected outcome vanishing.
REJECTED_STATE: Final[str] = labels.REJECTED.removeprefix("factory:")

#: Bare state names of the two escalation outcome nodes. ``needs-human`` is
#: applied by the recovery sweep's DLQ (``recovery.py`` cases 3/5/6) and
#: ``paused`` by an operator break-glass -- NEITHER is a dispatched-action
#: transition, so they carry no ``decision_tag`` and are deliberately ABSENT
#: from :func:`build_state_graph`'s telemetry-mapped edges (the drift test +
#: ``incoming_decision_tags`` orphan invariants depend on that). They are
#: instead drawn by :func:`dot_source` as a RENDER-LAYER affordance so the
#: diagram can answer "how is needs-human reached" and a per-issue trail can
#: light the specific escalation arrow an issue actually took.
NEEDS_HUMAN_STATE: Final[str] = labels.NEEDS_HUMAN.removeprefix("factory:")
PAUSED_STATE: Final[str] = labels.PAUSED.removeprefix("factory:")

#: Synthetic edge-label for the render-layer escalation arrows (not a real
#: dispatched ``action`` -- see :data:`NEEDS_HUMAN_STATE`).
ESCALATION_TAG: Final[str] = "escalate"

#: Bare state names for the readiness-gate (Phase RG) intake affordances --
#: the intake stage between ``accepted`` and ``implement``. Derived from the
#: label constants so no ``factory:*`` literal appears.
ACCEPTED_STATE: Final[str] = labels.ACCEPTED.removeprefix("factory:")
REFINING_STATE: Final[str] = labels.REFINING.removeprefix("factory:")

#: Synthetic edge-labels for the readiness-gate intake affordances (not real
#: dispatched ``action``s -- the gate keeps issues at ``accepted`` during
#: enrichment, so no telemetry maps to them; see :func:`static_intake_gate_edges`).
ENRICH_TAG: Final[str] = "enrich"
# "recheck" (not "re-judge"): the gate re-checks readiness after enrichment.
# Avoids the substring "judge", which is reserved for the validate-step
# judge-count annotation (``validate (2 judges)``).
REJUDGE_TAG: Final[str] = "recheck"

#: The lifecycle states the recovery DLQ can escalate to ``needs-human``
#: from (``recovery.py``: triage/validator role-attempt cap -> triaging /
#: needs-review; coder fix-budget / unkillable -> in-progress / needs-fix).
#: Drawn always (gray when no issue took them); lit by the per-issue trail.
_ESCALATION_SOURCE_LABELS: Final[tuple[str, ...]] = (
    labels.TRIAGING,
    labels.IN_PROGRESS,
    labels.NEEDS_REVIEW,
    labels.NEEDS_FIX,
)


def static_escalation_edges() -> tuple[tuple[str, str], ...]:
    """Return the render-layer ``(from_state, "needs-human")`` escalation edges.

    These are the DLQ escalation paths the recovery sweep can take. They are
    a UI affordance, NOT canonical :class:`StateEdge`s -- see
    :data:`NEEDS_HUMAN_STATE`. ``paused`` escalations have no defined source
    (operator-applied from anywhere) and so are NOT in this static set; the
    per-issue trail synthesizes a ``paused`` arrow only when an issue is
    actually parked there.
    """
    return tuple((_bare(src), NEEDS_HUMAN_STATE) for src in _ESCALATION_SOURCE_LABELS)


def static_intake_gate_edges() -> tuple[tuple[str, str, str], ...]:
    """Return the render-layer readiness-gate (Phase RG) intake affordance edges.

    The readiness gate (behind ``VF_READINESS_GATE``) runs on ``accepted``
    issues between triage and implement, and either ENRICHES an under-specified
    issue (append a spec clause, then re-judge), ADMITS it (``accepted ->
    implement``, an existing canonical edge), or REJECTS INTRACTABLE/BLOCKED work
    to ``needs-human``. Like :func:`static_escalation_edges`, these are UI
    affordances, NOT canonical :class:`StateEdge`s -- the gate keeps issues at
    ``accepted`` during enrichment (``factory:refining`` is a reserved label,
    not yet applied), so no dispatched ``action`` maps to them and they are
    deliberately absent from :func:`build_state_graph`. Drawing them here (a) connects
    the otherwise-islanded ``refining`` node with an in- and out-arrow and (b)
    draws the gate's reject path, since ``accepted`` is not a recovery-DLQ
    escalation source and so ``accepted -> needs-human`` is otherwise unshown.

    Returns ``(from_state, to_state, edge_label)`` triples. Drawn dashed until an
    issue's per-issue trail lights one (at which point the recency style wins).
    """
    return (
        (ACCEPTED_STATE, REFINING_STATE, ENRICH_TAG),
        (REFINING_STATE, ACCEPTED_STATE, REJUDGE_TAG),
        (ACCEPTED_STATE, NEEDS_HUMAN_STATE, ESCALATION_TAG),
    )


#: Terminal-outcome nodes pinned to an aligned bottom row (``rank=same``) so
#: every issue visibly ends in an outcome line rather than scattering through
#: the mid-graph. Order is the left-to-right order within that row.
_OUTCOME_ROW_STATES: Final[tuple[str, ...]] = (
    MERGED_STATE,
    labels.REJECTED.removeprefix("factory:"),
    NEEDS_HUMAN_STATE,
    PAUSED_STATE,
    UNKNOWN_STATE,
)


def is_idle_decision(decision: str) -> bool:
    """Return True if ``decision`` is a recognized non-transition decision.

    Covers the enumerated :data:`IDLE_DECISIONS` plus the ``ceiling-*``
    family (suffix varies by gate). Used by the drift test to assert the
    schema "knows about" every non-dispatch decision seen in
    ``ticks.jsonl``.
    """
    return decision in IDLE_DECISIONS or decision.startswith(_CEILING_DECISION_PREFIX)


# ---------------------------------------------------------------------------
# DOT source generator. Topology (F0/F2) + per-node count badges and the
# conflicted-state marker (F3) + recent-edge recency highlighting (F5).
#
# The state-machine DATA layer (StateNode/StateEdge/StateGraph/build_state_graph
# + _bare + MERGED_STATE/UNKNOWN_STATE) was moved factory-side to
# ``void_furnace.factory_spec`` (Phase FP Step 2) and is re-exported at the top
# of this module; only the RENDER layer below stays UI-side.
# ---------------------------------------------------------------------------


def _dot_escape(s: str) -> str:
    """Escape ``s`` for safe interpolation into a double-quoted DOT token.

    Backslashes and double-quotes are escaped; newlines collapse to a
    single space so a multi-line value cannot break out of the quoted
    token. At F0 every interpolated value is a controlled, label-derived
    string, so the output is unchanged -- but F2-F5 route per-node counts
    and possibly ``gh``-fetched values through this same path, so the
    escaping is in place before any untrusted text reaches it.
    """
    return s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


#: Marker appended to a node's displayed label when that node's state is
#: in ``conflicted_states`` (holds >=1 issue whose issue/PR factory:*
#: labels disagree). A bare substring so an AppTest / drift test can
#: assert on it headlessly without parsing graphviz attributes.
CONFLICT_MARKER: Final[str] = " ⚠"  # " ⚠"


#: Recency color ramp for the per-issue trail edges. Index 0 is the MOST
#: recent edge; higher indices step back through the trail. A red -> orange
#: -> amber -> yellow-green -> green gradient -- recent arrows read hot (red),
#: older ones cool to green. Deliberately NO grays: on the dark diagram
#: background the old gray ranks blended into the canvas (operator-reported),
#: so every rank is a saturated colour that stays legible. An edge at rank
#: ``>= len(_EDGE_RECENCY_COLORS)`` keeps the default styling, so the gradient
#: covers at most the last 5 steps. One source of truth so the ramp is
#: testable and a single edit re-tunes every rank.
_EDGE_RECENCY_COLORS: Final[tuple[str, ...]] = (
    "#d62728",  # rank 0 — most recent: red
    "#ff7f0e",  # rank 1 — orange
    "#f1c40f",  # rank 2 — amber / gold
    "#7cb342",  # rank 3 — yellow-green
    "#2ca02c",  # rank 4 — oldest: green
)

#: Per-rank edge ``penwidth`` (thicker = more recent). Same indexing +
#: cap semantics as :data:`_EDGE_RECENCY_COLORS`; the two tuples are the
#: same length so a rank always has both a color and a width.
_EDGE_RECENCY_PENWIDTHS: Final[tuple[float, ...]] = (3.0, 2.5, 2.0, 1.5, 1.2)


def _edge_recency_style(rank: int) -> str | None:
    """Return the graphviz edge-attribute fragment for recency ``rank``.

    ``rank`` is the 0-based index of an edge's ``decision_tag`` in the
    most-recent-first ``highlights`` tuple (0 == most recent == brightest).
    Returns a ready-to-interpolate attribute fragment
    (``color="#..." penwidth=...``) or ``None`` when ``rank`` is outside the
    ramp (``rank < 0`` or ``rank >= len(_EDGE_RECENCY_COLORS)``) -- a
    capped-out rank is treated as un-highlighted so the gradient covers at
    most the last 5 fired actions. The color/penwidth values are ramp
    constants, not user input, so no escaping is needed on them.
    """
    if rank < 0 or rank >= len(_EDGE_RECENCY_COLORS):
        return None
    color = _EDGE_RECENCY_COLORS[rank]
    penwidth = _EDGE_RECENCY_PENWIDTHS[rank]
    return f'color="{color}" penwidth={penwidth}'


#: Edge attributes for an UNLIT render-layer escalation/synthetic edge -- a
#: dashed gray affordance ("this is a possible escalation path") so it reads
#: distinctly from a normal lifecycle transition until an issue's trail
#: actually lights it (at which point the recency style overrides).
_ESCALATION_UNLIT_ATTRS: Final[str] = 'style=dashed color="#bbbbbb" fontcolor="#bbbbbb"'

#: Node attributes for a node that currently HOLDS >=1 issue (count > 0): a
#: red outline so the operator can glance at the diagram and see WHERE work
#: sits, independent of the edge trail. Same red as the rank-0 edge colour.
_OCCUPIED_NODE_ATTRS: Final[str] = 'color="#d62728" penwidth=2'

#: Dark theme so the state-machine diagram visually matches the ``st.code``
#: "log box" (journal watcher) on the Flow page (operator request): a
#: dark-gray background (Streamlit dark-theme code block) with light default
#: text + light default edge/border lines, in a monospace font like the log.
#: Per-element overrides still win because they set ``color`` explicitly --
#: the recency ramp, the escalation gray affordance, and the occupied red
#: outline are all unaffected.
_DIAGRAM_BG: Final[str] = "#262730"
_DIAGRAM_FG: Final[str] = "#fafafa"
_DIAGRAM_FONT: Final[str] = "Courier"

#: The dispatched-action ``decision_tag`` of the validate-step edges
#: (``needs-review -> approved`` / ``needs-review -> needs-fix``). When the Flow
#: page threads the active profile's judge count, :func:`dot_source` appends it
#: to these edges' labels so the DIAGRAM itself distinguishes a robust
#: dual-critic (``validate (2 judges)``) from a local-only single critic
#: (``validate (1 judge)``) -- the profile difference the caption + per-step
#: table already show, now on the topology too. Pinned to a real graph edge by
#: ``test_state_graph`` so a decision-tag rename can't silently disable it.
_VALIDATE_DECISION_TAG: Final[str] = "validate"


def dot_source(
    graph: StateGraph,
    counts: dict[str, int] | None = None,
    edge_highlights: dict[tuple[str, str], int] | None = None,
    conflicted_states: frozenset[str] | None = None,
    validate_judges: int | None = None,
) -> str:
    """Render ``graph`` as a minimal graphviz ``digraph`` DOT string.

    Emits one node line per :class:`StateNode` (the bare ``state`` is the
    node *id*) and one edge line per :class:`StateEdge`, labeled with its
    ``decision_tag``.

    ``counts`` (F3): per-node issue counts keyed on bare ``state``. When a
    node's state is in ``counts`` with a value ``> 0``, the displayed node
    label becomes ``"<state> (<n>)"`` via the graphviz ``label="..."``
    attribute -- the node *id* stays the bare ``state`` so the edge lines
    (which reference node ids) keep matching. A state absent from ``counts``
    or present with count ``0`` renders without a count suffix. The
    ``unknown`` sentinel participates like any other node.

    ``conflicted_states`` (F3): the set of bare states that hold at least
    one issue whose issue-label and PR-label disagree
    (:attr:`flow_state.IssueStage.conflicted`). A node whose state is in
    this set gets a visible :data:`CONFLICT_MARKER` appended to its
    displayed label (after any count suffix).

    ``edge_highlights`` (#152 edge-precise trail): a mapping of
    ``(from_state, to_state)`` -> *recency rank* (0 == most recent ==
    brightest, see :data:`_EDGE_RECENCY_COLORS`). Unlike the prior
    tag-keyed contract -- which lit EVERY edge sharing a ``decision_tag``
    and so over-lit forks (``triage`` -> accepted *and* rejected) and the
    ``implement`` chain -- this keys on the specific edge, so only the
    branch an issue actually took is colored. The caller
    (``app._trail_edge_highlights`` via :mod:`flow_path`) reconstructs each
    open issue's real path from its per-issue tick history and clamps ranks
    into the ``0 .. len(_EDGE_RECENCY_COLORS)-1`` ramp so the full trail
    stays visible (older edges at the faint end). ``None`` / empty keeps
    every lifecycle edge at default styling.

    Render-layer escalation edges (``static_escalation_edges`` into
    ``needs-human``, plus any ``(src, paused)`` synthetic edge present only
    in ``edge_highlights``) are drawn as dashed-gray affordances and pick up
    the recency style when an issue's trail took them -- see
    :data:`NEEDS_HUMAN_STATE`. Finally the terminal outcome nodes
    (:data:`_OUTCOME_ROW_STATES`) are pinned to an aligned ``rank=same``
    bottom row.

    ``validate_judges`` (Phase FP): the number of judges the ACTIVE factory
    profile runs at the validate step (2 for the robust dual-critic, 1 for the
    local-only single critic). When set, the ``validate`` edges' labels become
    ``"validate (<n> judge[s])"`` so the diagram itself reflects the profile's
    judge panel; ``None`` (the default) keeps the bare ``"validate"`` label, so
    topology-only output stays byte-identical for callers that don't thread a
    profile.

    All interpolated values pass through :func:`_dot_escape`; the recency
    color/penwidth come from ramp constants, not user input.
    """
    counts = counts or {}
    conflicted_states = conflicted_states or frozenset()
    edge_highlights = edge_highlights or {}

    # rankdir=TB lays the lifecycle out top-to-bottom (a tree flowing down)
    # rather than left-to-right; for this mostly-linear state machine that
    # uses the page's vertical space and renders the nodes larger/more legible.
    # The bgcolor + node/edge defaults give the diagram the dark log-box look;
    # explicit per-element colours below override the light defaults.
    lines: list[str] = [
        "digraph factory_flow {",
        "  rankdir=TB;",
        f'  bgcolor="{_DIAGRAM_BG}";',
        f'  node [fontcolor="{_DIAGRAM_FG}" color="{_DIAGRAM_FG}" fontname="{_DIAGRAM_FONT}"];',
        f'  edge [color="{_DIAGRAM_FG}" fontcolor="{_DIAGRAM_FG}" fontname="{_DIAGRAM_FONT}"];',
    ]
    for node in graph.nodes:
        node_id = _dot_escape(node.state)
        # Displayed label = bare state, optionally + count suffix,
        # optionally + conflict marker. The node id stays the bare state
        # so edge endpoints (which reference ids) keep resolving.
        label = node.state
        count = counts.get(node.state, 0)
        if count > 0:
            label = f"{label} ({count})"
        if node.state in conflicted_states:
            label = f"{label}{CONFLICT_MARKER}"
        attrs: list[str] = []
        if label != node.state:
            attrs.append(f'label="{_dot_escape(label)}"')
        if count > 0:
            # Red outline marks WHERE work currently sits (count > 0).
            attrs.append(_OCCUPIED_NODE_ATTRS)
        if attrs:
            lines.append(f'  "{node_id}" [{" ".join(attrs)}];')
        else:
            # No count, no conflict -- emit the bare node line (keeps the
            # F0/F2 topology-only output byte-identical for unstyled nodes).
            lines.append(f'  "{node_id}";')

    drawn: set[tuple[str, str]] = set()

    def _emit_edge(frm: str, to: str, tag: str, *, affordance: bool = False) -> None:
        drawn.add((frm, to))
        f = _dot_escape(frm)
        t = _dot_escape(to)
        # Profile-aware validate annotation (Phase FP): robust vs local-only
        # share this topology but differ in judge count, so surface it on the
        # validate edge label when the caller threads the active count.
        display_tag = tag
        if validate_judges is not None and tag == _VALIDATE_DECISION_TAG:
            unit = "judge" if validate_judges == 1 else "judges"
            display_tag = f"{tag} ({validate_judges} {unit})"
        g = _dot_escape(display_tag)
        style = _edge_recency_style(edge_highlights.get((frm, to), -1))
        if style is not None:
            attrs = f'label="{g}" {style}'
        elif affordance:
            attrs = f'label="{g}" {_ESCALATION_UNLIT_ATTRS}'
        else:
            attrs = f'label="{g}"'
        lines.append(f'  "{f}" -> "{t}" [{attrs}];')

    # 1. Canonical lifecycle edges -- recency-styled per specific edge.
    for edge in graph.edges:
        _emit_edge(edge.from_state, edge.to_state, edge.decision_tag)

    node_states = graph.node_states
    # 2. Render-layer escalation edges into needs-human (always drawn; dashed
    #    gray until an issue's trail lights one).
    for frm, to in static_escalation_edges():
        if frm in node_states and to in node_states and (frm, to) not in drawn:
            _emit_edge(frm, to, ESCALATION_TAG, affordance=True)
    # 2b. Readiness-gate (Phase RG) intake affordances: connect the reserved
    #     `refining` node (accepted -> refining -> accepted enrich/recheck loop)
    #     and draw the gate's reject path (accepted -> needs-human, which is not a
    #     recovery-DLQ escalation source). Dashed until an issue's trail lights
    #     one. See `static_intake_gate_edges`.
    for frm, to, tag in static_intake_gate_edges():
        if frm in node_states and to in node_states and (frm, to) not in drawn:
            _emit_edge(frm, to, tag, affordance=True)
    # 3. Dynamic synthetic edges present only in the highlight set (e.g. a
    #    `paused` escalation, whose source is only known at runtime). Emit in
    #    most-recent-first rank order for deterministic output.
    for (frm, to), _rank in sorted(edge_highlights.items(), key=lambda kv: (kv[1], kv[0])):
        if (frm, to) in drawn:
            continue
        if frm in node_states and to in node_states:
            _emit_edge(frm, to, ESCALATION_TAG, affordance=True)

    # 4. Bottom outcome row: align the terminal nodes that exist in the graph
    #    so every issue visibly ends in an aligned outcome line.
    outcome_present = [s for s in _OUTCOME_ROW_STATES if s in node_states]
    if outcome_present:
        rank_nodes = "; ".join(f'"{_dot_escape(s)}"' for s in outcome_present)
        lines.append(f"  {{ rank=same; {rank_nodes} }}")

    lines.append("}")
    return "\n".join(lines)
