"""Tests for void_furnace.operator_overrides."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from void_furnace.operator_overrides import (
    OperatorOverrideRow,
    OperatorOverridesLedger,
)


def _read_rows(ledger_path: Path) -> list[dict[str, object]]:
    return [
        json.loads(line)
        for line in ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_init_creates_parent_dir(tmp_path: Path) -> None:
    """Non-existent parent dir is created on ``__init__``."""
    ledger_path = tmp_path / "deep" / "nested" / "telemetry" / "overrides.jsonl"
    assert not ledger_path.parent.exists()
    OperatorOverridesLedger(ledger_path)
    assert ledger_path.parent.exists()


def test_record_escalation_appends_row(tmp_path: Path) -> None:
    """One escalation -> exactly one JSON line with all fields populated."""
    ledger_path = tmp_path / "overrides.jsonl"
    led = OperatorOverridesLedger(ledger_path)
    row = led.record_escalation(
        issue_number=35,
        repo="aberson/void_furnace_calc",
        prev_label="factory:in-progress",
        reason="manual review needed",
    )
    rows = _read_rows(ledger_path)
    assert len(rows) == 1
    obj = rows[0]
    assert obj["action"] == "escalate"
    assert obj["operator"] == "operator"
    assert obj["issue_number"] == 35
    assert obj["repo"] == "aberson/void_furnace_calc"
    assert obj["prev_label"] == "factory:in-progress"
    assert obj["reason"] == "manual review needed"
    assert isinstance(obj["ulid"], str) and obj["ulid"]
    assert isinstance(obj["ts"], str) and obj["ts"]
    # Returned row matches what's on disk.
    assert row.action == "escalate"
    assert row.issue_number == 35
    assert row.repo == "aberson/void_furnace_calc"
    assert row.prev_label == "factory:in-progress"
    assert row.reason == "manual review needed"
    assert row.ulid == obj["ulid"]
    assert row.ts == obj["ts"]


def test_record_pause_omits_issue_repo_prev_label(tmp_path: Path) -> None:
    """Pause row's JSON has NO issue_number / repo / prev_label keys."""
    ledger_path = tmp_path / "overrides.jsonl"
    led = OperatorOverridesLedger(ledger_path)
    led.record_pause(reason="ops break")
    obj = _read_rows(ledger_path)[0]
    assert obj["action"] == "pause"
    assert obj["operator"] == "operator"
    assert obj["reason"] == "ops break"
    assert "issue_number" not in obj
    assert "repo" not in obj
    assert "prev_label" not in obj


def test_record_resume_omits_issue_repo_prev_label(tmp_path: Path) -> None:
    """Resume row's JSON has NO issue_number / repo / prev_label keys."""
    ledger_path = tmp_path / "overrides.jsonl"
    led = OperatorOverridesLedger(ledger_path)
    led.record_resume(reason="all clear")
    obj = _read_rows(ledger_path)[0]
    assert obj["action"] == "resume"
    assert obj["operator"] == "operator"
    assert obj["reason"] == "all clear"
    assert "issue_number" not in obj
    assert "repo" not in obj
    assert "prev_label" not in obj


@pytest.mark.parametrize("bad", ["", "  \n\t  "])
@pytest.mark.parametrize(
    "method,kwargs",
    [
        (
            "record_escalation",
            {"issue_number": 1, "repo": "o/r", "prev_label": "factory:triaging"},
        ),
        ("record_pause", {}),
        ("record_resume", {}),
    ],
)
def test_record_rejects_empty_reason(
    tmp_path: Path,
    method: str,
    kwargs: dict[str, object],
    bad: str,
) -> None:
    """All three ``record_*`` methods reject empty / whitespace-only reasons.

    Covers 3 methods x 2 bad inputs = 6 parametrized cases.
    """
    ledger = OperatorOverridesLedger(tmp_path / "overrides.jsonl")
    with pytest.raises(ValueError, match="non-empty"):
        getattr(ledger, method)(reason=bad, **kwargs)


def test_validate_reason_rejects_non_str_input(tmp_path: Path) -> None:
    """Non-``str`` ``reason`` (e.g. ``None``) raises ``ValueError``, not ``AttributeError``."""
    led = OperatorOverridesLedger(tmp_path / "overrides.jsonl")
    with pytest.raises(ValueError, match="non-empty string"):
        led.record_pause(reason=None)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="non-empty string"):
        led.record_resume(reason=123)  # type: ignore[arg-type]


def test_ulid_uniqueness_across_rapid_writes(tmp_path: Path) -> None:
    """Five rapid pauses produce five distinct ULIDs."""
    led = OperatorOverridesLedger(tmp_path / "overrides.jsonl")
    ulids = [led.record_pause(reason=f"r{i}").ulid for i in range(5)]
    assert len(set(ulids)) == 5


