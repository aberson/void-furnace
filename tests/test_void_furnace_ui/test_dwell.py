"""Tests for ``void_furnace_ui.services._dwell``.

Covers the expected-dwell budget table + the green/yellow/red/none
status mapping. Per-label budgets are deliberately loose -- the chip
exists to surface obvious wedges (a tick stuck in `triaging` for an
hour means the orchestrator isn't picking the issue up), not to
nag on noisy 5-minute fluctuations.
"""

from __future__ import annotations

from void_furnace_ui.services._dwell import (
    EXPECTED_DWELL_SECONDS,
    compute_status,
    format_age,
)


def test_compute_status_no_label_is_none() -> None:
    assert compute_status(None, 0) == "none"
    assert compute_status(None, 1_000_000) == "none"


def test_compute_status_no_age_is_none() -> None:
    assert compute_status("factory:triaging", None) == "none"


def test_compute_status_terminal_labels_are_none() -> None:
    """Terminal / operator-controlled labels have no budget; the chip
    renders gray to signal "we don't track this state's age".

    All four labels in this list are real ``factory:*`` constants from
    ``labels.py`` that map to an explicit ``None`` entry in
    ``EXPECTED_DWELL_SECONDS`` -- the "no budget" path. The companion
    ``test_compute_status_unknown_label_is_none`` covers the
    "label not in the table" fallback which also returns ``"none"``
    but via a different code branch.
    """
    for terminal in ("factory:rejected", "factory:needs-human", "factory:paused"):
        assert compute_status(terminal, 1) == "none"
        assert compute_status(terminal, 1_000_000) == "none"


def test_compute_status_green_under_yellow_threshold() -> None:
    """Below the yellow threshold = green."""
    yellow, _red = EXPECTED_DWELL_SECONDS["factory:triaging"]  # type: ignore[misc]
    assert compute_status("factory:triaging", 0) == "green"
    assert compute_status("factory:triaging", yellow - 1) == "green"


def test_compute_status_yellow_between_thresholds() -> None:
    yellow, red = EXPECTED_DWELL_SECONDS["factory:triaging"]  # type: ignore[misc]
    assert compute_status("factory:triaging", yellow) == "yellow"
    assert compute_status("factory:triaging", red - 1) == "yellow"


def test_compute_status_red_above_red_threshold() -> None:
    _yellow, red = EXPECTED_DWELL_SECONDS["factory:triaging"]  # type: ignore[misc]
    assert compute_status("factory:triaging", red) == "red"
    assert compute_status("factory:triaging", red * 10) == "red"


def test_compute_status_unknown_label_is_none() -> None:
    """Labels outside the budget table (e.g. a hand-applied operator
    label) render gray. The chip is informational; unknown labels don't
    deserve an alarm.
    """
    assert compute_status("operator:investigate", 10) == "none"


def test_every_known_factory_label_has_a_budget_entry() -> None:
    """Parity guard: every ``factory:*`` label tracked by the UI MUST
    have an explicit entry in ``EXPECTED_DWELL_SECONDS`` (whether budget
    or ``None``). This catches the case where a new label lands in
    ``labels.py`` but the dwell table isn't extended -- the UI would
    silently render gray when the new state genuinely deserves a budget.
    """
    from void_furnace.labels import ALL_LABELS

    missing = [lbl for lbl in ALL_LABELS if lbl not in EXPECTED_DWELL_SECONDS]
    assert not missing, f"factory:* labels missing dwell entry: {missing}"


def test_format_age_seconds() -> None:
    assert format_age(0) == "0s"
    assert format_age(59) == "59s"


def test_format_age_minutes_pads_seconds() -> None:
    assert format_age(60) == "1m 00s"
    assert format_age(125) == "2m 05s"


def test_format_age_hours() -> None:
    assert format_age(3600) == "1h 0m"
    assert format_age(3600 * 2 + 60 * 30) == "2h 30m"


def test_format_age_none_returns_dash() -> None:
    assert format_age(None) == "—"
