"""Landing page — Flow (stage view + live transcript tail).

The landing page IS the Flow surface. Two layouts: **list view**
(default, 15s autorefresh) and **detail view** (when an issue is
selected, 5s autorefresh). Selection lives in
`st.session_state["flow_selected_issue"]`.

Phase B's app-wide pause banner sits above the title so the operator
sees pause state regardless of which page they entered.
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

import streamlit as st
from streamlit_autorefresh import st_autorefresh  # type: ignore[import-untyped]

from void_furnace.config import Config
from void_furnace.critic_parse import parse_critic_comment
from void_furnace.labels import LabelGroup
from void_furnace.operator_overrides import OperatorOverridesLedger
from void_furnace_ui._banner import render_deployed_version, render_pause_banner
from void_furnace_ui._render import age_chip, label_badge, stage_chip, truncate, verdict_chip
from void_furnace_ui.services import operator_actions
from void_furnace_ui.services._dwell import format_age
from void_furnace_ui.services._gh import GhRunner, PrComment
from void_furnace_ui.services._ledger import get_operator_ledger
from void_furnace_ui.services.flow_path import trail_edge_highlights
from void_furnace_ui.services.flow_state import (
    IssueStage,
    RecentCompletion,
    collect_issue_stages,
    collect_recent_completions,
)
from void_furnace_ui.services.model_provenance import (
    build_profile_summary,
    build_provenance_rows,
)
from void_furnace_ui.services.state_graph import (
    MERGED_STATE,
    REJECTED_STATE,
    StateGraph,
    build_state_graph,
    dot_source,
)
from void_furnace_ui.services.tick_history import TickDecision, format_tick_line, recent_decisions
from void_furnace_ui.services.transcript_tail import tail_transcript

#: How many recent ticks to read for the edge-precise per-issue path trail.
#: Must be deep enough to cover an OPEN issue's full lifecycle (a looping
#: issue can rack up many validate/fix-pr ticks), since ``flow_path`` replays
#: each issue's transition ticks to reconstruct the path it took. Idle/noop
#: ticks are interleaved and don't fire edges, so the window is generous;
#: ``flow_path`` clamps recency into the 5-rank gradient downstream. Reading
#: the file tail + slicing is cheap, so a deep window is affordable.
_RECENT_TICKS_K: int = 200

#: ``@st.cache_data`` TTL (seconds) for the tick read + dot generation.
#: Sized to the Flow page's list-view autorefresh cadence (15s) so a cache
#: entry is at most one refresh stale before it's recomputed.
_GRAPH_CACHE_TTL: int = 12

# Status -> unicode indicator used in the dataframe list view. See the
# extended commentary at the top of the prior 2_Flow.py: numeric rank
# prefixes ensure column-sort orders red-first / green-last (st.dataframe
# defaults to lexical sort on the unicode codepoint, which is meaningless
# for this column).
_STATUS_EMOJI: dict[str, str] = {
    "red": "1\U0001f534",  # 🔴 (sort first -- highest attention)
    "yellow": "2\U0001f7e1",  # 🟡
    "green": "3\U0001f7e2",  # 🟢
    "none": "4⚪",  # ⚪ (sort last)
}

# Recently-CLOSED outcomes folded into the state-machine graphic's terminal
# node counts (Bug 3a). A closed issue ends at a terminal state the open-issue
# counts never capture -- open issues are never `rejected`/`merged` (the issue
# is closed), so without this a triage REJECT (or a merge) vanishes from the
# diagram instead of showing as `rejected (1)` / `merged (1)`. Only the two
# clean terminal outcomes map; mid-flight/intake closes (operator force-close)
# do NOT add to a lifecycle node since they didn't reach a terminal state.
_TERMINAL_GROUP_TO_STATE: dict[LabelGroup, str] = {
    LabelGroup.TERMINAL_REJECTED: REJECTED_STATE,
    LabelGroup.TERMINAL_OK: MERGED_STATE,
}

# Final-outcome chip for the "Recently completed" dataframe (#127).
# Numeric rank prefixes serve the same sort-by-attention purpose as
# _STATUS_EMOJI above: escalation rows surface first, OK rows last.
_OUTCOME_EMOJI: dict[LabelGroup, str] = {
    LabelGroup.ESCALATION: "1\U0001f6a8",  # 🚨 escalation (operator owns)
    LabelGroup.TERMINAL_REJECTED: "2❌",  # ❌ rejected (factory said no)
    LabelGroup.NEEDS_RETRY: "3\U0001f504",  # 🔄 needs-fix at close (rare — escalated mid-retry)
    LabelGroup.IN_FLIGHT: "4⏸️",  # ⏸️ closed mid-flight (operator force-closed)
    LabelGroup.INTAKE: "5\U0001f4e5",  # 📥 closed at intake (rare — operator closed pre-triage)
    LabelGroup.TERMINAL_OK: "6✅",  # ✅ approved (factory shipped)
}

st.set_page_config(page_title="void_furnace", page_icon="🔥", layout="wide")


# Streamlit's classic multipage layout derives the sidebar label for the
# entry script from its filename — `app.py` → "app". We use the
# `st.navigation()` API (Streamlit 1.36+) to register all 3 pages
# explicitly with operator-meaningful titles ("Flow" / "Operator" /
# "Health") and stable URL paths matching the prior file-based routes.
# Per-page `st.set_page_config` calls in pages/*.py are dropped because
# `st.set_page_config` may only be called once per session.


@st.cache_data(ttl=_GRAPH_CACHE_TTL)
def _cached_recent_decisions(ticks_path: Path, k: int) -> tuple[TickDecision, ...]:
    """Cache-wrapped ``tick_history.recent_decisions`` (F5 plan §8 data read).

    The tick read is the file-I/O hot path on every autorefresh, so cache it
    with a short TTL (~one refresh) keyed on the ``Path`` + ``k`` (both
    hashable). The return is a tuple of frozen :class:`TickDecision`
    dataclasses — picklable, so Streamlit can serialize it for the cache.
    Caching is applied HERE at the ``app.py`` call site (not in
    ``tick_history``, which must stay streamlit-free).
    """
    return recent_decisions(ticks_path, k)


@st.cache_data(ttl=_GRAPH_CACHE_TTL)
def _cached_recent_completions(
    target_repo: str,
    _config: Config,
    _gh_runner: GhRunner,
) -> tuple[RecentCompletion, ...]:
    """Cache-wrapped ``collect_recent_completions`` — bounds the closed-path
    gh fanout to one refresh per TTL.

    ``collect_recent_completions`` resolves each BARE-closed issue's linked PR
    via a ``gh issue view`` subprocess (every successful merge closes bare),
    so on the 15s autorefresh that fanout would otherwise re-run every render —
    the same hot-path concern the open list and tick read already cache. Keyed
    on the stable ``target_repo``; ``_config`` / ``_gh_runner`` are
    leading-underscore-excluded from the cache key (Streamlit convention) since
    they're rebuilt fresh each render but functionally constant. Same TTL +
    rationale as ``_cached_recent_decisions``.
    """
    return collect_recent_completions(_config, _gh_runner)


@st.cache_data(ttl=_GRAPH_CACHE_TTL)
def _cached_dot_source(
    graph: StateGraph,
    counts_items: tuple[tuple[str, int], ...],
    edge_highlight_items: tuple[tuple[tuple[str, str], int], ...],
    conflicted_states: frozenset[str],
    validate_judges: int | None,
) -> str:
    """Cache-wrapped ``state_graph.dot_source`` (F5 plan §8: cache the dot gen).

    The plan asks for the DOT generation to be cached, not just the data
    read. ``dot_source`` takes ``dict`` args (unhashable, poor cache keys), so
    this wrapper accepts already-hashable tuples -- ``counts_items`` (sorted
    ``(state, count)`` pairs) and ``edge_highlight_items`` (sorted
    ``((from, to), rank)`` pairs from :func:`flow_path.trail_edge_highlights`)
    -- and rebuilds the dicts inside. ``graph`` (frozen :class:`StateGraph`)
    and ``conflicted_states`` (frozenset) are hashable as-is. ``validate_judges``
    is a hashable scalar (``int | None``) so it joins the cache key directly -- a
    profile switch (2 -> 1 judges) turns the cache over and re-renders. Same TTL
    as the tick read so the two caches turn over together.
    """
    return dot_source(
        graph,
        counts=dict(counts_items),
        edge_highlights=dict(edge_highlight_items),
        conflicted_states=conflicted_states,
        validate_judges=validate_judges,
    )


def _trail_edge_highlights(
    graph: StateGraph,
    stages: tuple[IssueStage, ...],
    recent: tuple[TickDecision, ...],
) -> dict[tuple[str, str], int]:
    """Edge-precise per-issue path trail for the diagram (#152 follow-up).

    Replaces the prior tag-keyed highlight, which lit EVERY edge sharing a
    ``decision_tag`` and so over-lit forks (``triage`` -> accepted *and*
    rejected) and the ``implement`` chain. :func:`flow_path.trail_edge_highlights`
    reconstructs each open issue's ACTUAL path from its per-issue tick history
    and returns ``(from, to)`` -> recency rank, so only the branch an issue
    truly took is coloured.

    Returns ``{}`` when no issues are in flight — a drained flow shows a clean
    topology with no coloured arrows (gating on live ``stages`` keeps
    append-only ``ticks.jsonl`` rows from lingering after a shutdown).

    Operator focus (2026-06-01): light ONLY the trail of the issue currently
    being WORKED — the one holding the per-target lock (``active_run_id`` set) —
    not every open issue's path. The occupied-node red outlines already show
    WHERE every item sits; lighting all trails at once over-lit the graph and
    buried the live action. When nothing is actively running (no lock held),
    no edges are lit — the diagram is the clean topology + the occupied ovals.
    The factory holds one per-target lock at a time, so this is normally a
    single issue's trail.
    """
    if not stages:
        return {}
    active = tuple(s for s in stages if s.active_run_id is not None)
    if not active:
        return {}
    return trail_edge_highlights(graph, active, recent)


def _render_overlay_banner(recent: tuple[TickDecision, ...]) -> None:
    """Render the idle/paused/budget overlay banner above the diagram (F5).

    Keys off the MOST-RECENT tick's ``decision`` field (the idle/global
    reason — NOT the per-edge ``action``). The decision literals are verified
    against the producer ``orchestrator._emit_tick_row`` and enumerated in
    ``state_graph.IDLE_DECISIONS``:

      * ``budget-exceeded``      -> prominent paused/error banner.
      * ``factory-paused-label`` -> paused warning banner.
      * ``no-eligible-issues``   -> subtle idle caption, with a trailing-run
        counter ("idle for N tick(s)") so a long quiet stretch is legible.

    Any other most-recent decision (a live ``dispatched`` transition, a
    pinned-skip, etc.) renders no banner — the diagram speaks for itself.
    ``factory-paused-label`` is a *decision* string, not a ``factory:*``
    GitHub label literal, so it does not trip the AST label guard
    (``tests/test_labels.py`` — which also only scans ``src/void_furnace/``).
    """
    if not recent:
        return
    decision = recent[0].decision
    if decision == "budget-exceeded":
        st.error("⏸ Factory paused — budget exceeded")
    elif decision == "factory-paused-label":
        st.warning("⏸ Factory paused — pause label set on the repo")
    elif decision == "no-eligible-issues":
        # Count the consecutive trailing run of idle ticks for a legible
        # "how long has it been quiet" signal. recent is newest-first, so
        # walk from the front while the decision stays no-eligible-issues.
        idle_run = 0
        for t in recent:
            if t.decision != "no-eligible-issues":
                break
            idle_run += 1
        st.caption(f"💤 Idle — no eligible issues (last {idle_run} tick(s))")


def _render_graphical_view(
    graph: StateGraph,
    stages: tuple[IssueStage, ...],
    recent: tuple[TickDecision, ...],
    completions: tuple[RecentCompletion, ...] = (),
) -> None:
    """Graphical view — the factory's issue-state machine as a diagram (F2/F3/F5).

    Renders the canonical :class:`StateGraph` (built from ``labels.ALL_LABELS``
    plus the ``merged`` terminal + ``unknown`` sentinel) as a static
    ``st.graphviz_chart`` above the list-view dataframe, so the operator gets a
    glanceable "where is everything" topology of the issue lifecycle.

    F3 overlays the live picture onto that topology: each open issue's
    reconciled ``effective_state`` (the F1 join of issue + linked-PR labels +
    lock) is counted per node, so a node reads ``"needs-review (3)"`` when three
    issues sit there. Issues the factory can't classify pile up at the
    ``unknown`` sentinel and show their count — a real signal, not noise. Any
    node holding an issue whose issue/PR labels DISAGREE
    (:attr:`IssueStage.conflicted`) gets a conflict marker appended to its label
    so labeling drift is surfaced, never silently resolved.

    The edge-precise trail (#152) brings the diagram to life from ``recent``
    (newest-first tick history): :func:`flow_path.trail_edge_highlights`
    reconstructs each open issue's ACTUAL path from its per-issue transition
    ticks (resolving forks by look-ahead + current state, synthesizing the
    escalation step) and lights only the specific edges it took, with a
    recency gradient (most-recent brightest). This replaces the prior
    tag-keyed highlight that over-lit both branches of a fork and the
    ``implement`` chain. An overlay banner is rendered ABOVE the diagram when
    the most-recent tick's ``decision`` says the factory is paused /
    budget-exceeded / idle.

    The per-node count + conflicted-state set are computed HERE from the real
    ``stages`` (no mock of the ``IssueStage.effective_state`` boundary) and
    threaded into ``dot_source`` — this is the producer→consumer path the F3
    smoke gate exercises end-to-end. The ``dot`` is computed into a local first
    so an AppTest can capture the ``st.graphviz_chart`` call arg and assert the
    counts/markers/highlights landed on the right nodes/edges headlessly.

    Does NOT register an ``st_autorefresh`` — the single ``flow_page_refresh``
    key registered once in ``main()`` is the only one; re-registering it here
    would crash with ``StreamlitDuplicateElementKey``.
    """
    st.subheader("Factory state machine")
    # Overlay banner FIRST so the paused/idle state sits ABOVE the diagram.
    _render_overlay_banner(recent)
    # Per-node issue counts keyed on the reconciled effective_state (F1) —
    # Counter(...) over the real IssueStage rows, no boundary mock. dict() so
    # dot_source gets a plain mapping.
    counts: dict[str, int] = dict(Counter(s.effective_state for s in stages))
    # Bug 3a: fold recently-CLOSED terminal outcomes into the terminal node
    # counts so a closed issue (e.g. a triage REJECT) shows as `rejected (1)`
    # instead of vanishing. Open issues never occupy `rejected`/`merged`, so
    # this cannot double-count with the open-stage counts above.
    for completion in completions:
        terminal_state = _TERMINAL_GROUP_TO_STATE.get(completion.final_factory_group)
        if terminal_state is not None:
            counts[terminal_state] = counts.get(terminal_state, 0) + 1
    # Bridge the merge-transition gap: a just-merged issue leaves the (uncached)
    # open `stages` immediately, but `completions` is cached ~12s, so for a
    # brief window it's in NEITHER view and vanishes from the diagram (operator
    # report). A recent successful `auto-merge` tick whose issue is no longer
    # open AND not yet in completions is a just-merged issue -> count it on the
    # `merged` node until completions catches up. A REVERTED auto-merge re-opens
    # the issue (PR -> needs-fix), so it'd still be in `stages` and is excluded.
    open_nums = {s.issue_number for s in stages}
    completed_nums = {c.issue_number for c in completions}
    bridged: set[int] = {
        tick.issue_number
        for tick in recent
        if tick.action == "auto-merge"
        and tick.is_transition
        and tick.issue_number is not None
        and tick.issue_number not in open_nums
        and tick.issue_number not in completed_nums
    }
    if bridged:
        counts[MERGED_STATE] = counts.get(MERGED_STATE, 0) + len(bridged)
    # States holding >=1 conflicted issue (issue/PR labels disagree) get the
    # render-side conflict marker. frozenset for dot_source's signature.
    conflicted_states: frozenset[str] = frozenset(s.effective_state for s in stages if s.conflicted)
    # Edge-precise trail (#152): reconstruct each open issue's ACTUAL path from
    # its per-issue tick history so only the branch it took is lit — no more
    # over-lighting both fork branches or the implement chain.
    edge_highlights = _trail_edge_highlights(graph, stages, recent)
    # Cache the DOT generation (plan §8) — dict args -> sorted hashable items
    # for a stable cache key; graph/conflicted_states are hashable as-is.
    # Profile-aware validate annotation (Phase FP): thread the active profile's
    # judge count onto the validate edges so the diagram reflects robust (2) vs
    # local-only (1) -- guarded like the caption, since a transparency affordance
    # must never break the diagram (undeclared/fallback harness -> no badge).
    try:
        validate_judges: int | None = build_profile_summary().judge_count
    except Exception:  # noqa: BLE001 -- diagram must render even if the profile is unavailable
        validate_judges = None
    dot = _cached_dot_source(
        graph,
        tuple(sorted(counts.items())),
        tuple(sorted(edge_highlights.items())),
        conflicted_states,
        validate_judges,
    )
    st.graphviz_chart(dot, use_container_width=True)


def _render_model_provenance() -> None:
    """Per-step model/code provenance table under the diagram (transparency).

    Answers "what model + code runs each step" beside the topology: joins the
    static :data:`state_graph.STEP_PROVENANCE` (action -> role(s) + workflow
    module) with the LIVE harness config via
    :func:`model_provenance.build_provenance_rows`, which re-reads
    ``harness/CURRENT`` on every call -- so the table tracks a
    ``harness checkout`` without a UI restart and the caption doubles as a
    "which harness is live" indicator.

    Wrapped in a broad guard: this is a read-only transparency affordance, so a
    degraded harness (or any unexpected loader failure) must DOWNGRADE to a
    caption, never crash the Flow page. ``current()`` already never raises for a
    missing ``CURRENT``, but the bundled-prompts fallback path can, so the guard
    keeps the page resilient regardless.
    """
    try:
        version, rows = build_provenance_rows()
    except Exception as exc:  # noqa: BLE001 -- transparency widget must never break the page
        st.caption(f"⚠ models/code per step unavailable: {exc}")
        return
    st.caption(f"Models & code per step — active harness: **{version}**")
    # st.table (not st.dataframe): a small, fixed reference table reads better
    # rendered in full (no scroll/virtualization), and keeping it a distinct
    # element type avoids coupling the Flow page's dataframe count to this
    # widget (other sections assert on st.dataframe element counts).
    st.table(
        [
            {
                "Step": r.step,
                "Role": r.role,
                "Provider": r.provider,
                "Model": r.model,
                "Code": r.code,
            }
            for r in rows
        ]
    )


def _render_profile_summary() -> None:
    """Active factory-profile caption (Phase FP Step 5).

    The headline "which factory am I running" fact, above the deployed-version
    banner + per-step table: the profile ``name`` (``robust`` / ``local-only`` /
    …), its ``provider_class`` (``paid``/``local``), and the judges-per-validate-
    step count -- sourced from the assembled ``FactoryProfile`` via
    :func:`model_provenance.build_profile_summary` (re-reads ``harness/CURRENT``
    every call, so it tracks a ``harness checkout`` live).

    Wrapped in the same broad guard as the provenance table: a read-only
    transparency affordance must DOWNGRADE to a caption, never crash the Flow
    page. An undeclared/fallback harness shows ``(undeclared)``.
    """
    try:
        summary = build_profile_summary()
    except Exception as exc:  # noqa: BLE001 -- transparency widget must never break the page
        st.caption(f"⚠ factory profile unavailable: {exc}")
        return
    name = summary.name or "(undeclared)"
    st.caption(
        f"🏭 Factory profile: **{name}** — {summary.provider_class} · "
        f"{summary.judge_count} judge(s) per validate step"
    )


def _render_combined_transparency(config: Config) -> None:
    """Profile caption + deployed-version banner + per-step model/code table.

    Sits between the state-machine diagram and the activity feed so the
    operator can read "which factory + what is running where" right after
    seeing the topology, then scroll down to the live tick feed.
    """
    _render_profile_summary()
    render_deployed_version(config)
    _render_model_provenance()


#: How many tick lines the journal watcher shows inline (the rest live behind
#: the expander). Small so it reads as a glanceable feed, not a wall of text.
_JOURNAL_PREVIEW_N: int = 4
#: Cap for the expander's deeper window.
_JOURNAL_EXPANDED_N: int = 20


def _render_journal_watcher(
    recent: tuple[TickDecision, ...],
    stages: tuple[IssueStage, ...] = (),
) -> None:
    """Compact live feed of recent factory ticks (operator request).

    Renders the last few tick decisions inline so the operator can watch what
    the factory is doing under the hood — dispatches and idle reasons — without
    tailing ``journalctl``; an expander reveals a deeper window. ``recent`` is
    newest-first (``recent[0]`` is the most recent tick), so the feed reads
    top-down newest-first and new ticks appear at the top on each autorefresh.

    HEARTBEAT (operator report): tick rows are written at tick *end*, so during
    a multi-minute coder/validate run NO new row appears and the feed looks
    frozen — indistinguishable from a crash. So a heartbeat line is rendered
    first: when a role workflow holds the per-target lock (``active_run_id`` on
    some open stage) it reads "🔧 <role> running now on #<n>" so a long run is
    visibly distinct from a stall; otherwise it shows how long ago the last
    completed tick was. Renders nothing when there is neither tick history nor
    stages.
    """
    if not recent and not stages:
        return
    st.caption("Factory activity — recent ticks")
    # Heartbeat: a held per-target lock means a role is actively running (the
    # journal stays quiet for the run's duration but the factory is NOT stuck).
    now_utc = datetime.now(UTC)
    active = next((s for s in stages if s.active_run_id is not None), None)
    if active is not None:
        age_s = (
            _closed_age_seconds(active.most_recent_run_started_at, now_utc)
            if active.most_recent_run_started_at
            else None
        )
        running_for = f" (running {format_age(age_s)})" if age_s is not None else ""
        st.caption(
            f"🔧 {active.active_role or 'role'} running now on #{active.issue_number}"
            f"{running_for} — coder/validate runs take several minutes; the next "
            "tick row appears when the run completes."
        )
    elif recent:
        last_age = _closed_age_seconds(recent[0].ts, now_utc)
        if last_age is not None:
            st.caption(f"⏱ Last completed tick {format_age(last_age)} ago.")
    if not recent:
        return
    preview = recent[:_JOURNAL_PREVIEW_N]
    st.code("\n".join(format_tick_line(t) for t in preview), language=None)
    if len(recent) > _JOURNAL_PREVIEW_N:
        deeper = recent[:_JOURNAL_EXPANDED_N]
        with st.expander(f"More factory activity ({len(deeper)} ticks)"):
            st.code("\n".join(format_tick_line(t) for t in deeper), language=None)


def _render_list_view(stages: tuple[IssueStage, ...]) -> None:
    """List view — dataframe with one row per open issue + row-click to detail.

    Autorefresh is registered once at the top of ``main()`` (not here)
    so the same key isn't double-registered when both list + detail are
    on screen.
    """
    st.title("Flow")
    st.caption(f"{len(stages)} open issue(s)")

    if not stages:
        st.info("No open issues on the target repo.")
        return

    rows = [
        {
            "#": s.issue_number,
            "Title": truncate(s.title, 60),
            # "Stage"/"Group" route through the F1-reconciled effective
            # state (issue label + linked-PR label + active lock) so the
            # dataframe reflects the true lifecycle stage during the
            # review->merge span — when the factory:* label lives on the
            # PR and the issue is bare. The ⚠ suffix flags an issue/PR
            # label disagreement (F3 surfaces it on the diagram).
            "Stage": f"{s.effective_state} ⚠" if s.conflicted else s.effective_state,
            "Group": s.effective_group.value,
            "Active role": s.active_role or "",
            "fix_attempts": s.fix_attempts,
            "Age": format_age(s.current_label_age_seconds),
            "Status": _STATUS_EMOJI.get(s.current_label_status, "4⚪"),
            "Last tick": (s.last_tick_at or "")[:19],
        }
        for s in stages
    ]
    # Browse-only dataframe. We do NOT use ``on_select="rerun"`` here:
    # Streamlit 1.57 doesn't reliably register canvas-click events on a
    # keyless dataframe, but adding ``key=`` under our always-render
    # layout triggers StreamlitDuplicateElementKey on rerun. The
    # selectbox below is the reliable picker; the dataframe stays
    # browse-only. (Earlier attempts: commit 03a0352 dropped the key to
    # avoid the crash; hotfix 150e831 made selection persistent across
    # autorefresh -- but neither addressed the never-fires-on-first-
    # click path, which blocked M2 phase 1 substrate UAT 2026-05-25.)
    st.dataframe(
        rows,
        use_container_width=True,
        hide_index=True,
        # Operator-preferred column order. `column_order` also controls
        # VISIBILITY — `Group` and `fix_attempts` are intentionally omitted
        # here (still computed in `rows`, just not shown) to keep the table
        # focused; re-add either name to surface it.
        column_order=("#", "Age", "Stage", "Status", "Title", "Last tick", "Active role"),
    )

    # Picker selectbox — reliable replacement for dataframe row-click.
    # Drives ``st.session_state["flow_selected_issue"]`` which main()
    # reads to decide whether to render the detail view.
    choices: list[str] = ["(none)"] + [
        f"#{s.issue_number} — {truncate(s.title, 60)}" for s in stages
    ]
    picked = st.selectbox(
        "Open issue detail:",
        options=choices,
        index=0,
        key="flow_picker",
    )
    if picked == "(none)":
        st.session_state.pop("flow_selected_issue", None)
    else:
        try:
            issue_n = int(picked.split()[0].lstrip("#"))
        except (ValueError, IndexError):
            pass
        else:
            st.session_state["flow_selected_issue"] = issue_n


def _closed_age_seconds(closed_at_iso: str, now_utc: datetime) -> int | None:
    """Seconds between ``closed_at_iso`` and ``now_utc``; ``None`` on parse fail.

    GitHub closedAt values are RFC 3339 with a ``Z`` suffix
    (``"2026-05-29T21:08:47Z"``). ``datetime.fromisoformat`` handles
    these natively from Python 3.11+. Negative deltas (clock skew)
    clamp to ``0``. Empty / malformed strings return ``None``.
    """
    if not closed_at_iso:
        return None
    try:
        closed_at = datetime.fromisoformat(closed_at_iso.replace("Z", "+00:00"))
    except ValueError:
        return None
    delta = (now_utc - closed_at).total_seconds()
    return max(0, int(delta))


def _render_recently_completed(
    completions: tuple[RecentCompletion, ...],
    target_repo: str,
) -> None:
    """Render the Flow "Recently completed" section (#127).

    Surfaces the last N factory-touched closed issues so soak activity
    doesn't vanish from the page when triage rejects + closes them.
    Empty state (no recently-closed factory issues) keeps the section
    visible but says so — preferable to hiding it because the absence
    is itself a signal during soak.
    """
    st.markdown("---")
    st.subheader("Recently completed")
    if not completions:
        st.caption("No factory-touched issues recently closed.")
        return
    st.caption(f"Last {len(completions)} factory-touched issue(s), newest first")

    now_utc = datetime.now(UTC)
    rows = [
        {
            "#": c.issue_number,
            "Title": truncate(c.title, 60),
            "Outcome": _OUTCOME_EMOJI.get(c.final_factory_group, "5❓"),
            "Final label": c.final_factory_label,
            "Closed": format_age(_closed_age_seconds(c.closed_at, now_utc)) + " ago"
            if c.closed_at
            else "—",
            "Last role": c.last_factory_role or "—",
            "Iter": str(c.last_iteration_id) if c.last_iteration_id is not None else "—",
            "GitHub": f"https://github.com/{target_repo}/issues/{c.issue_number}",
        }
        for c in completions
    ]
    st.dataframe(
        rows,
        use_container_width=True,
        hide_index=True,
        column_config={
            "GitHub": st.column_config.LinkColumn(
                "GitHub",
                display_text="open ↗",
            ),
        },
    )


def _render_pr_comments_inline(
    config: Config,
    gh_runner: GhRunner,
    issue_number: int,
) -> None:
    """Render a compact 'PR Comments' panel for the issue's linked PR.

    Finds the PR via the coder's posted ``**PR:** #N`` reference on the
    issue, then renders the latest 10 PR comments inside a nested
    expander so the wall of factory-bot comments doesn't dominate the
    inline-detail view by default. The factory's triage/coder/critic/
    validator all post comments with a ``## Dark Factory <role>`` H2.
    """
    pr_number = gh_runner.get_pr_number_for_issue(config.target_repo, issue_number)
    if pr_number is None:
        st.markdown("**PR Comments**")
        st.caption("(no PR opened for this issue yet)")
        return
    pr_url = f"https://github.com/{config.target_repo}/pull/{pr_number}"
    comments: tuple[PrComment, ...] = gh_runner.get_pr_comments(
        config.target_repo, pr_number, limit=10
    )
    label = f"PR Comments — [#{pr_number}]({pr_url}) · {len(comments)} comment(s)"
    with st.expander(label, expanded=False):
        if not comments:
            st.caption("(no PR comments yet)")
            return
        for c in reversed(comments):
            st.markdown(f"**{c.author}** · `{c.created_at[:19]}`")
            # Per `feedback_external_content_prompt_injection`: only the
            # PARSED verdict + reason are rendered through the chip (the
            # helper html-escapes both); raw body still flows through
            # st.markdown's default escaping.
            parsed = parse_critic_comment(c.body)
            if (
                parsed.verdict in ("PASS", "NEEDS_FIX", "REJECT")
                and parsed.reason != "parse_failure"
            ):
                st.markdown(
                    verdict_chip(parsed.verdict, parsed.reason),
                    unsafe_allow_html=True,
                )
            st.markdown(c.body)
            st.markdown("")


def _render_operator_overrides(
    stage: IssueStage,
    config: Config,
    ledger: OperatorOverridesLedger,
) -> None:
    """Render the per-issue 'Operator overrides' nested expander.

    Break-glass framed (plan §D1): nested expander collapsed by default
    so the operator must click in to reveal the escalate control. The
    confirm button is disabled until the reason textarea has non-
    whitespace content (whitespace-bypass mitigation per plan §9 mirrors
    the server-side validator).
    """
    issue_n = stage.issue_number
    with st.expander("⚠️ Operator overrides", expanded=False):
        terminal = {
            "factory:needs-human",
            "factory:approved",
            "factory:closed",
        }
        current_label = (stage.stage_label or "").strip()
        if (not current_label) or current_label in terminal:
            st.markdown(
                "_Issue is already escalated / approved / closed — no override actions available._"
            )
            return

        reason = st.text_area(
            "Reason (required — explain why you're escalating)",
            key=f"overrides_reason_{issue_n}",
            height=80,
        )
        disabled = not bool(reason.strip())
        if st.button(
            "🚨 Escalate to needs-human",
            key=f"overrides_escalate_btn_{issue_n}",
            disabled=disabled,
        ):
            try:
                result = operator_actions.escalate_issue(
                    repo=config.target_repo,
                    issue_number=issue_n,
                    current_label=current_label,
                    reason=reason,
                    ledger=ledger,
                )
            except operator_actions.InvalidLabelTransitionError as exc:
                st.warning(f"Label transition rejected: {exc}")
            except operator_actions.EscalateError as exc:
                st.error(f"Escalation failed: {exc}")
            except ValueError as exc:
                st.error(f"Invalid reason: {exc}")
            else:
                st.success(
                    f"Escalated #{result.issue_number} to "
                    f"{result.new_label}. Ledger row {result.ledger_row_ulid}."
                )
                st.session_state.pop(f"overrides_reason_{issue_n}", None)


def _render_detail_view(
    stage: IssueStage,
    config: Config,
    gh_runner: GhRunner,
    ledger: OperatorOverridesLedger,
) -> None:
    """Detail view — inline expander below the list."""
    target_repo = config.target_repo
    gh_url = f"https://github.com/{target_repo}/issues/{stage.issue_number}"

    expander_label = f"#{stage.issue_number} — {truncate(stage.title, 70)}"
    with st.expander(expander_label, expanded=True):
        chips_html = stage_chip(stage.group)
        if stage.stage_label:
            chips_html += " " + label_badge(stage.stage_label)
        chips_html += " " + age_chip(
            stage.current_label_status,
            format_age(stage.current_label_age_seconds),
        )
        st.markdown(
            f"[Open on GitHub]({gh_url}) · {chips_html}",
            unsafe_allow_html=True,
        )

        # J6: read-only needs-human triage-judge verdict annotation. Shown
        # only when the J3 sweep has classified this issue (None for
        # non-needs-human or not-yet-swept issues -> render nothing). The
        # routing already happened server-side (J4/J5), so this is purely
        # informational -- no buttons/actions.
        verdict = stage.triage_verdict
        if verdict is not None:
            bucket = str(verdict.get("bucket", ""))
            confidence = float(verdict.get("confidence", 0.0))
            reasoning = str(verdict.get("reasoning", ""))
            st.markdown(f"**Triage verdict:** `{bucket}` · confidence {confidence:.2f}")
            if reasoning:
                st.caption(truncate(reasoning, 120))

        # Phase RG Step 5: read-only readiness-gate verdict annotation. Shown
        # only when the readiness gate recorded a (TRACTABLE) verdict for this
        # issue (None for escalated / not-yet-judged issues -> render nothing);
        # only accepted/intake issues carry one. The gate already routed
        # server-side, so this is purely informational -- no buttons/actions.
        # An "enriched" indicator is appended when the gate auto-enriched the
        # spec (readiness_enrichment marker present).
        readiness = stage.readiness_verdict
        if readiness is not None:
            r_bucket = str(readiness.get("bucket", ""))
            r_confidence = float(readiness.get("confidence", 0.0))
            r_reasoning = str(readiness.get("reasoning", ""))
            enriched_suffix = " · enriched" if stage.readiness_enrichment is not None else ""
            st.markdown(
                f"**Readiness verdict:** `{r_bucket}` · "
                f"confidence {r_confidence:.2f}{enriched_suffix}"
            )
            if r_reasoning:
                st.caption(truncate(r_reasoning, 120))

        st.markdown("**Run**")
        active_run_id = stage.active_run_id
        if active_run_id:
            st.markdown(
                f"`{active_run_id}` · **role:** `{stage.active_role}` · "
                f"**started:** `{stage.most_recent_run_started_at or '?'}`"
            )
            transcript_path = (
                config.runs_dir / active_run_id / "transcripts" / f"{stage.active_role}.log"
            )
            tail = tail_transcript(transcript_path)
            if tail is None:
                st.caption(f"(no transcript yet at `{transcript_path}`)")
            else:
                lines = "\n".join(tail.lines)
                if tail.partial_final:
                    lines += "\n... (writing)"
                st.code(lines or "(empty)", language="text")
        elif stage.most_recent_run_id:
            st.markdown(
                f"`{stage.most_recent_run_id}` (no active workflow) · "
                f"**started:** `{stage.most_recent_run_started_at or '?'}`"
            )
            rendered = False
            for role in ("validator", "coder", "triage"):
                transcript_path = (
                    config.runs_dir / stage.most_recent_run_id / "transcripts" / f"{role}.log"
                )
                tail = tail_transcript(transcript_path)
                if tail is not None:
                    st.markdown(f"**Role (inferred):** `{role}`")
                    lines = "\n".join(tail.lines)
                    st.code(lines or "(empty)", language="text")
                    rendered = True
                    break
            if not rendered:
                st.caption("(no transcript files found for this run)")
        else:
            st.caption("(no run history for this issue yet)")

        _render_pr_comments_inline(config, gh_runner, stage.issue_number)

        st.markdown("**Retry counters**")
        col1, col2, col3, col4 = st.columns(4)
        col1.metric("fix_attempts", stage.fix_attempts)
        for col, role in zip((col2, col3, col4), ("triage", "coder", "validator"), strict=True):
            count = stage.role_attempts.get(role, 0)
            if count >= 2:
                col.metric(f"{role}_attempts", count, delta_color="inverse")
            else:
                col.metric(f"{role}_attempts", count, delta_color="off")
        if any(c >= 2 for c in stage.role_attempts.values()):
            st.warning("Approaching DLQ escalation (role count >= 2).")

        # Rendered LAST so the low-prominence break-glass expander
        # doesn't dominate the visual stack above the transcript /
        # PR comments. Per plan §D1.
        _render_operator_overrides(stage, config, ledger)


def main() -> None:
    config = Config.from_env()
    gh_runner = GhRunner()
    ledger = get_operator_ledger(config)

    render_pause_banner(ledger)

    stages = collect_issue_stages(config, gh_runner)

    # ONE autorefresh per page render -- key MUST NOT be re-registered
    # inside any helper. Faster cadence when a detail is open (live
    # transcript tail benefits from 5s); 15s otherwise to be kind to gh
    # rate limits.
    selected = st.session_state.get("flow_selected_issue")
    refresh_interval = 5_000 if selected is not None else 15_000
    st_autorefresh(interval=refresh_interval, key="flow_page_refresh")

    # Graphical state-machine diagram (F2/F3/F5) — rendered at the top of the
    # Flow content, ABOVE the list view, so the operator sees the lifecycle
    # topology (with per-node counts overlaid from the same ``stages`` the
    # dataframe uses, recently-fired edges highlighted, and a paused/idle/
    # budget overlay) before scanning the per-issue dataframe.
    # build_state_graph() is a cheap pure call; fine to rebuild each render.
    # The tick read is cached (short TTL) so it isn't re-parsed every refresh.
    graph = build_state_graph()
    recent = _cached_recent_decisions(config.ticks_path, _RECENT_TICKS_K)
    # Fetch recently-closed completions up front (cached) so the graphic can
    # fold terminal outcomes (rejected/merged) into its node counts (Bug 3a)
    # AND the "Recently completed" section below can reuse the same result.
    completions = _cached_recent_completions(config.target_repo, config, gh_runner)
    _render_graphical_view(graph, stages, recent, completions)
    _render_combined_transparency(config)

    # Journal watcher — a compact live feed of recent ticks under the diagram,
    # so the operator can see what the factory is doing under the hood. ``stages``
    # drives the heartbeat (a held lock => a role is running now).
    _render_journal_watcher(recent, stages)

    _render_list_view(stages)

    selected = st.session_state.get("flow_selected_issue")
    if selected is not None:
        match = next((s for s in stages if s.issue_number == selected), None)
        if match is None:
            st.session_state.pop("flow_selected_issue", None)
        else:
            _render_detail_view(match, config, gh_runner, ledger)

    # "Recently completed" section (#127) — surfaces issues the factory
    # has closed so soak/triage activity doesn't disappear from the
    # page when issues transition out of `open` state. Rendered last
    # so the operator scrolls past current activity to see history.
    # ``completions`` was fetched once up front (cached) and reused here.
    _render_recently_completed(completions, config.target_repo)


# `url_path=""` makes Flow the default route (`/`). The Operator and
# Health url_paths match the prior file-based routes so existing
# bookmarks / wiki links keep working.
#
# Page paths are absolute (resolved against `__file__`) so the harness
# in `tests/ui/test_flow_escalate_button.py` -- which loads this module
# via `importlib.util.spec_from_file_location` from a tempfile-based
# Streamlit AppTest -- resolves `pages/*.py` correctly. Relative paths
# would resolve against the entry-point tempfile, not against
# `src/void_furnace_ui/`.
_PAGES_DIR = Path(__file__).resolve().parent / "pages"
_pages = [
    st.Page(main, title="Flow", url_path="", default=True),
    st.Page(str(_PAGES_DIR / "1_Operator.py"), title="Operator", url_path="Operator"),
    st.Page(str(_PAGES_DIR / "2_Health.py"), title="Health", url_path="Health"),
    st.Page(str(_PAGES_DIR / "3_Benchmarks.py"), title="Benchmarks", url_path="Benchmarks"),
    st.Page(
        str(_PAGES_DIR / "4_Autoresearch.py"),
        title="Autoresearch",
        url_path="Autoresearch",
    ),
    st.Page(
        str(_PAGES_DIR / "5_Model_Dialog.py"),
        title="Model Dialog",
        url_path="ModelDialog",
    ),
]
st.navigation(_pages).run()
