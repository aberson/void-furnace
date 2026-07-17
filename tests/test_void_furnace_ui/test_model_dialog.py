"""Unit tests for the Model Dialog data layer (``services/model_dialog.py``).

Covers the transcript parser (turn/tool/result/note extraction, stderr
split, graceful degradation) and the ``runs/`` enumeration helpers. The
fixture transcript is a faithful trim of a REAL substrate capture
(``runs/<id>/transcripts/coder.log`` from the agentic open-model coder
loop) per the mocking guidance in
``.claude/rules/substrate-testing.md`` -- not an invented shape.
"""

from __future__ import annotations

import json
from pathlib import Path

from void_furnace_ui.services.model_dialog import (
    ROLES,
    active_run,
    issues_with_runs,
    latest_run_per_role,
    parse_transcript,
    read_transcript,
    runs_for_issue,
    scan_runs,
    transcript_path,
)

# A faithful trim of a real agentic coder transcript (issue #159 capture).
# Exercises: multi-line model_content, a turn with NO model_content (only a
# tool call), tool-call id + name + args parsing, multi-line tool results,
# a "recovered from text" note, and the terminal max_iters note + the
# trailing empty stderr section.
_REAL_TRANSCRIPT = """
===== ITERATION 1: model turn =====
model_content: I'll implement the CLI functionality as specified in the issue.
Let me start by examining the existing code structure.
tool_calls: 1

-> TOOL CALL [2eH79vpltCfa6UlAMuWrY6yVwvTdxRmh]: run_bash(cmd='find . -name "*.py" | head -20')
<- TOOL RESULT:
exit_code=0
--- stdout ---
./src/void_furnace_calc/__init__.py
./tests/conftest.py

--- stderr ---


===== ITERATION 2: model turn =====
tool_calls: 1

-> TOOL CALL [call_w2]: write_file(path='src/void_furnace_calc/ops.py', content='...')
<- TOOL RESULT:
OK: wrote 2028 bytes to src/void_furnace_calc/ops.py

===== ITERATION 3: model turn =====
model_content: Now I'll finalize.
tool_calls: 0
(recovered 1 tool call(s) from message content -- emitted as text)
(max_iters=8 reached -> loop terminated)
----- STDERR -----
"""


def test_parse_basic_turn_count() -> None:
    parsed = parse_transcript(_REAL_TRANSCRIPT)
    assert parsed.is_structured
    assert [t.index for t in parsed.turns] == [1, 2, 3]


def test_parse_multiline_model_content() -> None:
    parsed = parse_transcript(_REAL_TRANSCRIPT)
    turn1 = parsed.turns[0]
    assert turn1.model_content == (
        "I'll implement the CLI functionality as specified in the issue.\n"
        "Let me start by examining the existing code structure."
    )


def test_parse_tool_call_and_result() -> None:
    parsed = parse_transcript(_REAL_TRANSCRIPT)
    exch = parsed.turns[0].exchanges[0]
    assert exch.call_id == "2eH79vpltCfa6UlAMuWrY6yVwvTdxRmh"
    assert exch.name == "run_bash"
    assert exch.args == "cmd='find . -name \"*.py\" | head -20'"
    assert "exit_code=0" in exch.result
    assert "./src/void_furnace_calc/__init__.py" in exch.result


def test_parse_turn_with_no_model_content() -> None:
    parsed = parse_transcript(_REAL_TRANSCRIPT)
    turn2 = parsed.turns[1]
    assert turn2.model_content == ""
    assert turn2.exchanges[0].name == "write_file"
    assert turn2.exchanges[0].args.startswith("path='src/void_furnace_calc/ops.py'")
    assert "OK: wrote 2028 bytes" in turn2.exchanges[0].result


def test_parse_notes_captured() -> None:
    parsed = parse_transcript(_REAL_TRANSCRIPT)
    notes = parsed.turns[2].notes
    assert any("recovered 1 tool call" in n for n in notes)
    assert any("max_iters=8 reached" in n for n in notes)


