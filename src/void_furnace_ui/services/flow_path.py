"""Per-issue path reconstruction for the Flow diagram's edge-precise trail.

The F5 edge highlight was keyed on a tick's ``decision_tag`` (``action``),
and :func:`state_graph.dot_source` lit EVERY edge sharing that tag. Because a
single dispatched action drives multiple edges -- ``triage`` ->
{accepted, rejected}, ``validate`` -> {approved, needs-fix}, ``implement`` ->
{accepted->in-progress, in-progress->needs-review} -- the diagram over-lit:
both branches of a fork, and both links of the implement chain, glowed even
though an issue only ever took ONE. Operator feedback (issue #152 follow-up)
asked for the diagram to trace each issue's *actual* path and never light a
branch it skipped.

The fix: the tick row records ``issue_number`` alongside ``action``, so we can
group a single issue's transition ticks, replay them through the
:class:`~state_graph.StateGraph` from the ``triaging`` entry node, and resolve
each fork by LOOK-AHEAD (a ``validate`` followed by ``fix-pr`` went to
needs-fix; followed by ``auto-merge`` went to approved) or by the issue's
current ``effective_state``. The escalation step (``needs-human`` / ``paused``)
is applied by the recovery sweep, not a dispatched action, so it carries no
tick row -- we synthesize it as the final edge from the issue's last lifecycle
state to its escalation node.

The output is an ``edge_highlights`` mapping ``(from_state, to_state)`` ->
recency rank (0 == most recent == brightest), clamped into the colour ramp so
an issue's full trail stays visible (older edges fade to the faint end rather
than vanishing). :func:`state_graph.dot_source` consumes it directly.
"""

from __future__ import annotations

from collections import defaultdict

from void_furnace import labels
from void_furnace_ui.services import state_graph
from void_furnace_ui.services.flow_state import IssueStage
from void_furnace_ui.services.state_graph import TRANSITION_ACTIONS, StateEdge, StateGraph
from void_furnace_ui.services.tick_history import TickDecision

#: Bare state name issues enter the lifecycle at.
_ENTRY_STATE: str = labels.TRIAGING.removeprefix("factory:")

#: Escalation outcome nodes -- reached by a label override (recovery DLQ /
#: operator pause), NOT a dispatched action, so the trail synthesizes their
#: incoming edge from the issue's last lifecycle state.
_ESCALATION_STATES: frozenset[str] = frozenset(
    {state_graph.NEEDS_HUMAN_STATE, state_graph.PAUSED_STATE}
)

#: Fork-resolution preference when neither look-ahead nor the current state
#: disambiguates which branch a fork took (the rare last-action-is-a-fork
#: case). Higher wins. Tuned so each real fork resolves to the branch an
#: in-flight / escalated issue most likely took: triage -> accepted (it
#: progressed), validate -> needs-fix (approved would have merged + closed),
#: auto-merge -> needs-fix (a still-open issue did not merge). Within a real
#: fork the two branches never tie.
_FORK_PREFERENCE: dict[str, int] = {
    labels.NEEDS_FIX.removeprefix("factory:"): 4,
    labels.ACCEPTED.removeprefix("factory:"): 4,
    state_graph.MERGED_STATE: 3,
    labels.IN_PROGRESS.removeprefix("factory:"): 2,
    labels.NEEDS_REVIEW.removeprefix("factory:"): 2,
    labels.APPROVED.removeprefix("factory:"): 1,
    labels.REJECTED.removeprefix("factory:"): 0,
}


def _advance_ok(
    to_state: str,
    eff_state: str,
    reachable: dict[str, frozenset[str]],
) -> bool:
    """Guard against over-advancing the cursor on a re-dispatch tick.

    A stuck issue gets its role re-dispatched (recovery case 1), emitting
    repeated same-tag ticks -- e.g. several ``implement`` ticks while it is
    parked at ``in-progress`` because the coder keeps failing. Since
    ``implement`` tags BOTH ``accepted->in-progress`` AND
    ``in-progress->needs-review``, a naive replay walks the chain and lights
    ``in-progress->needs-review`` even though the issue never left in-progress
    (the operator-reported red-arrow bug).

    The issue's ``effective_state`` is ground truth for where it sits NOW, so
    refuse to advance to a ``to_state`` from which that current position is
    unreachable -- such a tick is a re-dispatch, not a transition. The bound
    applies only when ``effective_state`` is a canonical lifecycle node; the
    escalation nodes (``needs-human`` / ``paused``) and the ``unknown``
    sentinel have no canonical incoming edges to reason about, so they replay
    unbounded (the escalation edge is synthesized afterwards).
    """
    if eff_state in _ESCALATION_STATES or eff_state == state_graph.UNKNOWN_STATE:
        return True
    return to_state == eff_state or eff_state in reachable.get(to_state, frozenset())


