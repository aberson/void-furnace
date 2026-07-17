"""Factory-side spec: per-step provenance + the canonical state machine + profile steps.

This module is the **factory** home for the pieces of "what factory am I, and
what does it do at every step" that are pure *factory* knowledge (not rendering):

- :class:`StepProvenance` / :data:`STEP_PROVENANCE` -- the step -> role -> code
  map (which model role(s) and which ``workflows/`` file perform each dispatched
  action). Historically lived in ``void_furnace_ui/services/state_graph.py``.
- The canonical issue **state machine** as immutable data (:class:`StateNode`,
  :class:`StateEdge`, :class:`StateGraph`, :func:`build_state_graph`). Also moved
  out of the UI module: the lifecycle topology is factory fact, and the harness
  :class:`~void_furnace.harness.profile.FactoryProfile` assembler needs it
  factory-side. The RENDER layer (``dot_source`` + styling) stays UI-side and
  imports the data layer from here via ``state_graph``'s back-compat re-export.
- :class:`ResolvedRole` / :class:`ProfileStep` -- the per-step descriptor a
  :class:`FactoryProfile` is built from (a dispatched action + its code module +
  the model role(s) that actually run it in a given harness snapshot).

``state_graph`` re-exports the moved symbols for back-compat, so existing UI
consumers keep working unchanged.

LAYERING INVARIANT: this module MUST NOT import ``void_furnace_ui`` (no
factory -> UI dependency) -- enforced by
``tests/test_factory_spec.py::test_factory_spec_does_not_import_void_furnace_ui``.
It has NO I/O, NO ``gh``, and NO streamlit; only ``dataclasses`` + ``typing``
from the stdlib plus the factory-side :mod:`void_furnace.labels`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Literal

from void_furnace import labels

# ---------------------------------------------------------------------------
# Per-step provenance (transparency: "what model + code runs each step").
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StepProvenance:
    """Which model role(s) and code module perform one dispatched action.

    Pure factory knowledge, NO I/O -- the Flow page joins this with the
    *live* harness model config (``harness.loader.current().models``) to
    render a "models & code per step" table beside the state-machine
    diagram. ``candidate_roles`` lists the ``models.toml`` role slots that
    MAY perform the action; the loaded harness config decides which
    actually exist (``validate`` is the only action that fans out to more
    than one role, and only in split-critic mode). ``code_module`` is the
    ``workflows/`` file the orchestrator dispatches to.
    """

    candidate_roles: tuple[str, ...]
    code_module: str


#: Provenance for every dispatched transition, keyed by the SAME
#: ``decision_tag`` strings as the graph edges (so the table's "Step"
#: column lines up with the diagram's edge labels). The key set is pinned
#: to ``state_graph.TRANSITION_ACTIONS`` by a drift test, so a new
#: dispatched action cannot be added without giving it provenance here.
#:
#: Role assignments map to ``models.toml`` slots; ``code_module`` values
#: are verified against ``orchestrator._dispatch_workflow`` (the dispatch
#: site). ``fix-pr`` re-invokes the coder on the existing PR, so it shares
#: the ``coder`` role + ``coder.py`` module. ``auto-merge`` carries NO role
#: -- it's a mechanical ``gh`` merge with no model in the loop.
STEP_PROVENANCE: Final[dict[str, StepProvenance]] = {
    "triage": StepProvenance(("triage",), "workflows/triage.py"),
    "implement": StepProvenance(("coder",), "workflows/coder.py"),
    "validate": StepProvenance(
        ("validator", "validator_primary", "validator_adversarial"),
        "workflows/validator.py",
    ),
    "fix-pr": StepProvenance(("coder",), "workflows/coder.py"),
    "auto-merge": StepProvenance((), "workflows/auto_merge.py"),
}


# ---------------------------------------------------------------------------
# Canonical issue state machine (moved factory-side from state_graph; the
# render layer ``dot_source`` stays UI-side and imports these via the
# state_graph re-export).
# ---------------------------------------------------------------------------

#: Bare state name of the terminal "merged / closed-ok" node. Not a
#: ``factory:*`` label -- a plain literal is fine here.
MERGED_STATE: Final[str] = "merged"

#: Bare state name of the "no recognized factory:* label" sentinel node.
#: Mirrors ``labels.LabelGroup.UNLABELED`` semantics but as a graph node.
UNKNOWN_STATE: Final[str] = "unknown"


def _bare(label: str) -> str:
    """Strip the ``factory:`` prefix off a label, yielding its node state.

    ``factory:needs-review`` -> ``needs-review``. Uses
    :data:`labels.LABEL_PREFIX` (NOT a ``"factory:"`` literal) so this
    factory-side module stays clean under the ``tests/test_labels.py`` AST
    regression guard, which forbids any ``factory:*`` literal in
    ``src/void_furnace/`` outside ``labels.py``.
    """
    return label.removeprefix(labels.LABEL_PREFIX)


@dataclass(frozen=True)
class StateNode:
    """One node in the issue-state machine.

    ``state`` is the bare (prefix-stripped) name used as the graphviz
    node id. ``group`` is the lifecycle :class:`~void_furnace.labels.LabelGroup`
    for ``kind == "label"`` nodes and ``None`` for the terminal/sentinel
    nodes (which have no ``factory:*`` label).
    """

    state: str
    group: labels.LabelGroup | None
    kind: Literal["label", "terminal", "sentinel"]


@dataclass(frozen=True)
class StateEdge:
    """One directed transition in the issue-state machine.

    ``decision_tag`` is the dispatched ``action`` value that fires this
    edge (one of :data:`TRANSITION_ACTIONS`). ``label_owner`` records
    whether the picker scans the **issue**'s labels or the linked
    **PR**'s labels to take this transition (``triage`` / ``implement``
    scan issue labels; ``validate`` / ``fix-pr`` / ``auto-merge`` scan
    PR labels).
    """

    from_state: str
    to_state: str
    decision_tag: str
    label_owner: Literal["issue", "pr"]


@dataclass(frozen=True)
class StateGraph:
    """The canonical issue-state machine as immutable data.

    Pure data -- construct via :func:`build_state_graph`. Helper
    properties expose the node/edge vocabularies the drift test and the
    F2-F5 renderer need.
    """

    nodes: tuple[StateNode, ...]
    edges: tuple[StateEdge, ...]

    @property
    def node_states(self) -> frozenset[str]:
        """The set of every node's ``state`` string."""
        return frozenset(node.state for node in self.nodes)

    @property
    def label_node_states(self) -> frozenset[str]:
        """The set of ``state`` strings for ``kind == "label"`` nodes only.

        Excludes the ``merged`` terminal and ``unknown`` sentinel so the
        drift test can assert exact equality against the prefix-stripped
        ``labels.ALL_LABELS``.
        """
        return frozenset(node.state for node in self.nodes if node.kind == "label")

    @property
    def decision_tags(self) -> frozenset[str]:
        """The set of every edge's ``decision_tag`` (dispatched action)."""
        return frozenset(edge.decision_tag for edge in self.edges)

    def edges_for_decision(self, decision_tag: str) -> tuple[StateEdge, ...]:
        """Return every edge whose ``decision_tag`` equals ``decision_tag``.

        A single dispatched action (e.g. ``triage``) drives multiple
        edges (``triaging -> accepted`` and ``triaging -> rejected``), so
        this returns a tuple.
        """
        return tuple(edge for edge in self.edges if edge.decision_tag == decision_tag)

    def incoming_decision_tags(self, to_state: str) -> frozenset[str]:
        """Decision tags of the edges that ARRIVE at ``to_state``.

        i.e. the action(s) that move an issue INTO ``to_state``
        (``in-progress`` is arrived at via ``implement``; ``needs-review``
        via ``implement`` or ``fix-pr``). Used by the live-frontier edge
        highlight so the diagram lights the arrow pointing to where issues
        currently sit (tracking the live label) instead of lagging on the
        last *completed* tick — a slow action moves the issue's label (and
        node count) immediately but doesn't write its tick row until it
        finishes. Empty for start/terminal/sentinel states with no incoming
        edge (``triaging`` / ``unknown`` / escalation nodes).
        """
        return frozenset(edge.decision_tag for edge in self.edges if edge.to_state == to_state)


