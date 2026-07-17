"""Expected label-dwell budgets + stuck-status computation.

Each ``factory:*`` lifecycle label has a (yellow, red) age budget in
seconds. A budget of ``None`` means the label is terminal or
operator-controlled -- the chip renders gray ("we don't track this
state's age").

Per the iter-2 design: the budgets are deliberately loose. The chip
exists to surface OBVIOUS wedges (an issue stuck in `triaging` for
30 minutes signals the orchestrator isn't picking it up), not to nag
on noisy 5-minute fluctuations. Tighter SLOs belong in operator
dashboards on top of the same ``label_transitions`` table.
"""

from __future__ import annotations

from typing import Final, Literal

from void_furnace.labels import (
    ACCEPTED,
    APPROVED,
    IN_PROGRESS,
    NEEDS_FIX,
    NEEDS_HUMAN,
    NEEDS_REVIEW,
    PAUSED,
    REFINING,
    REJECTED,
    TRIAGING,
)

# (yellow_threshold_seconds, red_threshold_seconds) per label. ``None``
# means no budget (terminal or operator-controlled state); the UI
# renders these as gray "—".
EXPECTED_DWELL_SECONDS: Final[dict[str, tuple[int, int] | None]] = {
    TRIAGING: (900, 1800),  # 15min / 30min
    ACCEPTED: (1200, 2400),  # 20min / 40min
    REFINING: (900, 1800),  # 15min / 30min -- automated readiness enrichment (RG); should be quick
    IN_PROGRESS: (900, 1800),  # 15min / 30min
    NEEDS_REVIEW: (900, 1800),  # 15min / 30min
    NEEDS_FIX: (1200, 2400),  # 20min / 40min
    APPROVED: (900, 1800),  # 15min / 30min
    NEEDS_HUMAN: None,
    REJECTED: None,
    PAUSED: None,
}

Status = Literal["green", "yellow", "red", "none"]


def compute_status(label: str | None, age_seconds: int | None) -> Status:
    """Map ``(label, age_seconds)`` to a UI status.

    Returns one of:
      - ``"none"`` -- no current label, no age data, label has no
        budget (terminal/operator-controlled), or label is unknown.
      - ``"green"`` -- ``age < yellow_threshold``.
      - ``"yellow"`` -- ``yellow_threshold <= age < red_threshold``.
      - ``"red"`` -- ``age >= red_threshold``.

    Unknown labels (anything not in ``EXPECTED_DWELL_SECONDS``) return
    ``"none"`` so the UI doesn't generate spurious alarms for
    hand-applied operator labels.
    """
    if label is None or age_seconds is None:
        return "none"
    budget = EXPECTED_DWELL_SECONDS.get(label)
    if budget is None:
        return "none"
    yellow, red = budget
    if age_seconds < yellow:
        return "green"
    if age_seconds < red:
        return "yellow"
    return "red"


def format_age(seconds: int | None) -> str:
    """Format an age in seconds as a compact human-readable string.

    Examples:
      ``0`` -> ``"0s"``
      ``125`` -> ``"2m 05s"``
      ``3700`` -> ``"1h 1m"``
      ``None`` -> ``"—"``

    Seconds get an explicit two-digit zero-pad (``2m 05s``) so the
    column aligns visually; hours roll over to ``XhYm`` (no seconds
    shown) since at the hour scale the chip is already deep into red.
    """
    if seconds is None:
        return "—"
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        m, s = divmod(seconds, 60)
        return f"{m}m {s:02d}s"
    h, rem = divmod(seconds, 3600)
    m = rem // 60
    return f"{h}h {m}m"
