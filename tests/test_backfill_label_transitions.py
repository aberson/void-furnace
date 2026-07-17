"""Tests for ``scripts.backfill_label_transitions``.

Exercises the gh-events -> state.label_transitions backfill path:
issue enumeration, event-pagination shape, idempotency on second run,
and the dry-run mode that lists but does not insert.

The gh module is dependency-injected via ``main(gh_module=...)``; the
test stub returns canned issue + event lists.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from scripts.backfill_label_transitions import main as backfill_main
from void_furnace.state import State


class _FakeGh:
    def __init__(
        self,
        *,
        issues: list[dict[str, Any]],
        events_by_issue: dict[int, list[dict[str, Any]]],
    ) -> None:
        self._issues = issues
        self._events_by_issue = events_by_issue
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def list_open_issues(self, repo: str) -> list[dict[str, Any]]:
        self.calls.append(("list_open_issues", (repo,)))
        return list(self._issues)

    def list_issue_label_events(self, repo: str, issue_number: int) -> list[dict[str, Any]]:
        self.calls.append(("list_issue_label_events", (repo, issue_number)))
        return list(self._events_by_issue.get(issue_number, []))


def _ev(event: str, name: str, ts: str) -> dict[str, Any]:
    return {"event": event, "label": {"name": name}, "created_at": ts}


def test_backfill_writes_rows_from_events(tmp_path: Path) -> None:
    db = tmp_path / "state.db"
    fake = _FakeGh(
        issues=[{"number": 42}, {"number": 43}],
        events_by_issue={
            42: [
                _ev("labeled", "factory:triaging", "2026-05-01T00:00:00Z"),
                _ev("unlabeled", "factory:triaging", "2026-05-01T00:10:00Z"),
                _ev("labeled", "factory:accepted", "2026-05-01T00:10:01Z"),
            ],
            43: [
                _ev("labeled", "factory:triaging", "2026-05-02T00:00:00Z"),
            ],
        },
    )

    rc = backfill_main(["--repo", "owner/calc", "--db", str(db)], gh_module=fake)
    assert rc == 0

    with State(db) as s:
        rows42 = s.list_label_transitions(42)
        rows43 = s.list_label_transitions(43)

    keys42 = {(r["op"], r["label"]) for r in rows42}
    assert ("add", "factory:triaging") in keys42
    assert ("remove", "factory:triaging") in keys42
    assert ("add", "factory:accepted") in keys42
    # Role = "backfill" on every backfilled row.
    for r in rows42:
        assert r["role"] == "backfill"
        assert r["run_id"] is None
    assert len(rows43) == 1


def test_backfill_is_idempotent(tmp_path: Path) -> None:
    """Running backfill twice MUST NOT duplicate rows -- the script
    checks ``(issue_number, op, label, transitioned_at)`` uniqueness
    before insert.
    """
    db = tmp_path / "state.db"
    fake = _FakeGh(
        issues=[{"number": 1}],
        events_by_issue={
            1: [
                _ev("labeled", "factory:triaging", "2026-05-01T00:00:00Z"),
                _ev("labeled", "factory:accepted", "2026-05-01T00:10:00Z"),
            ],
        },
    )
    rc1 = backfill_main(["--repo", "owner/calc", "--db", str(db)], gh_module=fake)
    rc2 = backfill_main(["--repo", "owner/calc", "--db", str(db)], gh_module=fake)
    assert rc1 == 0
    assert rc2 == 0

    with State(db) as s:
        rows = s.list_label_transitions(1)
    # 2 events -> 2 rows, NOT 4 after a second backfill pass.
    assert len(rows) == 2


def test_backfill_dry_run_inserts_nothing(tmp_path: Path) -> None:
    db = tmp_path / "state.db"
    fake = _FakeGh(
        issues=[{"number": 1}],
        events_by_issue={
            1: [
                _ev("labeled", "factory:triaging", "2026-05-01T00:00:00Z"),
            ],
        },
    )
    rc = backfill_main(
        ["--repo", "owner/calc", "--db", str(db), "--dry-run"],
        gh_module=fake,
    )
    assert rc == 0
    with State(db) as s:
        rows = s.list_label_transitions(1)
    assert rows == []


def test_backfill_ignores_non_label_events(tmp_path: Path) -> None:
    """gh events stream includes comments, milestones, etc. The backfill
    must ignore everything that isn't ``labeled`` / ``unlabeled``.
    """
    db = tmp_path / "state.db"
    fake = _FakeGh(
        issues=[{"number": 1}],
        events_by_issue={
            1: [
                {"event": "commented", "created_at": "2026-05-01T00:00:00Z"},
                _ev("labeled", "factory:triaging", "2026-05-01T00:01:00Z"),
                {"event": "milestoned", "created_at": "2026-05-01T00:02:00Z"},
            ],
        },
    )
    rc = backfill_main(["--repo", "owner/calc", "--db", str(db)], gh_module=fake)
    assert rc == 0
    with State(db) as s:
        rows = s.list_label_transitions(1)
    assert len(rows) == 1
    assert rows[0]["label"] == "factory:triaging"
