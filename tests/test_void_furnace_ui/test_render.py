"""Unit tests for `void_furnace_ui._render` (pure-Python helpers).

Asserts exact HTML output for `stage_chip` per `LabelGroup` value and
boundary cases for `truncate`. No streamlit import.
"""

from __future__ import annotations

import pytest

from void_furnace.labels import LabelGroup
from void_furnace_ui._render import (
    age_chip,
    heartbeat_color,
    label_badge,
    stage_chip,
    truncate,
    verdict_chip,
)

# ---------------------------------------------------------------------------
# stage_chip
# ---------------------------------------------------------------------------


def test_stage_chip_intake_exact_html() -> None:
    """Snapshot of INTAKE chip; catches any palette / shape drift."""
    out = stage_chip(LabelGroup.INTAKE)
    assert out == (
        '<span style="display:inline-block;padding:2px 8px;border-radius:10px;'
        'background:#1e88e5;color:#ffffff;font-size:0.85em;font-weight:600;">'
        "intake</span>"
    )


def test_stage_chip_in_flight_exact_html() -> None:
    out = stage_chip(LabelGroup.IN_FLIGHT)
    assert out == (
        '<span style="display:inline-block;padding:2px 8px;border-radius:10px;'
        'background:#f59e0b;color:#1f2937;font-size:0.85em;font-weight:600;">'
        "in-flight</span>"
    )


def test_stage_chip_terminal_ok_exact_html() -> None:
    out = stage_chip(LabelGroup.TERMINAL_OK)
    assert out == (
        '<span style="display:inline-block;padding:2px 8px;border-radius:10px;'
        'background:#16a34a;color:#ffffff;font-size:0.85em;font-weight:600;">'
        "terminal-ok</span>"
    )


def test_stage_chip_needs_retry_exact_html() -> None:
    out = stage_chip(LabelGroup.NEEDS_RETRY)
    assert out == (
        '<span style="display:inline-block;padding:2px 8px;border-radius:10px;'
        'background:#ea580c;color:#ffffff;font-size:0.85em;font-weight:600;">'
        "needs-retry</span>"
    )


def test_stage_chip_terminal_rejected_exact_html() -> None:
    out = stage_chip(LabelGroup.TERMINAL_REJECTED)
    assert out == (
        '<span style="display:inline-block;padding:2px 8px;border-radius:10px;'
        'background:#6b7280;color:#ffffff;font-size:0.85em;font-weight:600;">'
        "terminal-rejected</span>"
    )


def test_stage_chip_escalation_exact_html() -> None:
    out = stage_chip(LabelGroup.ESCALATION)
    assert out == (
        '<span style="display:inline-block;padding:2px 8px;border-radius:10px;'
        'background:#dc2626;color:#ffffff;font-size:0.85em;font-weight:600;">'
        "escalation</span>"
    )


def test_stage_chip_covers_every_label_group() -> None:
    """Parity guard -- a new LabelGroup value MUST get a chip style."""
    for group in LabelGroup:
        # Must not raise KeyError on any enum value.
        out = stage_chip(group)
        assert group.value in out, f"chip for {group!r} missing its value text: {out!r}"


# ---------------------------------------------------------------------------
# label_badge
# ---------------------------------------------------------------------------


def test_label_badge_renders_plain_label() -> None:
    out = label_badge("factory:in-progress")
    assert "factory:in-progress" in out
    assert "monospace" in out  # font-family
    assert out.startswith("<span")
    assert out.endswith("</span>")


def test_label_badge_escapes_html_in_label() -> None:
    """Defense in depth -- if an unexpected `<script>` lands in the label
    set, the badge must NOT inject it raw."""
    out = label_badge("<script>alert(1)</script>")
    assert "<script>" not in out
    assert "&lt;script&gt;" in out


# ---------------------------------------------------------------------------
# truncate
# ---------------------------------------------------------------------------


def test_truncate_shorter_than_max_returned_unchanged() -> None:
    assert truncate("hello", 10) == "hello"


def test_truncate_equal_to_max_returned_unchanged() -> None:
    assert truncate("hello", 5) == "hello"


def test_truncate_longer_than_max_clipped_with_ellipsis() -> None:
    # 10 chars, max 5 -> 4 chars + "…" = 5 chars
    out = truncate("abcdefghij", 5)
    assert out == "abcd…"
    assert len(out) == 5


def test_truncate_max_one_returns_only_ellipsis() -> None:
    # Edge case: max_len == 1 leaves no room for any prefix.
    out = truncate("abcdef", 1)
    assert out == "…"


def test_truncate_empty_string_unchanged() -> None:
    assert truncate("", 5) == ""


def test_truncate_invalid_max_len_raises() -> None:
    with pytest.raises(ValueError):
        truncate("abc", 0)
    with pytest.raises(ValueError):
        truncate("abc", -1)


# ---------------------------------------------------------------------------
# heartbeat_color
#
# Thresholds mirror `scripts/_dashboard.sh` (green ≤120s, orange ≤600s, red
# otherwise; gray when the heartbeat file is missing). Each branch + each
# boundary value is exercised so a future threshold tweak shows up as a
# concrete test diff rather than a silent behavior change.
# ---------------------------------------------------------------------------