def build_state_graph() -> StateGraph:
    """Construct the canonical issue-state machine.

    Nodes: one per :data:`labels.ALL_LABELS` label (state = bare suffix,
    group from :data:`labels.LABEL_TO_GROUP`, ``kind="label"``), plus a
    ``merged`` terminal node and an ``unknown`` sentinel node.

    Edges: the 9 lifecycle transitions, each tagged by its dispatched
    ``action`` (``decision_tag``) and the picker's label owner. Every
    label-derived ``from_state`` / ``to_state`` is computed via
    :func:`_bare` off a label constant, so no ``"factory:..."`` literal
    appears in this module.
    """
    nodes: list[StateNode] = [
        StateNode(state=_bare(label), group=labels.LABEL_TO_GROUP[label], kind="label")
        for label in labels.ALL_LABELS
    ]
    nodes.append(StateNode(state=MERGED_STATE, group=None, kind="terminal"))
    nodes.append(StateNode(state=UNKNOWN_STATE, group=None, kind="sentinel"))

    # Bare state names derived from the label constants -- single source
    # of truth, no re-listed literals.
    triaging = _bare(labels.TRIAGING)
    accepted = _bare(labels.ACCEPTED)
    in_progress = _bare(labels.IN_PROGRESS)
    needs_review = _bare(labels.NEEDS_REVIEW)
    approved = _bare(labels.APPROVED)
    needs_fix = _bare(labels.NEEDS_FIX)
    rejected = _bare(labels.REJECTED)

    edges: tuple[StateEdge, ...] = (
        # triage dispatch scans ISSUE labels (triaging -> accepted/rejected).
        StateEdge(triaging, accepted, decision_tag="triage", label_owner="issue"),
        StateEdge(triaging, rejected, decision_tag="triage", label_owner="issue"),
        # implement (coder) dispatch scans ISSUE labels. One dispatch moves
        # accepted -> in-progress, then opens the PR labeled needs-review and
        # removes in-progress from the issue (coder.py:1032) -- both edges
        # carry the same "implement" tag.
        StateEdge(accepted, in_progress, decision_tag="implement", label_owner="issue"),
        StateEdge(in_progress, needs_review, decision_tag="implement", label_owner="issue"),
        # validate dispatch scans PR labels (needs-review -> approved/needs-fix).
        StateEdge(needs_review, approved, decision_tag="validate", label_owner="pr"),
        StateEdge(needs_review, needs_fix, decision_tag="validate", label_owner="pr"),
        # fix-pr dispatch scans PR labels (needs-fix -> needs-review).
        StateEdge(needs_fix, needs_review, decision_tag="fix-pr", label_owner="pr"),
        # auto-merge dispatch scans PR labels (approved -> merged, or the
        # revert path approved -> needs-fix at auto_merge.py:154).
        StateEdge(approved, MERGED_STATE, decision_tag="auto-merge", label_owner="pr"),
        StateEdge(approved, needs_fix, decision_tag="auto-merge", label_owner="pr"),
    )

    return StateGraph(nodes=tuple(nodes), edges=edges)


