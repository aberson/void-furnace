"""Tests for void_furnace.judges.false_reject_backlog (Phase J Step 5).

The false-reject backlog format + filesystem round-trip:

  1. write_finding creates a ``<ulid>.md`` with holdout-safe frontmatter +
     body; the fields round-trip via read_findings.
  2. read_findings returns findings newest-first (ULID DESC) + honors k.
  3. missing dir -> [].
  4. malformed file -> skipped (logged), not crashed.
  5. HOLDOUT: FalseRejectFinding exposes NO coder-internal field, and the
     written file contains only holdout-safe content (no coder text).
"""

from __future__ import annotations

import dataclasses
import logging
from pathlib import Path

import pytest

from void_furnace.judges import false_reject_backlog
from void_furnace.judges.false_reject_backlog import (
    FalseRejectFinding,
    read_findings,
    write_finding,
)

# Coder-internal blocklist: NONE of these may be a FalseRejectFinding field,
# and none may appear in a written finding file. The triage judge never sees
# coder artifacts (its context is validator-visible only); the format must
# enforce that the backlog cannot carry one either.
_CODER_INTERNAL = frozenset(
    {"coder", "transcript", "run_dir", "rundir", "stdout", "stderr", "diff", "patch"}
)


# --------------------------------------------------------------------- #
# 1. write_finding round-trips
# --------------------------------------------------------------------- #


def test_write_finding_creates_ulid_md_and_round_trips(tmp_path: Path) -> None:
    backlog = tmp_path / "false_rejects"
    path = write_finding(
        backlog,
        issue_number=82,
        head_sha="abc123def456",
        confidence=0.9,
        reasoning="validator demanded a cross-seed artifact this seed does not own",
        proposed_action="loosen the content-artifact preflight to not enforce symbols",
        ts="2026-06-01T00:00:00+00:00",
    )

    # The filename is "<ulid>.md" under the backlog dir.
    assert path.parent == backlog
    assert path.suffix == ".md"
    assert path.is_file()

    findings = read_findings(backlog)
    assert len(findings) == 1
    f = findings[0]
    assert f.id == path.stem
    assert f.issue_number == 82
    assert f.head_sha == "abc123def456"
    assert f.confidence == 0.9
    assert f.reasoning == "validator demanded a cross-seed artifact this seed does not own"
    assert f.proposed_action == "loosen the content-artifact preflight to not enforce symbols"
    assert f.recorded_at == "2026-06-01T00:00:00+00:00"


def test_write_finding_defaults_recorded_at_to_now(tmp_path: Path) -> None:
    backlog = tmp_path / "false_rejects"
    path = write_finding(
        backlog,
        issue_number=1,
        head_sha="",
        confidence=0.7,
        reasoning="r",
        proposed_action="a",
    )
    f = read_findings(backlog)[0]
    # Default recorded_at is a non-empty ISO 8601 UTC timestamp.
    assert f.recorded_at
    assert "T" in f.recorded_at
    assert path.is_file()


def test_write_finding_handles_empty_head_sha(tmp_path: Path) -> None:
    """A no-PR escalation has head_sha == "" -- it must round-trip cleanly."""
    backlog = tmp_path / "false_rejects"
    write_finding(
        backlog,
        issue_number=5,
        head_sha="",
        confidence=0.6,
        reasoning="no PR but a false reject all the same",
        proposed_action="x",
        ts="2026-06-01T00:00:00+00:00",
    )
    f = read_findings(backlog)[0]
    assert f.head_sha == ""


def test_round_trip_is_exact_for_boundary_colliding_free_text(tmp_path: Path) -> None:
    """The CORE correctness lock: reasoning / proposed_action that contain
    lines matching the body section headings (``## Reasoning`` /
    ``## Proposed action``) AND a frontmatter-delimiter line (``---``) must
    round-trip BYTE-EXACT -- no truncation, no cross-contamination.

    This is exactly the input a markdown-``##``-delimited body parser would
    mis-route (the Sonnet judge can emit a markdown H2 or a ``---`` rule
    inside its reasoning). Storing every field in the YAML frontmatter via
    safe_dump/safe_load makes the round-trip collision-proof.
    """
    backlog = tmp_path / "false_rejects"
    reasoning = (
        "The validator wrongly rejected this PR. Details:\n"
        "## Reasoning\n"  # collides with the reasoning body heading
        "## Proposed action\n"  # collides with the proposed-action body heading
        "---\n"  # collides with the frontmatter delimiter
        "still more reasoning after the colliding lines."
    )
    proposed_action = (
        "Do X first.\n"
        "## Reasoning\n"  # a heading-shaped line inside proposed_action
        "more action text\n"
        "## Proposed action\n"
        "---\n"
        "final action line."
    )

    write_finding(
        backlog,
        issue_number=82,
        head_sha="abc123",
        confidence=0.9,
        reasoning=reasoning,
        proposed_action=proposed_action,
        ts="2026-06-01T00:00:00+00:00",
    )

    findings = read_findings(backlog)
    assert len(findings) == 1
    f = findings[0]
    # BOTH fields round-trip byte-exact: no truncation, no field bleeding
    # into the other (a body parser would have lost text and/or clobbered
    # reasoning with a second "## Reasoning" appearing in proposed_action).
    assert f.reasoning == reasoning
    assert f.proposed_action == proposed_action
    # And the rest of the record is intact.
    assert f.issue_number == 82
    assert f.head_sha == "abc123"
    assert f.confidence == 0.9


# --------------------------------------------------------------------- #
# 2. newest-first + k
# --------------------------------------------------------------------- #