def test_parse_stderr_split_empty() -> None:
    parsed = parse_transcript(_REAL_TRANSCRIPT)
    assert parsed.stderr == ""
    # The STDERR marker must NOT leak into the last turn's content.
    assert "STDERR" not in parsed.turns[2].model_content


def test_parse_stderr_split_nonempty() -> None:
    raw = (
        "\n===== ITERATION 1: model turn =====\n"
        "model_content: hi\n"
        "(no tool calls -> model considers task done)\n"
        "----- STDERR -----\n"
        "llamacpp_agentic transport failed on turn 2: TimeoutError\n"
    )
    parsed = parse_transcript(raw)
    assert "transport failed" in parsed.stderr
    assert parsed.turns[0].model_content == "hi"


def test_parse_no_markers_degrades_to_preamble() -> None:
    """A claude-JSON-envelope-shaped log (no ITERATION markers) -> raw fallback."""
    raw = '{"type":"result","result":"VERDICT: PASS"}\n'
    parsed = parse_transcript(raw)
    assert not parsed.is_structured
    assert parsed.turns == ()
    assert "VERDICT: PASS" in parsed.preamble


def test_parse_empty_input() -> None:
    parsed = parse_transcript("")
    assert not parsed.is_structured
    assert parsed.preamble == ""
    assert parsed.stderr == ""


def test_parse_never_raises_on_garbage() -> None:
    # Result block with no preceding tool call, truncated final turn, etc.
    raw = "<- TOOL RESULT:\nstray\n===== ITERATION 1: model turn =====\nmodel_content: partial"
    parsed = parse_transcript(raw)  # must not raise
    assert parsed.turns[-1].model_content == "partial"


# ---------------------------------------------------------------------------
# Run enumeration
# ---------------------------------------------------------------------------


