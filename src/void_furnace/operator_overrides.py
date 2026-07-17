"""Append-only ledger for operator write-actions (Phase B break-glass).

Records escalation / pause / resume actions taken by the operator from
the UI break-glass surfaces. Mirrors :class:`void_furnace.cost.CostLedger`
structurally (append + read JSONL, tolerate partial last lines) but
without the per-run snapshot, USD math, or daily-budget guard -- this
ledger is purely an audit trail.

The on-disk row OMITS ``issue_number`` / ``repo`` / ``prev_label`` for
pause/resume rows (rather than writing ``null``), matching cost.py's
convention of only persisting populated fields. The
:class:`OperatorOverrideRow` dataclass still carries those fields as
``None`` for type-safety at the Python boundary; the JSON layer is
where ``None`` becomes "key omitted".

Server-side validation: ``reason`` must be non-empty after
:meth:`str.strip`. The UI also blocks empty submissions but this is
the real gate -- the ledger is reachable from any future operator
surface and the audit-trail value evaporates if reasons can be blank.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ulid import ULID


@dataclass(frozen=True, kw_only=True)
class OperatorOverrideRow:
    """One operator write-action row.

    For pause/resume actions, ``issue_number`` / ``repo`` / ``prev_label``
    are ``None`` (and omitted from the JSON serialization). For
    escalations, all four are populated.
    """

    ulid: str
    ts: str
    action: str
    operator: str
    issue_number: int | None
    repo: str | None
    prev_label: str | None
    reason: str


def validate_reason(reason: str) -> str:
    """Reject empty / whitespace-only reasons. Returns the original string.

    Also rejects non-``str`` inputs (``None``, ``int``, etc.) with a
    ``ValueError`` rather than letting the implicit ``.strip()`` raise
    ``AttributeError`` — the public contract for all three ``record_*``
    methods is "ValueError on bad reason".
    """
    if not isinstance(reason, str):
        raise ValueError("reason must be a non-empty string")
    if not reason or not reason.strip():
        raise ValueError("reason must be non-empty after strip()")
    return reason


def _row_to_json_dict(row: OperatorOverrideRow) -> dict[str, Any]:
    """Serialize a row, omitting ``None``-valued optional fields.

    Mirrors cost.py's iteration_id convention (lines 103-104): only
    persist populated fields. Pause/resume rows therefore have no
    ``issue_number`` / ``repo`` / ``prev_label`` keys at all -- callers
    that read the ledger should treat absent keys as ``None``.
    """
    obj: dict[str, Any] = {
        "ulid": row.ulid,
        "ts": row.ts,
        "action": row.action,
        "operator": row.operator,
    }
    if row.issue_number is not None:
        obj["issue_number"] = row.issue_number
    if row.repo is not None:
        obj["repo"] = row.repo
    if row.prev_label is not None:
        obj["prev_label"] = row.prev_label
    obj["reason"] = row.reason
    return obj


class OperatorOverridesLedger:
    """Append-only writer + tail-reader for operator override actions."""

    def __init__(self, ledger_path: Path) -> None:
        self.ledger = ledger_path
        self.ledger.parent.mkdir(parents=True, exist_ok=True)

    def _append(self, row: OperatorOverrideRow) -> None:
        with self.ledger.open("a", encoding="utf-8") as f:
            f.write(json.dumps(_row_to_json_dict(row)) + "\n")

    def record_escalation(
        self,
        *,
        issue_number: int,
        repo: str,
        prev_label: str,
        reason: str,
    ) -> OperatorOverrideRow:
        """Append an ``escalate`` row and return it."""
        validate_reason(reason)
        row = OperatorOverrideRow(
            ulid=str(ULID()),
            ts=datetime.now(UTC).isoformat(),
            action="escalate",
            operator="operator",
            issue_number=int(issue_number),
            repo=repo,
            prev_label=prev_label,
            reason=reason,
        )
        self._append(row)
        return row

    def record_pause(self, *, reason: str) -> OperatorOverrideRow:
        """Append a ``pause`` row and return it.

        ``issue_number`` / ``repo`` / ``prev_label`` are ``None`` on the
        dataclass and OMITTED from the JSON row.
        """
        validate_reason(reason)
        row = OperatorOverrideRow(
            ulid=str(ULID()),
            ts=datetime.now(UTC).isoformat(),
            action="pause",
            operator="operator",
            issue_number=None,
            repo=None,
            prev_label=None,
            reason=reason,
        )
        self._append(row)
        return row

    def record_resume(self, *, reason: str) -> OperatorOverrideRow:
        """Append a ``resume`` row and return it.

        Same field-omission shape as :meth:`record_pause`.
        """
        validate_reason(reason)
        row = OperatorOverrideRow(
            ulid=str(ULID()),
            ts=datetime.now(UTC).isoformat(),
            action="resume",
            operator="operator",
            issue_number=None,
            repo=None,
            prev_label=None,
            reason=reason,
        )
        self._append(row)
        return row

    def latest_pause(self) -> OperatorOverrideRow | None:
        """Return the most-recent ``action == "pause"`` row, or ``None``.

        Tolerates partial last lines / JSON-decode errors the same way
        :meth:`CostLedger.today_total` does. Returns ``None`` if the
        ledger file does not exist or contains no pause rows.
        """
        return self._latest_action("pause")

    def latest_resume(self) -> OperatorOverrideRow | None:
        """Return the most-recent ``action == "resume"`` row, or ``None``.

        Mirror of :meth:`latest_pause` for the resume side. The Phase B
        app-wide banner uses both: when the JSONL's most-recent pause is
        newer than the most-recent resume but ``is_factory_paused()``
        returns ``False``, the banner renders a state-mismatch warning
        (plan §D6).
        """
        return self._latest_action("resume")

    def _latest_action(self, target_action: str) -> OperatorOverrideRow | None:
        """Scan the ledger and return the most-recent row matching ``action == target_action``.

        Single-pass scan with the same partial-line + bad-field-shape
        tolerances as the older public ``latest_pause`` implementation;
        promoted to a private helper so :meth:`latest_pause` and
        :meth:`latest_resume` share one code path.
        """
        if not self.ledger.exists():
            return None
        latest: OperatorOverrideRow | None = None
        with self.ledger.open("r", encoding="utf-8") as f:
            for raw in f:
                line = raw.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    # Tolerate partial last line per cost.py convention.
                    continue
                if not isinstance(obj, dict):
                    continue
                if obj.get("action") != target_action:
                    continue
                ulid_value = obj.get("ulid")
                ts_value = obj.get("ts")
                operator = obj.get("operator")
                reason = obj.get("reason")
                if not (
                    isinstance(ulid_value, str)
                    and isinstance(ts_value, str)
                    and isinstance(operator, str)
                    and isinstance(reason, str)
                ):
                    continue
                latest = OperatorOverrideRow(
                    ulid=ulid_value,
                    ts=ts_value,
                    action=target_action,
                    operator=operator,
                    issue_number=None,
                    repo=None,
                    prev_label=None,
                    reason=reason,
                )
        return latest