def _edges_from(graph: StateGraph) -> dict[str, list[StateEdge]]:
    """Adjacency: ``from_state`` -> the edges leaving it (canonical only)."""
    out: dict[str, list[StateEdge]] = defaultdict(list)
    for edge in graph.edges:
        out[edge.from_state].append(edge)
    return out


def _reachable(graph: StateGraph) -> dict[str, frozenset[str]]:
    """Forward reachability: ``state`` -> states reachable via >=1 edge."""
    adj: dict[str, set[str]] = defaultdict(set)
    for edge in graph.edges:
        adj[edge.from_state].add(edge.to_state)
    reach: dict[str, frozenset[str]] = {}
    for node in graph.node_states:
        seen: set[str] = set()
        stack = list(adj.get(node, set()))
        while stack:
            s = stack.pop()
            if s in seen:
                continue
            seen.add(s)
            stack.extend(adj.get(s, set()))
        reach[node] = frozenset(seen)
    return reach


def _default_fork(candidates: list[StateEdge]) -> StateEdge:
    """Pick a fork branch by :data:`_FORK_PREFERENCE` (stable tie-break)."""
    return max(
        candidates,
        key=lambda e: (_FORK_PREFERENCE.get(e.to_state, 1), e.to_state),
    )


def _pick_fork(
    graph: StateGraph,
    candidates: list[StateEdge],
    next_action: str | None,
    eff_state: str,
    reachable: dict[str, frozenset[str]],
) -> StateEdge:
    """Resolve which branch of a same-(from, tag) fork an issue took.

    Resolution order: (1) look-ahead -- the next action only fires from a
    specific state, so pick the candidate whose ``to_state`` is that state;
    (2) the candidate that IS the issue's current ``effective_state``;
    (3) the candidate from which ``effective_state`` is forward-reachable;
    (4) :func:`_default_fork`.
    """
    # 1. Look-ahead: next_action's edges all leave a known from_state.
    if next_action is not None:
        next_from_states = {e.from_state for e in graph.edges_for_decision(next_action)}
        for cand in candidates:
            if cand.to_state in next_from_states:
                return cand
    # 2. Direct current-state match.
    for cand in candidates:
        if cand.to_state == eff_state:
            return cand
    # 3. Current state forward-reachable from the branch.
    for cand in candidates:
        if eff_state in reachable.get(cand.to_state, frozenset()):
            return cand
    # 4. Preference default.
    return _default_fork(candidates)


def _resolve_edge(
    graph: StateGraph,
    edges_from: dict[str, list[StateEdge]],
    cursor: str,
    action: str,
    next_action: str | None,
    eff_state: str,
    reachable: dict[str, frozenset[str]],
) -> StateEdge | None:
    """The edge ``action`` takes from ``cursor``, or ``None`` if none match."""
    cands = [e for e in edges_from.get(cursor, []) if e.decision_tag == action]
    if not cands:
        return None
    if len(cands) == 1:
        return cands[0]
    return _pick_fork(graph, cands, next_action, eff_state, reachable)


def _fill_path(
    edges_from: dict[str, list[StateEdge]],
    reachable: dict[str, frozenset[str]],
    src: str,
    dst: str,
) -> list[tuple[str, str]]:
    """Greedy forced-backbone walk ``src`` -> ``dst`` (empty if unreachable).

    Used to bridge a history gap (early ticks aged out of the window) or to
    advance a partially-replayed cursor to the issue's current state. At each
    step takes the outgoing edge whose target can still reach ``dst``,
    preferring the progress branch (:data:`_FORK_PREFERENCE`).
    """
    walked: list[tuple[str, str]] = []
    cur = src
    visited = {src}
    while cur != dst:
        nexts = [
            e
            for e in edges_from.get(cur, [])
            if e.to_state not in visited
            and (e.to_state == dst or dst in reachable.get(e.to_state, frozenset()))
        ]
        if not nexts:
            break
        nexts.sort(key=lambda e: _FORK_PREFERENCE.get(e.to_state, 1), reverse=True)
        chosen = nexts[0]
        walked.append((chosen.from_state, chosen.to_state))
        cur = chosen.to_state
        visited.add(cur)
    return walked


def _fast_forward(
    graph: StateGraph,
    edges_from: dict[str, list[StateEdge]],
    reachable: dict[str, frozenset[str]],
    cursor: str,
    action: str,
) -> tuple[list[tuple[str, str]], str]:
    """Advance ``cursor`` to a from-state of ``action`` when there's a gap.

    Returns the filled backbone edges + the new cursor. No-op (``[]``,
    ``cursor``) when ``action`` has no reachable from-state.
    """
    from_states = {e.from_state for e in graph.edges if e.decision_tag == action}
    best_fill: list[tuple[str, str]] | None = None
    best_target = cursor
    for target in sorted(from_states):
        if target == cursor:
            return [], cursor
        if target not in reachable.get(cursor, frozenset()):
            continue
        fill = _fill_path(edges_from, reachable, cursor, target)
        if fill and (best_fill is None or len(fill) < len(best_fill)):
            best_fill = fill
            best_target = target
    return (best_fill or [], best_target)


