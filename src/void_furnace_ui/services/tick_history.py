"""Chronological tick-decision reader for the Flow graph (Phase F F4).

Returns the last K rows of ``ticks.jsonl`` in newest-first order so the
F5 renderer can highlight the edges that fired most recently. This
COMPLEMENTS ``flow_state._read_last_ticks``, which keeps only the LAST
row per ``issue_number`` (a per-issue dedup): that dedup loses both the
file ordering and the idle/noop rows, so it cannot answer "which
transitions fired most recently across the whole factory". This module
keeps the last K rows in FILE order (the producer appends, so file order
== chronological order), with NO per-issue dedup.

The producer is ``orchestrator._emit_tick_row``
(``src/void_furnace/orchestrator.py``). Its row schema (verified against
that function):

  - Mandatory: ``ts`` / ``action`` / ``decision`` / ``duration_ms``.
  - Optional: ``issue_number`` / ``run_id`` / ``iteration_id`` /
    ``auto_merge_outcome`` / ``harness_version_id`` (each omitted when
    absent, never written as null).

EDGE-MAPPING NOTE (the F0 schema correction, carried forward): the
``action`` field is the transition EDGE TAG, NOT ``decision``. A
successful transition carries ``action`` in
``state_graph.TRANSITION_ACTIONS`` (``triage`` / ``implement`` /
``validate`` / ``fix-pr`` / ``auto-merge``) AND ``decision ==
"dispatched"``. An idle tick carries ``action`` in ``{noop, paused}`` and
an idle ``decision``. So :class:`TickDecision` MUST expose BOTH ``action``
and ``decision`` -- F5 maps a tick to a ``StateGraph`` edge by the rule
"fired when ``decision == 'dispatched'``, edge tag is ``action``".

This module is pure reading + parsing: NO ``gh``, NO state.db, NO I/O
beyond reading the given path -- and it MUST NOT import streamlit
(enforced by ``tests/test_void_furnace_ui/test_no_streamlit_in_services.py``).
The ``@st.cache_data`` caching the plan mentions is applied at the F5
``app.py`` CALL SITE, not here.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TickDecision:
    """One tick row, normalized to the fields the Flow graph needs.

    ``action`` is the transition edge tag (one of
    ``state_graph.TRANSITION_ACTIONS`` for a dispatched transition, else
    ``noop`` / ``paused`` for an idle tick). ``decision`` is
    ``"dispatched"`` for a transition and an idle decision otherwise.
    BOTH are exposed because the edge identity needs ``action`` while the
    "did it fire?" test needs ``decision`` -- see the module docstring's
    EDGE-MAPPING NOTE.

    ``issue_number`` / ``iteration_id`` are ``None`` when the producer
    omitted the field (idle ticks have no issue; ticks outside an open
    iteration have no ``iteration_id``).
    """

    ts: str
    action: str
    decision: str
    issue_number: int | None
    iteration_id: int | None

    @property
    def is_transition(self) -> bool:
        """True when this row marks a successful dispatched transition.

        Returns ``decision == "dispatched"`` only. The companion check --
        whether ``action`` is one of ``state_graph.TRANSITION_ACTIONS`` --
        is deliberately NOT done here so this module does not duplicate
        ``state_graph``'s edge vocabulary; F5 combines this property with
        ``action in TRANSITION_ACTIONS`` to resolve the concrete edge. In
        practice the producer only writes ``decision == "dispatched"`` on
        rows whose ``action`` is a real transition, so this property is a
        sufficient "an edge fired" signal for highlighting.
        """
        return self.decision == "dispatched"


def _coerce_str(value: object) -> str:
    """Return ``value`` if it's a ``str``, else ``""`` (flow_state style).

    Mirrors ``flow_state._read_last_ticks``'s coercion discipline: a
    missing or non-string field degrades to the empty string rather than
    raising.
    """
    return value if isinstance(value, str) else ""


def _coerce_int_or_none(value: object) -> int | None:
    """Return ``value`` as ``int`` when it's an ``int``, else ``None``.

    The producer writes ``issue_number`` / ``iteration_id`` as ints (or
    omits them). A ``bool`` is rejected even though ``bool`` is an ``int``
    subclass, so a stray ``true`` can't masquerade as issue ``1``.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return None


def recent_decisions(ticks_path: Path, k: int) -> tuple[TickDecision, ...]:
    """Return the last ``k`` tick rows of ``ticks_path``, newest-first.

    The file is append-only, so the LAST ``k`` lines are the most recent
    ``k`` ticks; they are returned reversed so index 0 is the newest row.
    Unlike ``flow_state._read_last_ticks`` there is NO per-issue dedup --
    every row (including ``noop`` / ``paused`` idle ticks) is kept so F5
    sees true chronological edge recency.

    Null-tolerance (mirrors ``_read_last_ticks``): a missing file or an
    ``OSError`` while reading degrades to ``()``; a malformed (non-JSON)
    line is skipped; a non-dict JSON row is skipped. Mandatory ``ts`` /
    ``action`` / ``decision`` are coerced to ``""`` when absent or
    non-string rather than dropping the row, matching the producer's
    "field present but malformed" handling in ``flow_state``.
    ``issue_number`` / ``iteration_id`` coerce to ``int`` or ``None``.

    ``k <= 0`` returns ``()``; ``k`` larger than the row count returns all
    rows. Reading the whole file and slicing the last ``k`` matches
    ``_read_last_ticks``'s read-whole-file approach -- no reverse-seek.
    """
    if k <= 0:
        return ()
    if not ticks_path.exists():
        return ()
    try:
        raw = ticks_path.read_text(encoding="utf-8")
    except OSError as exc:
        logger.warning(
            "tick_history.ticks_read_failed",
            extra={"path": str(ticks_path), "error": str(exc)},
        )
        return ()

    rows: list[TickDecision] = []
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict):
            continue
        rows.append(
            TickDecision(
                ts=_coerce_str(row.get("ts")),
                action=_coerce_str(row.get("action")),
                decision=_coerce_str(row.get("decision")),
                issue_number=_coerce_int_or_none(row.get("issue_number")),
                iteration_id=_coerce_int_or_none(row.get("iteration_id")),
            )
        )

    # Last k rows in file order, then reversed so index 0 is the newest.
    last_k = rows[-k:]
    last_k.reverse()
    return tuple(last_k)


def format_tick_line(decision: TickDecision) -> str:
    """One-line human-readable summary of a tick for the Flow journal watcher.

    A transition tick (``decision == "dispatched"``) renders as
    ``"HH:MM:SS  dispatch <action> #<issue>"``; an idle/global tick renders as
    ``"HH:MM:SS  idle: <reason>"`` (the ``decision`` field is the idle reason;
    ``action`` is ``noop`` / ``paused``). ``ts`` is sliced to a wall-clock
    time when it looks like an ISO timestamp (``...THH:MM:SS...``), else passed
    through verbatim. Kept here (streamlit-free) so it is unit-testable apart
    from the ``app.py`` rendering.
    """
    ts = decision.ts
    when = ts[11:19] if len(ts) >= 19 and ts[10:11] == "T" else ts
    issue = f" #{decision.issue_number}" if decision.issue_number is not None else ""
    if decision.is_transition:
        return f"{when}  dispatch {decision.action}{issue}".rstrip()
    reason = decision.decision or decision.action or "idle"
    return f"{when}  idle: {reason}{issue}".rstrip()