def test_heartbeat_color_none_returns_gray() -> None:
    """When `age_s is None` (heartbeat file missing) the color is gray."""
    assert heartbeat_color(None) == "gray"


def test_heartbeat_color_fresh_under_120s() -> None:
    """Fresh range: 0..120 inclusive returns green (the dashboard's ≤120 rule)."""
    assert heartbeat_color(0) == "green"
    assert heartbeat_color(60) == "green"
    assert heartbeat_color(120) == "green"  # upper boundary of green


def test_heartbeat_color_stale_120_to_600s() -> None:
    """Stale range: 121..600 inclusive returns orange (≤600 but >120)."""
    assert heartbeat_color(121) == "orange"  # first second past green
    assert heartbeat_color(300) == "orange"
    assert heartbeat_color(600) == "orange"  # upper boundary of orange


def test_heartbeat_color_very_stale_over_600s() -> None:
    """Very stale range: >600 returns red."""
    assert heartbeat_color(601) == "red"  # first second past orange
    assert heartbeat_color(99_999) == "red"


# ---------------------------------------------------------------------------
# age_chip
# ---------------------------------------------------------------------------


def test_age_chip_green_color() -> None:
    out = age_chip("green", "1m 30s")
    assert "#16a34a" in out
    assert "1m 30s" in out


def test_age_chip_yellow_color() -> None:
    out = age_chip("yellow", "15m 0s")
    assert "#ca8a04" in out
    assert "15m 0s" in out


def test_age_chip_red_color() -> None:
    out = age_chip("red", "1h 5m")
    assert "#dc2626" in out


def test_age_chip_none_falls_back_to_gray() -> None:
    out = age_chip("none", "—")
    assert "#9ca3af" in out


def test_age_chip_unknown_status_falls_back_to_gray() -> None:
    """A future status value (e.g. 'orange') falls back to gray rather
    than crashing the render -- defensive forward compat."""
    out = age_chip("orange-mystery-future", "x")
    assert "#9ca3af" in out


def test_age_chip_escapes_age_text() -> None:
    """Defensive: age text is HTML-escaped (controlled today, but
    callers may pass operator strings in future).
    """
    out = age_chip("green", "<script>")
    assert "<script>" not in out
    assert "&lt;script&gt;" in out


# ---------------------------------------------------------------------------
# verdict_chip
#
# Verdict chips render parsed critic verdicts inline above each PR comment
# on the Flow detail view (R3). Color contract is shared with stage_chip /
# age_chip so the operator's color memory carries across panels:
#   PASS      green   #16a34a  (TERMINAL_OK)
#   NEEDS_FIX yellow  #ca8a04  (age_chip yellow)
#   REJECT    red     #dc2626  (ESCALATION)
# Unknown verdicts fall back to a neutral gray (#9ca3af) to keep render
# safe against future parser tokens.
# ---------------------------------------------------------------------------


def test_verdict_chip_pass_returns_green_html() -> None:
    """PASS chip uses the green TERMINAL_OK color and contains the token."""
    out = verdict_chip("PASS")
    assert "PASS" in out
    assert "#16a34a" in out


def test_verdict_chip_needs_fix_returns_yellow_html() -> None:
    """NEEDS_FIX chip uses the yellow age-chip color and contains the token."""
    out = verdict_chip("NEEDS_FIX")
    assert "NEEDS_FIX" in out
    assert "#ca8a04" in out


def test_verdict_chip_reject_returns_red_html() -> None:
    """REJECT chip uses the red ESCALATION color and contains the token."""
    out = verdict_chip("REJECT")
    assert "REJECT" in out
    assert "#dc2626" in out


def test_verdict_chip_unknown_returns_gray_neutral() -> None:
    """A future verdict token (e.g. 'MAYBE') falls back to neutral gray
    rather than crashing the render -- defensive forward compat that
    matches the age_chip 'unknown -> gray' pattern."""
    out = verdict_chip("MAYBE")
    assert "MAYBE" in out
    assert "#9ca3af" in out


def test_verdict_chip_with_reason_renders_reason_text() -> None:
    """When `reason` is non-empty, it renders inline beside the chip."""
    out = verdict_chip("PASS", reason="all gates green")
    assert "all gates green" in out
    assert "PASS" in out
    assert "#16a34a" in out


def test_verdict_chip_html_escapes_reason() -> None:
    """Defense in depth: the reason is HTML-escaped before insertion --
    a malicious or accidentally-HTML-shaped reason cannot inject raw
    markup into the page.
    """
    out = verdict_chip("PASS", reason="<script>bad</script>")
    assert "<script>bad</script>" not in out
    assert "&lt;script&gt;bad&lt;/script&gt;" in out


def test_verdict_chip_empty_reason_renders_chip_only() -> None:
    """The default `reason=""` path renders just the chip with no trailing
    reason span -- keeps backward compat for single-arg callers."""
    out = verdict_chip("PASS")
    assert "PASS" in out
    # No reason-text span when reason is empty.
    assert "color:#6b7280" not in out


def test_verdict_chip_html_escapes_verdict_token() -> None:
    """Defense in depth: even the verdict token is escaped, so an unknown
    HTML-shaped verdict can't inject markup either."""
    out = verdict_chip("<bad>")
    assert "<bad>" not in out
    assert "&lt;bad&gt;" in out