def _reconstruct(
    eff_state: str,
    actions: list[tuple[str, str]],
    graph: StateGraph,
    edges_from: dict[str, list[StateEdge]],
    reachable: dict[str, frozenset[str]],
) -> list[tuple[tuple[str, str], str | None]]:
    """Replay one issue's ``(action, ts)`` list (oldest-first) into edges.

    Returns ``[((from, to), ts | None), ...]`` in traversal order. The final
    escalation / forward-fill edges carry ``ts=None`` (no tick row); the
    caller back-fills their recency from the adjacent dated edge.
    """
    cursor = _ENTRY_STATE
    seq: list[tuple[tuple[str, str], str | None]] = []
    n = len(actions)
    for i in range(n):
        action, ts = actions[i]
        next_action = actions[i + 1][0] if i + 1 < n else None
        edge = _resolve_edge(graph, edges_from, cursor, action, next_action, eff_state, reachable)
        if edge is None:
            fill, cursor = _fast_forward(graph, edges_from, reachable, cursor, action)
            seq.extend((fe, ts) for fe in fill)
            edge = _resolve_edge(
                graph, edges_from, cursor, action, next_action, eff_state, reachable
            )
            if edge is None:
                continue
        # Re-dispatch guard: a repeated same-tag tick that would push the
        # cursor past where the issue actually sits is a re-dispatch, not a
        # transition -- skip it so the trail ends at the live node.
        if not _advance_ok(edge.to_state, eff_state, reachable):
            continue
        seq.append(((edge.from_state, edge.to_state), ts))
        cursor = edge.to_state

    # Final step: escalation (no tick row) or a forward fill to the live state.
    if cursor != eff_state:
        if eff_state in _ESCALATION_STATES:
            seq.append(((cursor, eff_state), None))
        else:
            seq.extend((fe, None) for fe in _fill_path(edges_from, reachable, cursor, eff_state))
    return seq


def trail_edge_highlights(
    graph: StateGraph,
    stages: tuple[IssueStage, ...],
    recent: tuple[TickDecision, ...],
) -> dict[tuple[str, str], int]:
    """Edge-precise recency highlights for every open issue's actual path.

    For each :class:`IssueStage`, reconstruct the edges it traversed from its
    per-issue transition ticks (``recent`` is newest-first) plus its current
    ``effective_state``, then merge all issues' edges into one
    ``(from, to)`` -> recency-rank map. Rank 0 is the most-recently-traversed
    edge across all issues; ranks are clamped into the colour ramp so the full
    trail stays visible. Edges no issue crossed are absent (default styling).
    """
    edges_from = _edges_from(graph)
    reachable = _reachable(graph)

    # Group transition ticks by issue (newest-first, as `recent` arrives).
    by_issue: dict[int, list[tuple[str, str]]] = defaultdict(list)
    for tick in recent:
        if tick.issue_number is None or not tick.is_transition:
            continue
        if tick.action not in TRANSITION_ACTIONS:
            continue
        by_issue[tick.issue_number].append((tick.action, tick.ts))

    # Reconstruct per issue; record each edge occurrence with a recency key.
    occurrences: list[tuple[str, int, tuple[str, str]]] = []
    order = 0
    for stage in stages:
        actions = list(reversed(by_issue.get(stage.issue_number, [])))  # oldest-first
        seq = _reconstruct(stage.effective_state, actions, graph, edges_from, reachable)
        last_ts = ""
        for edge_tuple, ts in seq:
            eff_ts = ts if ts else last_ts
            if eff_ts:
                last_ts = eff_ts
            occurrences.append((eff_ts, order, edge_tuple))
            order += 1

    if not occurrences:
        return {}

    # Global recency: sort oldest-first by (ts, order), then walk newest->oldest
    # assigning ranks (dedup keeps the most-recent rank per edge). Clamp into
    # the ramp so trail edges beyond the gradient stay at the faint end.
    occurrences.sort(key=lambda o: (o[0], o[1]))
    cap = len(state_graph._EDGE_RECENCY_COLORS) - 1
    rank_map: dict[tuple[str, str], int] = {}
    next_rank = 0
    for _ts, _order, edge in reversed(occurrences):
        if edge not in rank_map:
            rank_map[edge] = min(next_rank, cap)
            next_rank += 1
    return rank_map