def _make_run(
    runs_dir: Path,
    run_id: str,
    *,
    issue_number: int | None,
    role: str | None,
    started_at: str,
    ended_at: str | None = None,
    exit_code: int | None = None,
    killed: bool = False,
    iteration_id: int | None = None,
    transcript_roles: tuple[str, ...] = (),
    transcript_body: str = "x\n",
) -> None:
    run_path = runs_dir / run_id
    (run_path / "transcripts").mkdir(parents=True, exist_ok=True)
    meta = {
        "run_id": run_id,
        "issue_number": issue_number,
        "role": role,
        "started_at": started_at,
        "ended_at": ended_at,
        "exit_code": exit_code,
        "killed": killed,
        "iteration_id": iteration_id,
        "duration_s": None,
    }
    (run_path / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    for r in transcript_roles:
        (run_path / "transcripts" / f"{r}.log").write_text(transcript_body, encoding="utf-8")


def test_scan_runs_missing_dir_is_empty() -> None:
    assert scan_runs(Path("/nonexistent/runs/xyz")) == ()


def test_scan_runs_sorted_newest_first(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _make_run(
        runs,
        "01A",
        issue_number=1,
        role="triage",
        started_at="2026-06-29T10:00:00+00:00",
        transcript_roles=("triage",),
    )
    _make_run(
        runs,
        "01C",
        issue_number=2,
        role="coder",
        started_at="2026-06-29T12:00:00+00:00",
        transcript_roles=("coder",),
    )
    _make_run(
        runs,
        "01B",
        issue_number=1,
        role="coder",
        started_at="2026-06-29T11:00:00+00:00",
        transcript_roles=("coder",),
    )
    scanned = scan_runs(runs)
    assert [r.run_id for r in scanned] == ["01C", "01B", "01A"]
    assert scanned[0].transcript_roles == ("coder",)


def test_scan_runs_skips_runs_without_meta(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _make_run(
        runs,
        "01A",
        issue_number=1,
        role="coder",
        started_at="2026-06-29T10:00:00+00:00",
        transcript_roles=("coder",),
    )
    # A bare dir with no meta.json -> skipped, not crashed.
    (runs / "01B" / "transcripts").mkdir(parents=True)
    assert [r.run_id for r in scan_runs(runs)] == ["01A"]


def test_runs_for_issue_and_issues_with_runs(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _make_run(runs, "01A", issue_number=1, role="triage", started_at="2026-06-29T10:00:00+00:00")
    _make_run(runs, "01C", issue_number=2, role="coder", started_at="2026-06-29T12:00:00+00:00")
    _make_run(runs, "01B", issue_number=1, role="coder", started_at="2026-06-29T11:00:00+00:00")
    scanned = scan_runs(runs)
    assert issues_with_runs(scanned) == (2, 1)  # newest activity first
    issue1 = runs_for_issue(scanned, 1)
    assert [r.run_id for r in issue1] == ["01B", "01A"]


def test_latest_run_per_role(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _make_run(
        runs,
        "01A",
        issue_number=1,
        role="coder",
        started_at="2026-06-29T10:00:00+00:00",
        transcript_roles=("coder",),
    )
    _make_run(
        runs,
        "01B",
        issue_number=1,
        role="coder",
        started_at="2026-06-29T11:00:00+00:00",
        transcript_roles=("coder",),
    )
    _make_run(
        runs,
        "01T",
        issue_number=1,
        role="triage",
        started_at="2026-06-29T09:00:00+00:00",
        transcript_roles=("triage",),
    )
    scanned = runs_for_issue(scan_runs(runs), 1)
    by_role = latest_run_per_role(scanned)
    assert by_role["coder"].run_id == "01B"  # newest coder wins
    assert by_role["triage"].run_id == "01T"


def test_active_run_detects_live(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _make_run(
        runs,
        "01A",
        issue_number=1,
        role="coder",
        started_at="2026-06-29T10:00:00+00:00",
        ended_at="2026-06-29T10:05:00+00:00",
        exit_code=0,
    )
    _make_run(
        runs, "01B", issue_number=2, role="coder", started_at="2026-06-29T11:00:00+00:00"
    )  # no ended_at -> live
    scanned = scan_runs(runs)
    live = active_run(scanned)
    assert live is not None
    assert live.run_id == "01B"
    assert live.is_live


def test_active_run_excludes_killed(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _make_run(
        runs,
        "01A",
        issue_number=1,
        role="coder",
        started_at="2026-06-29T10:00:00+00:00",
        killed=True,
    )
    assert active_run(scan_runs(runs)) is None


def test_active_run_none_when_all_finalized(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _make_run(
        runs,
        "01A",
        issue_number=1,
        role="coder",
        started_at="2026-06-29T10:00:00+00:00",
        ended_at="2026-06-29T10:05:00+00:00",
        exit_code=0,
    )
    assert active_run(scan_runs(runs)) is None


def test_read_transcript_roundtrip(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _make_run(
        runs,
        "01A",
        issue_number=1,
        role="coder",
        started_at="2026-06-29T10:00:00+00:00",
        transcript_roles=("coder",),
        transcript_body="hello\nworld\n",
    )
    path = transcript_path(runs, "01A", "coder")
    assert read_transcript(path) == "hello\nworld\n"
    assert read_transcript(transcript_path(runs, "01A", "triage")) is None


def test_read_transcript_truncates_large(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    big = "A" * 5000 + "\nTAIL_MARKER\n"
    _make_run(
        runs,
        "01A",
        issue_number=1,
        role="coder",
        started_at="2026-06-29T10:00:00+00:00",
        transcript_roles=("coder",),
        transcript_body=big,
    )
    out = read_transcript(transcript_path(runs, "01A", "coder"), max_bytes=100)
    assert out is not None
    assert "earlier turns truncated" in out
    assert "TAIL_MARKER" in out  # the tail is what survives


def test_roles_constant_is_lifecycle_ordered() -> None:
    assert ROLES == ("triage", "coder", "validator")
