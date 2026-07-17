"""Pure-Python render helpers for the Phase 1.7 operator UI pages.

Every function in this module returns an HTML string (or plain text)
and is testable WITHOUT importing streamlit. Page files call these
via `st.markdown(..., unsafe_allow_html=True)`.

Kept thin so page files don't grow inline HTML soup -- and so the
chip-color contract is single-sourced. Adding a new `LabelGroup` value
upstream requires extending `_GROUP_STYLES` here; the unit-test sweep
asserts every group has a style.
"""

from __future__ import annotations

import html
from typing import Final

from void_furnace.labels import LabelGroup

# ---------------------------------------------------------------------------
# Color palette for the stage chips.
#
# Per Phase 1.7 spec § U2 / `_render.py` helpers:
#   INTAKE            blue
#   IN_FLIGHT         amber
#   TERMINAL_OK       green
#   NEEDS_RETRY       orange
#   TERMINAL_REJECTED gray
#   ESCALATION        red
#
# Colors chosen for accessible contrast on a white background; values
# are inline-styled so the chip renders identically across Streamlit
# themes (light/dark) without depending on a CSS class injection.
# ---------------------------------------------------------------------------

_GROUP_STYLES: Final[dict[LabelGroup, tuple[str, str]]] = {
    # (background, text-color)
    LabelGroup.INTAKE: ("#1e88e5", "#ffffff"),  # blue
    LabelGroup.IN_FLIGHT: ("#f59e0b", "#1f2937"),  # amber
    LabelGroup.TERMINAL_OK: ("#16a34a", "#ffffff"),  # green
    LabelGroup.NEEDS_RETRY: ("#ea580c", "#ffffff"),  # orange
    LabelGroup.TERMINAL_REJECTED: ("#6b7280", "#ffffff"),  # gray
    LabelGroup.ESCALATION: ("#dc2626", "#ffffff"),  # red
    LabelGroup.UNLABELED: ("#9ca3af", "#1f2937"),  # light gray — neutral, not a real state
}

# Per-label badge background (smaller chip beside the title, used by
# detail views to disambiguate when the operator wants to see the raw
# label rather than the group).
_LABEL_BADGE_BG: Final[str] = "#e5e7eb"
_LABEL_BADGE_FG: Final[str] = "#1f2937"


def stage_chip(group: LabelGroup) -> str:
    """Return an HTML chip span for a `LabelGroup`.

    Output shape (whitespace exact -- tests assert exact equality):

        <span style="display:inline-block;padding:2px 8px;border-radius:10px;
        background:#1e88e5;color:#ffffff;font-size:0.85em;font-weight:600;">
        intake</span>

    The render is intentionally inline-styled (no external CSS) so the
    chip looks the same regardless of Streamlit theme.
    """
    bg, fg = _GROUP_STYLES[group]
    # The group's `.value` is the lowercased lifecycle name from the
    # StrEnum (e.g. "in-flight"); safe to embed without escaping but
    # we escape defensively in case the enum gains a value with HTML
    # metacharacters later.
    label_text = html.escape(group.value)
    return (
        f'<span style="display:inline-block;padding:2px 8px;border-radius:10px;'
        f'background:{bg};color:{fg};font-size:0.85em;font-weight:600;">'
        f"{label_text}</span>"
    )


def label_badge(label: str) -> str:
    """Return a smaller HTML chip span for a single `factory:*` label.

    `label` is HTML-escaped before insertion -- it is operator-derived
    via `st.multiselect` (Submit page) and could in principle be any
    string if a misuse bypassed the multiselect options.
    """
    safe = html.escape(label)
    return (
        f'<span style="display:inline-block;padding:1px 6px;border-radius:8px;'
        f"background:{_LABEL_BADGE_BG};color:{_LABEL_BADGE_FG};"
        f'font-size:0.75em;font-family:monospace;">'
        f"{safe}</span>"
    )


def heartbeat_color(age_s: int | None) -> str:
    """Map heartbeat age in seconds to a foreground color string.

    Mirrors the green/orange/red thresholds in `scripts/_dashboard.sh`
    so the Streamlit Health page and the shell dashboard agree byte-
    for-byte on what counts as fresh / stale / very stale.

    Returns:
        - "gray"   when `age_s is None` (no heartbeat file yet).
        - "green"  when `age_s <= 120` (fresh).
        - "orange" when `120 < age_s <= 600` (stale, but not alarming).
        - "red"    when `age_s > 600` (very stale -- likely a wedge).
    """
    if age_s is None:
        return "gray"
    if age_s <= 120:
        return "green"
    if age_s <= 600:
        return "orange"
    return "red"