@pytest.mark.parametrize("action", ["pause", "resume"])
def test_latest_returns_most_recent(tmp_path: Path, action: str) -> None:
    """Among mixed actions, ``latest_{action}`` returns the most-recent matching row.

    Parametrized fold of the previous duplicated
    ``test_latest_{pause,resume}_returns_most_recent`` pair. The two
    sides exercise the same ``_latest_action`` private helper with
    different ``target_action`` filters; one test body covers both.
    """
    led = OperatorOverridesLedger(tmp_path / "overrides.jsonl")
    record_method = getattr(led, f"record_{action}")
    other_method = getattr(led, f"record_{'resume' if action == 'pause' else 'pause'}")

    record_method(reason="first match")
    led.record_escalation(issue_number=1, repo="o/r", prev_label="factory:triaging", reason="esc")
    other_method(reason="other action between")
    record_method(reason="latest match")

    latest = getattr(led, f"latest_{action}")()
    assert latest is not None
    assert latest.action == action
    assert latest.reason == "latest match"


@pytest.mark.parametrize("action", ["pause", "resume"])
def test_latest_returns_none_when_no_matches(tmp_path: Path, action: str) -> None:
    """Escalations only -> ``latest_{action}`` is None.

    Parametrized fold of the prior pair; covers both pause and resume
    via one body.
    """
    led = OperatorOverridesLedger(tmp_path / "overrides.jsonl")
    led.record_escalation(issue_number=1, repo="o/r", prev_label="factory:triaging", reason="esc")
    assert getattr(led, f"latest_{action}")() is None


@pytest.mark.parametrize("action", ["pause", "resume"])
def test_latest_returns_none_when_file_missing(tmp_path: Path, action: str) -> None:
    """Brand-new ledger -> ``latest_{action}`` is None.

    Parametrized fold of the prior pair.
    """
    led = OperatorOverridesLedger(tmp_path / "overrides.jsonl")
    assert not led.ledger.exists()
    assert getattr(led, f"latest_{action}")() is None


def test_latest_pause_skips_corrupt_mid_file_line(tmp_path: Path) -> None:
    """A corrupt JSON line BETWEEN two valid pauses must not stop iteration.

    Layout written to disk (in order):
      1. valid pause #1 ("first pause")
      2. garbage non-JSON line ("not json at all {{{")
      3. valid pause #2 ("second pause")

    ``latest_pause`` must return the SECOND pause, proving the
    ``JSONDecodeError`` handler ``continue``s past the corrupt row
    rather than aborting the scan after the first valid pause.
    """
    ledger_path = tmp_path / "overrides.jsonl"
    led = OperatorOverridesLedger(ledger_path)
    led.record_pause(reason="first pause")
    # Inject a garbage line in the middle of the file (before the next valid row).
    with ledger_path.open("a", encoding="utf-8") as f:
        f.write("not json at all {{{\n")
    led.record_pause(reason="second pause")
    latest = led.latest_pause()
    assert latest is not None
    assert latest.reason == "second pause"


def test_latest_pause_skips_dict_with_missing_or_non_str_fields(tmp_path: Path) -> None:
    """A pause row with ``reason: null`` (or missing ulid/ts/operator) is skipped.

    Exercises the defensive ``isinstance(..., str)`` field-presence guards
    in ``latest_pause``. Layout: one valid pause, then a bad-shape pause,
    then a valid pause. ``latest_pause`` must skip the bad row and
    return the last good one.
    """
    ledger_path = tmp_path / "overrides.jsonl"
    led = OperatorOverridesLedger(ledger_path)
    led.record_pause(reason="good pause")
    # Append a malformed pause: well-formed JSON but ``reason`` is null.
    with ledger_path.open("a", encoding="utf-8") as f:
        f.write(
            json.dumps(
                {
                    "ulid": "01K000000000000000000000",
                    "ts": "2026-05-25T00:00:00+00:00",
                    "action": "pause",
                    "operator": "operator",
                    "reason": None,
                }
            )
            + "\n"
        )
    led.record_pause(reason="later good pause")
    latest = led.latest_pause()
    assert latest is not None
    assert latest.reason == "later good pause"


def test_latest_pause_and_resume_disagree_on_state(tmp_path: Path) -> None:
    """Sequence: pause, resume, pause. latest_pause = #2 pause; latest_resume = the resume.

    The Phase B banner uses both to detect state mismatches: if
    latest_pause.ts > latest_resume.ts AND systemctl says active, the
    banner warns (plan §D6).
    """
    led = OperatorOverridesLedger(tmp_path / "overrides.jsonl")
    led.record_pause(reason="first pause")
    led.record_resume(reason="ok resume")
    led.record_pause(reason="second pause")
    p = led.latest_pause()
    r = led.latest_resume()
    assert p is not None and p.reason == "second pause"
    assert r is not None and r.reason == "ok resume"
    # Pause is later than resume -> "currently paused per JSONL".
    assert p.ts >= r.ts


def test_record_methods_round_trip_in_call_order(tmp_path: Path) -> None:
    """Three sequential ``record_*`` calls produce three lines in call order."""
    ledger_path = tmp_path / "overrides.jsonl"
    led = OperatorOverridesLedger(ledger_path)
    led.record_escalation(
        issue_number=42,
        repo="aberson/void_furnace_calc",
        prev_label="factory:in-progress",
        reason="explicit escalation",
    )
    led.record_pause(reason="paused for soak")
    led.record_resume(reason="resumed after soak")
    rows = _read_rows(ledger_path)
    assert [r["action"] for r in rows] == ["escalate", "pause", "resume"]
    # And the returned objects are the documented type.
    assert isinstance(
        led.record_pause(reason="sanity"),
        OperatorOverrideRow,
    )