def test_read_findings_newest_first_and_k(tmp_path: Path) -> None:
    backlog = tmp_path / "false_rejects"
    # Write 3 findings; ULIDs are time-sortable, so later writes sort first.
    paths = []
    for i in range(3):
        paths.append(
            write_finding(
                backlog,
                issue_number=100 + i,
                head_sha=f"head{i}",
                confidence=0.8,
                reasoning=f"reason {i}",
                proposed_action=f"action {i}",
                ts=f"2026-06-0{i + 1}T00:00:00+00:00",
            )
        )

    findings = read_findings(backlog)
    assert len(findings) == 3
    # Newest-first == ULID filename DESC == reverse write order.
    expected_ids = [p.stem for p in reversed(paths)]
    assert [f.id for f in findings] == expected_ids
    # The newest finding is the last-written one (issue 102).
    assert findings[0].issue_number == 102

    # k caps the result to the k newest.
    top2 = read_findings(backlog, k=2)
    assert len(top2) == 2
    assert [f.issue_number for f in top2] == [102, 101]


# --------------------------------------------------------------------- #
# 3. missing dir -> []
# --------------------------------------------------------------------- #


def test_read_findings_missing_dir_returns_empty(tmp_path: Path) -> None:
    assert read_findings(tmp_path / "does_not_exist") == []


def test_read_findings_empty_dir_returns_empty(tmp_path: Path) -> None:
    backlog = tmp_path / "false_rejects"
    backlog.mkdir()
    assert read_findings(backlog) == []


# --------------------------------------------------------------------- #
# 4. malformed file -> skipped, not crashed
# --------------------------------------------------------------------- #


def test_read_findings_skips_malformed(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    backlog = tmp_path / "false_rejects"
    # One good finding.
    good = write_finding(
        backlog,
        issue_number=7,
        head_sha="h7",
        confidence=0.9,
        reasoning="good",
        proposed_action="fix",
        ts="2026-06-09T00:00:00+00:00",
    )
    # One junk file whose name sorts NEWER than the good one (starts with a
    # later char) so it would be returned first if not skipped.
    junk = backlog / "ZZZJUNK.md"
    junk.write_text("this file has no frontmatter delimiter\n", encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger="void_furnace.judges.false_reject_backlog"):
        findings = read_findings(backlog)

    assert len(findings) == 1
    assert findings[0].id == good.stem
    assert any("skip_malformed" in rec.message for rec in caplog.records)


def test_read_findings_skips_missing_frontmatter_field(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A file whose frontmatter is missing a required field is skipped.

    Every field (incl. reasoning / proposed_action) lives in the frontmatter
    now; a record missing one of them is malformed and skipped (not crashed).
    """
    backlog = tmp_path / "false_rejects"
    backlog.mkdir()
    bad = backlog / "01HZNOBODY.md"
    bad.write_text(
        "---\n"
        "id: 01HZNOBODY\n"
        "issue_number: 9\n"
        "head_sha: h9\n"
        "confidence: 0.8\n"
        "reasoning: only reasoning, no proposed_action key\n"
        "recorded_at: '2026-06-01T00:00:00+00:00'\n"
        "---\n\n"
        "# Needs-human false-reject (factory gate error)\n\n"
        "## Reasoning\n\nonly reasoning\n",
        encoding="utf-8",
    )
    with caplog.at_level(logging.WARNING, logger="void_furnace.judges.false_reject_backlog"):
        assert read_findings(backlog) == []
    assert any("skip_malformed" in rec.message for rec in caplog.records)


# --------------------------------------------------------------------- #
# 5. HOLDOUT boundary
# --------------------------------------------------------------------- #


def test_finding_has_no_coder_internal_field() -> None:
    """FalseRejectFinding's field set must be disjoint from coder internals."""
    field_names = false_reject_backlog.holdout_safe_field_names()
    assert field_names & _CODER_INTERNAL == frozenset()
    # Spot-check the holdout-safe field set is exactly what we expect.
    assert field_names == frozenset(
        {
            "id",
            "issue_number",
            "head_sha",
            "confidence",
            "reasoning",
            "proposed_action",
            "recorded_at",
        }
    )


def test_written_file_contains_only_holdout_safe_content(tmp_path: Path) -> None:
    """The written file must carry no coder-internal token (transcript, etc.)."""
    backlog = tmp_path / "false_rejects"
    path = write_finding(
        backlog,
        issue_number=82,
        head_sha="deadbeef",
        confidence=0.9,
        reasoning="validator false-rejected a compliant PR",
        proposed_action="loosen the preflight",
        ts="2026-06-01T00:00:00+00:00",
    )
    text = path.read_text(encoding="utf-8").lower()
    # No coder-internal section/key/word leaked into the record.
    for banned in ("transcript", "run_dir", "run-dir", "coder_stdout", "role_stdout"):
        assert banned not in text


def test_finding_is_frozen() -> None:
    """FalseRejectFinding is immutable (frozen dataclass)."""
    f = FalseRejectFinding(
        id="x",
        issue_number=1,
        head_sha="h",
        confidence=0.5,
        reasoning="r",
        proposed_action="a",
        recorded_at="2026-06-01T00:00:00+00:00",
    )
    # A frozen dataclass raises FrozenInstanceError (an AttributeError
    # subclass) on attribute assignment -- assert it precisely (a bare
    # ``Exception`` in the tuple would make the assertion tautological).
    with pytest.raises(dataclasses.FrozenInstanceError):
        f.issue_number = 2  # type: ignore[misc]
