"""Tail a transcript log file from disk.

The Flow page (Step U2) calls `tail_transcript(<run_dir>/transcripts/<role>.log)`
on every Streamlit re-run. POSIX file reads are atomic at the syscall
level, so concurrent writes from a running role workflow are safe.
Worst case is reading 0 bytes (empty `TranscriptTail`).

Mid-line partial reads (file appended-to between our seek + read and
our split) surface via `partial_final=True` so the UI can hint
"line in progress".
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TranscriptTail:
    """Snapshot of the last N lines of a transcript file."""

    path: Path
    lines: tuple[str, ...]
    truncated: bool
    size_bytes: int
    partial_final: bool


def tail_transcript(
    path: Path,
    *,
    max_lines: int = 200,
    max_bytes: int = 65536,
) -> TranscriptTail | None:
    """Read the last `max_lines` complete lines from `path`.

    Returns `None` if the file does not exist. Returns a `TranscriptTail`
    with empty `lines` and `size_bytes=0` if the file is zero-byte (so
    callers can distinguish "no file" from "empty file" at render time).

    The read window is bounded by `max_bytes` to keep Streamlit re-runs
    cheap regardless of transcript size; `truncated=True` when the file
    is larger than the window.

    `partial_final=True` indicates the file did NOT end in `\\n` at read
    time -- the last line is being appended right now or the writer
    crashed mid-line. The partial final fragment is DROPPED from `lines`
    so callers never see a half-written record.
    """
    if max_lines < 0 or max_bytes < 0:
        raise ValueError("max_lines and max_bytes must be non-negative")
    if not path.exists():
        return None
    try:
        size_bytes = path.stat().st_size
    except OSError as exc:
        logger.warning("transcript_tail.stat_failed", extra={"path": str(path), "error": str(exc)})
        return None

    if size_bytes == 0:
        return TranscriptTail(
            path=path,
            lines=(),
            truncated=False,
            size_bytes=0,
            partial_final=False,
        )

    # Seek backwards from EOF to `max_bytes` (or 0 if file is smaller).
    read_size = min(size_bytes, max_bytes)
    truncated = size_bytes > max_bytes
    try:
        with path.open("rb") as fh:
            fh.seek(-read_size, os.SEEK_END)
            data = fh.read(read_size)
    except OSError as exc:
        logger.warning("transcript_tail.read_failed", extra={"path": str(path), "error": str(exc)})
        return None

    # Decode tolerantly -- transcripts are utf-8 in production, but a
    # mid-character read (we sliced by bytes) could land mid-codepoint.
    text = data.decode("utf-8", errors="replace")

    # `partial_final` is keyed off the FILE's final byte, not the
    # window's. If we read the whole file (read_size == size_bytes) and
    # the last byte is `\n`, the file ends cleanly. Otherwise partial.
    partial_final = not text.endswith("\n")

    # Split into lines. If we landed in the middle of the file
    # (truncated=True), the first fragment is also a partial line; drop
    # it. The final fragment is dropped iff partial_final.
    #
    # Normalize CRLF -> LF before splitting so transcripts written on a
    # Windows host (developer laptop) tail identically to those written
    # on the WSL2 substrate.
    text = text.replace("\r\n", "\n")
    parts = text.split("\n")
    # Defensive: strip any leftover lone-CR characters that survived
    # (e.g. mid-line `\r` from progress bars). The Flow page renders
    # each line in a code block; a stray CR triggers carriage-return
    # rendering glitches.
    parts = [p.rstrip("\r") for p in parts]
    if partial_final:
        # Last element is the in-progress (or aborted) tail -- drop it.
        parts = parts[:-1]
    else:
        # File ended in \n => split produces a trailing empty string.
        if parts and parts[-1] == "":
            parts = parts[:-1]

    if truncated and parts:
        # First fragment likely truncated mid-line -- drop it to avoid
        # surfacing a half-line to the operator.
        parts = parts[1:]

    if len(parts) > max_lines:
        parts = parts[-max_lines:]

    return TranscriptTail(
        path=path,
        lines=tuple(parts),
        truncated=truncated,
        size_bytes=size_bytes,
        partial_final=partial_final,
    )