# ---------------------------------------------------------------------------
# Profile-step descriptor (consumed by harness.profile.FactoryProfile).
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ResolvedRole:
    """A model role as resolved against ONE harness snapshot.

    ``role`` is the ``models.toml`` slot name (e.g. ``validator_primary``);
    ``provider`` / ``model_id`` are the assignment that slot carries in the
    snapshot being described. Pure data -- the assembler in
    :mod:`void_furnace.harness.profile` builds these from
    ``snapshot.models``.
    """

    role: str
    provider: str
    model_id: str


@dataclass(frozen=True)
class ProfileStep:
    """One dispatched factory step within a :class:`FactoryProfile`.

    ``action`` is the dispatched-transition tag (a :data:`STEP_PROVENANCE`
    key). ``code_module`` is the ``workflows/`` file that runs it.
    ``roles`` is the model role(s) that ACTUALLY run this step in the
    harness being described -- the :data:`STEP_PROVENANCE` candidate roles
    filtered to the slots present in the snapshot, each resolved to its
    provider/model. ``validate`` is the only action whose ``roles`` can
    hold more than one entry (the judge panel: 2 in split-critic, 1 in
    single-critic); ``auto-merge`` holds zero (mechanical ``gh`` merge).
    """

    action: str
    code_module: str
    roles: tuple[ResolvedRole, ...]