_AGE_CHIP_COLORS: Final[dict[str, str]] = {
    "green": "#16a34a",
    "yellow": "#ca8a04",
    "red": "#dc2626",
    "none": "#9ca3af",
}


def age_chip(status: str, age_text: str) -> str:
    """Return an HTML chip span for a dwell-age + status indicator.

    ``status`` is one of ``green`` / ``yellow`` / ``red`` / ``none``
    (returned by ``_dwell.compute_status``); unknown statuses fall back
    to the gray "none" color so a future status value doesn't crash
    the chip render.

    ``age_text`` is HTML-escaped before insertion (it's controlled by
    ``_dwell.format_age`` -- a digit string -- but escaping defensively
    keeps the helper safe if a future caller passes operator-supplied
    text).
    """
    color = _AGE_CHIP_COLORS.get(status, _AGE_CHIP_COLORS["none"])
    safe = html.escape(age_text)
    return (
        f'<span style="display:inline-block;padding:2px 8px;border-radius:10px;'
        f'background:{color};color:#ffffff;font-size:0.85em;font-weight:600;">'
        f"{safe}</span>"
    )


_VERDICT_CHIP_COLORS: Final[dict[str, str]] = {
    "PASS": "#16a34a",  # green - matches stage_chip TERMINAL_OK
    "NEEDS_FIX": "#ca8a04",  # yellow - matches age_chip yellow
    "REJECT": "#dc2626",  # red - matches stage_chip ESCALATION
}

# Neutral gray fallback for unknown verdict tokens. Matches the
# `_AGE_CHIP_COLORS["none"]` value so a future verdict that slips past
# the parser's allow-list lands on the same gray the operator already
# associates with "no signal" rather than crashing the render.
_VERDICT_CHIP_NEUTRAL: Final[str] = "#9ca3af"


def verdict_chip(verdict: str, reason: str = "") -> str:
    """Return an HTML chip span for a parsed critic verdict.

    ``verdict`` is one of ``PASS`` / ``NEEDS_FIX`` / ``REJECT``
    (produced by ``void_furnace.critic_parse.parse_critic_comment``).
    Unknown verdicts fall back to the gray neutral color so a future
    verdict value doesn't crash the render.

    ``reason`` (optional) is rendered inline beside the chip in smaller
    text when non-empty. HTML-escaped before insertion so a malicious
    or accidentally-HTML-shaped reason cannot inject markup. The
    parameter defaults to ``""`` so the helper stays backward-compatible
    with single-arg callers.

    Color contract (matches the existing stage/age chip palette so the
    operator's color memory carries across panels):
      - PASS      green   #16a34a  (matches TERMINAL_OK)
      - NEEDS_FIX yellow  #ca8a04  (matches age_chip yellow)
      - REJECT    red     #dc2626  (matches ESCALATION)

    Per ``prompts/critic.md:77``: the canonical critic verdict values
    are exactly ``{PASS, NEEDS_FIX, REJECT}`` -- no other value should
    arrive here unless the parser returns the parse_failure fallback
    (which the caller is expected to filter before invoking this).

    The verdict text is rendered as a ``<code>``-styled monospace token
    so it stands out visually from prose. Returns an HTML string;
    callers render via ``st.markdown(..., unsafe_allow_html=True)``.
    """
    color = _VERDICT_CHIP_COLORS.get(verdict, _VERDICT_CHIP_NEUTRAL)
    safe_verdict = html.escape(verdict)
    chip = (
        f'<span style="display:inline-block;padding:2px 8px;border-radius:10px;'
        f"background:{color};color:#ffffff;font-size:0.85em;font-weight:600;"
        f'font-family:monospace;">'
        f"{safe_verdict}</span>"
    )
    if reason:
        safe_reason = html.escape(reason)
        chip += f' <span style="font-size:0.85em;color:#6b7280;">{safe_reason}</span>'
    return chip


def truncate(s: str, max_len: int) -> str:
    """Return `s` truncated to `max_len` chars with `…` ellipsis on overflow.

    `max_len` MUST be >= 1; the ellipsis itself counts toward the
    budget, so callers asking for `truncate(s, 5)` on a 10-char string
    receive 4 chars + `…` for a total of 5.

    Inputs <= `max_len` are returned unchanged (no trailing ellipsis).
    Negative or zero `max_len` raises `ValueError` -- the call site is
    almost certainly buggy.
    """
    if max_len < 1:
        raise ValueError(f"max_len must be >= 1, got {max_len}")
    if len(s) <= max_len:
        return s
    # Reserve 1 char for the ellipsis. If max_len == 1, the result is
    # just the ellipsis itself.
    if max_len == 1:
        return "…"
    return s[: max_len - 1] + "…"
