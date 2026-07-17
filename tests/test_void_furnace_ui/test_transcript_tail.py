"""Behavior tests for tail_transcript().

The function is exercised against six conditions per the U1 spec:
- file<max_bytes (no truncation, lines returned in order)
- file>max_bytes (truncated=True, first partial line dropped)
- file ends in newline (partial_final=False)
- file ends mid-line (partial_final=True; partial fragment dropped)
- nonexistent file (returns None)
- zero-byte file (returns TranscriptTail with empty lines)
"""

from __future__ import annotations

from pathlib import Path

import pytest

from void_furnace_ui.services.transcript_tail import tail_transcript


def test_returns_none_for_nonexistent_file(tmp_path: Path) -> None:
    missing = tmp_path / "no-such-file.log"
    assert tail_transcript(missing) is None


def test_zero_byte_file_returns_empty_lines(tmp_path: Path) -> None:
    empty = tmp_path / "empty.log"
    empty.write_bytes(b"")
    result = tail_transcript(empty)
    assert result is not None
    assert result.lines == ()
    assert result.size_bytes == 0
    assert result.truncated is False
    assert result.partial_final is False


def test_short_file_returns_all_lines_in_order(tmp_path: Path) -> None:
    log = tmp_path / "short.log"
    # write_bytes so we control the line endings precisely on Windows
    # (write_text in text mode would auto-CRLF on Windows).
    log.write_bytes(b"alpha\nbeta\ngamma\n")

    result = tail_transcript(log, max_lines=10, max_bytes=4096)

    assert result is not None
    assert result.lines == ("alpha", "beta", "gamma")
    assert result.truncated is False
    assert result.partial_final is False
    assert result.size_bytes == log.stat().st_size


def test_long_file_truncated_drops_first_partial_line(tmp_path: Path) -> None:
    log = tmp_path / "long.log"
    # Each line is 20 bytes ("line-NNNN-padding\n"). 50 lines == 1000 bytes.
    # max_bytes=200 -> window starts mid-line.
    lines = [f"line-{i:04d}-padding\n".encode() for i in range(50)]
    log.write_bytes(b"".join(lines))

    result = tail_transcript(log, max_lines=100, max_bytes=200)

    assert result is not None
    assert result.truncated is True
    assert result.partial_final is False
    # Most recent line present and last.
    assert result.lines[-1] == "line-0049-padding"
    # No half-fragment from the truncated window leaks in.
    for line in result.lines:
        assert line.startswith("line-"), f"truncated fragment leaked: {line!r}"


def test_file_ending_mid_line_drops_partial_final(tmp_path: Path) -> None:
    log = tmp_path / "midline.log"
    log.write_bytes(b"complete-line\nin-progress-write")

    result = tail_transcript(log, max_lines=10, max_bytes=4096)

    assert result is not None
    assert result.partial_final is True
    assert result.lines == ("complete-line",)


def test_max_lines_caps_returned_window(tmp_path: Path) -> None:
    log = tmp_path / "many.log"
    lines = [f"row-{i}\n".encode() for i in range(20)]
    log.write_bytes(b"".join(lines))

    result = tail_transcript(log, max_lines=5, max_bytes=4096)

    assert result is not None
    assert len(result.lines) == 5
    assert result.lines == ("row-15", "row-16", "row-17", "row-18", "row-19")
    assert result.truncated is False


def test_negative_args_raise_value_error(tmp_path: Path) -> None:
    log = tmp_path / "x.log"
    log.write_bytes(b"hi\n")
    with pytest.raises(ValueError):
        tail_transcript(log, max_lines=-1)
    with pytest.raises(ValueError):
        tail_transcript(log, max_bytes=-1)
