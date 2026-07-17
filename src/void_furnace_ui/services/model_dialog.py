"""Parse + enumerate role transcripts for the Model Dialog page.

The agentic coder/critic loop (``models/llamacpp_agentic.py`` and the
shared ``ollama_agentic`` path) writes a structured transcript to
``runs/<run_id>/transcripts/<role>.log`` shaped as:

    ===== ITERATION 1: model turn =====
    model_content: <the model's reasoning, possibly multi-line>
    tool_calls: 1

    -> TOOL CALL [<id>]: write_file(path='...', content='...')
    <- TOOL RESULT:
    OK: wrote 2028 bytes to src/...

    ===== ITERATION 2: model turn =====
    ...
    (no tool calls -> model considers task done)
    ----- STDERR -----
    <stderr, empty on success>

This module turns that flat text into structured :class:`DialogTurn`
records (one per iteration) so the page can render each turn as its own
collapsible block instead of one giant scrolling log, and enumerates the
``runs/`` tree so the page can pick a run by issue + role.

Pure data layer -- NO ``streamlit`` import (enforced by
``tests/test_void_furnace_ui/test_no_streamlit_in_services.py``). The
rendering lives in ``pages/5_Model_Dialog.py``.

Graceful degradation: a transcript with NO ``===== ITERATION`` markers
(e.g. the claude-subprocess ``--output-format json`` envelope shape, or a
crash before the first turn) parses to zero turns with the whole body in
``preamble`` -- the page falls back to showing it raw. The parser never
raises on malformed input.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

from void_furnace.run_dir import read_meta

logger = logging.getLogger(__name__)

# The three role names the factory writes transcripts for, in lifecycle
# order. Used to order role tabs and to probe for transcript files.
ROLES: tuple[str, ...] = ("triage", "coder", "validator")

# Separator ``run_dir.write_transcript`` inserts between stdout and stderr.
# Kept in sync with ``run_dir._TRANSCRIPT_SEPARATOR`` (a copy, not an
# import, so a change there surfaces as a parser test failure rather than
# a silent coupling).
_STDERR_SEPARATOR = "----- STDERR -----"

_ITERATION_RE = re.compile(r"^=+\s*ITERATION\s+(\d+)\s*:.*$")
_TOOL_CALL_RE = re.compile(r"^->\s*TOOL CALL\s*\[(?P<id>[^\]]*)\]:\s*(?P<call>.*)$")
_TOOL_NAME_RE = re.compile(r"^(?P<name>[A-Za-z_][A-Za-z0-9_]*)\((?P<args>.*)\)$", re.DOTALL)

_MODEL_CONTENT_PREFIX = "model_content:"
_TOOL_RESULT_PREFIX = "<- TOOL RESULT:"
_TOOL_CALLS_META_PREFIX = "tool_calls:"


@dataclass(frozen=True)
class ToolExchange:
    """One tool call within a turn, paired with its result."""

    call_id: str
    name: str
    args: str
    result: str


@dataclass(frozen=True)
class DialogTurn:
    """One model turn (one ``===== ITERATION N =====`` block)."""

    index: int
    model_content: str
    exchanges: tuple[ToolExchange, ...]
    # Terminal/meta notes attached to this turn, e.g.
    # "(no tool calls -> model considers task done)",
    # "(max_iters=8 reached -> loop terminated)", or the
    # "(recovered N tool call(s) from message content ...)" hint.
    notes: tuple[str, ...]


@dataclass(frozen=True)
class ParsedDialog:
    """Structured view of one ``transcripts/<role>.log`` file."""

    turns: tuple[DialogTurn, ...]
    # Anything before the first ITERATION marker. For a non-agentic
    # transcript (no markers at all) this holds the ENTIRE stdout body --
    # the signal the page uses to fall back to a raw render.
    preamble: str
    stderr: str
    raw: str

    @property
    def is_structured(self) -> bool:
        """True when at least one turn was parsed (agentic-shaped log)."""
        return len(self.turns) > 0


@dataclass
class _TurnAccumulator:
    """Mutable scratch for one turn while parsing (collapsed to a frozen
    :class:`DialogTurn` at block close)."""

    index: int
    model_content_lines: list[str] = field(default_factory=list)
    exchanges: list[ToolExchange] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    # Pending tool call awaiting its result block.
    pending_call_id: str = ""
    pending_call_name: str = ""
    pending_call_args: str = ""
    pending_result_lines: list[str] = field(default_factory=list)
    has_pending_call: bool = False

    def flush_pending_call(self) -> None:
        if not self.has_pending_call:
            return
        self.exchanges.append(
            ToolExchange(
                call_id=self.pending_call_id,
                name=self.pending_call_name,
                args=self.pending_call_args,
                result="\n".join(self.pending_result_lines).strip("\n"),
            )
        )
        self.pending_call_id = ""
        self.pending_call_name = ""
        self.pending_call_args = ""
        self.pending_result_lines = []
        self.has_pending_call = False

    def finalize(self) -> DialogTurn:
        self.flush_pending_call()
        return DialogTurn(
            index=self.index,
            model_content="\n".join(self.model_content_lines).strip("\n"),
            exchanges=tuple(self.exchanges),
            notes=tuple(self.notes),
        )


def _split_tool_call(call: str) -> tuple[str, str]:
    """Split ``name(args)`` -> ``(name, args)``; degrade to ``(call, "")``.

    ``args`` are rendered via ``repr`` upstream so a single-line value is
    guaranteed, but we are tolerant of a missing closing paren.
    """
    match = _TOOL_NAME_RE.match(call.strip())
    if match:
        return match.group("name"), match.group("args")
    return call.strip(), ""


def parse_transcript(raw: str) -> ParsedDialog:
    """Parse a transcript log body into a :class:`ParsedDialog`.

    Tolerant of every malformed shape: empty input, no markers, a result
    block with no preceding call, a truncated final turn. Never raises.
    """
    # Peel stderr off the tail first (write_transcript joins
    # ``stdout + "\n----- STDERR -----\n" + stderr``). Split on the FIRST
    # occurrence so a stderr body that itself mentions the marker stays
    # intact.
    stdout_part = raw
    stderr_part = ""
    sep_idx = raw.find(_STDERR_SEPARATOR)
    if sep_idx != -1:
        stdout_part = raw[:sep_idx]
        stderr_part = raw[sep_idx + len(_STDERR_SEPARATOR) :]

    lines = stdout_part.splitlines()

    preamble_lines: list[str] = []
    turns: list[DialogTurn] = []
    current: _TurnAccumulator | None = None
    # Section the parser is currently appending free-text lines into:
    # "model" (model_content continuation), "result" (tool-result body),
    # or None (between markers / preamble).
    section: str | None = None

    for line in lines:
        stripped = line.strip()

        iter_match = _ITERATION_RE.match(stripped)
        if iter_match:
            if current is not None:
                turns.append(current.finalize())
            current = _TurnAccumulator(index=int(iter_match.group(1)))
            section = None
            continue

        if current is None:
            # Pre-first-iteration content -> preamble.
            preamble_lines.append(line)
            continue

        tool_call_match = _TOOL_CALL_RE.match(line)
        if tool_call_match:
            current.flush_pending_call()
            name, args = _split_tool_call(tool_call_match.group("call"))
            current.pending_call_id = tool_call_match.group("id")
            current.pending_call_name = name
            current.pending_call_args = args
            current.has_pending_call = True
            current.pending_result_lines = []
            section = None
            continue

        if line.startswith(_TOOL_RESULT_PREFIX):
            after = line[len(_TOOL_RESULT_PREFIX) :].strip()
            current.pending_result_lines = [after] if after else []
            section = "result"
            continue

        if line.startswith(_MODEL_CONTENT_PREFIX):
            after = line[len(_MODEL_CONTENT_PREFIX) :].lstrip()
            current.model_content_lines = [after] if after else []
            section = "model"
            continue

        if stripped.startswith(_TOOL_CALLS_META_PREFIX):
            # "tool_calls: N" -- a count marker; not rendered on its own.
            section = None
            continue

        if stripped.startswith("(") and stripped.endswith(")"):
            # A parenthetical note: "(no tool calls -> ...)",
            # "(max_iters=N reached -> ...)", "(recovered N tool call(s) ...)".
            current.notes.append(stripped)
            section = None
            continue

        # Free-text continuation line.
        if section == "model":
            current.model_content_lines.append(line)
        elif section == "result":
            current.pending_result_lines.append(line)
        # else: stray blank/garbage between markers -- drop.

    if current is not None:
        turns.append(current.finalize())

    return ParsedDialog(
        turns=tuple(turns),
        preamble="\n".join(preamble_lines).strip("\n"),
        stderr=stderr_part.strip("\n"),
        raw=raw,
    )


# ---------------------------------------------------------------------------
# Run enumeration over runs/<run_id>/
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RunRef:
    """One ``runs/<run_id>/`` directory's identity + transcript inventory."""

    run_id: str
    issue_number: int | None
    role: str | None
    iteration_id: int | None
    started_at: str | None
    ended_at: str | None
    exit_code: int | None
    killed: bool
    # Role names with a ``transcripts/<role>.log`` present on disk.
    transcript_roles: tuple[str, ...]

    @property
    def is_live(self) -> bool:
        """True when the run has started but not finalized (no ``ended_at``)."""
        return self.started_at is not None and self.ended_at is None and not self.killed


def transcript_path(runs_dir: Path, run_id: str, role: str) -> Path:
    """Absolute path to a role's transcript file (existence not checked)."""
    return runs_dir / run_id / "transcripts" / f"{role}.log"


def read_transcript(path: Path, *, max_bytes: int = 1_048_576) -> str | None:
    """Read a transcript file whole (capped), or None if absent/unreadable.

    Unlike ``transcript_tail.tail_transcript`` (last N lines, for the Flow
    detail strip) this returns the FULL body so the Model Dialog page can
    render every turn. Capped at ``max_bytes`` (1 MiB default) -- a
    transcript larger than that is read from the TAIL so the most recent
    turns survive, with a leading truncation marker. Returns ``""`` for a
    present-but-empty file so callers distinguish "no file" from "no
    content yet".
    """
    if max_bytes < 0:
        raise ValueError("max_bytes must be non-negative")
    if not path.exists():
        return None
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(-max_bytes, 2)
                data = fh.read(max_bytes)
                prefix = b"[... earlier turns truncated ...]\n"
            else:
                data = fh.read()
                prefix = b""
    except OSError as exc:
        logger.warning("model_dialog.read_failed", extra={"path": str(path), "error": str(exc)})
        return None
    return (prefix + data).decode("utf-8", errors="replace").replace("\r\n", "\n")


def _transcript_roles(runs_dir: Path, run_id: str) -> tuple[str, ...]:
    """Role names with a non-... transcript file present, lifecycle-ordered."""
    tdir = runs_dir / run_id / "transcripts"
    present: list[str] = []
    try:
        names = {p.name for p in tdir.iterdir()} if tdir.is_dir() else set()
    except OSError:
        return ()
    for role in ROLES:
        if f"{role}.log" in names:
            present.append(role)
    # Surface any non-standard *.log too (defensive: a future role).
    for name in sorted(names):
        if name.endswith(".log"):
            role = name[: -len(".log")]
            if role not in present:
                present.append(role)
    return tuple(present)


def _read_run_ref(runs_dir: Path, run_id: str) -> RunRef | None:
    """Build a :class:`RunRef` from ``runs/<run_id>/meta.json``, or None."""
    meta = read_meta(runs_dir, run_id)
    if not meta:
        return None
    issue = meta.get("issue_number")
    iteration = meta.get("iteration_id")
    exit_code = meta.get("exit_code")
    return RunRef(
        run_id=run_id,
        issue_number=issue if isinstance(issue, int) and not isinstance(issue, bool) else None,
        role=str(meta["role"]) if isinstance(meta.get("role"), str) else None,
        iteration_id=iteration
        if isinstance(iteration, int) and not isinstance(iteration, bool)
        else None,
        started_at=str(meta["started_at"]) if isinstance(meta.get("started_at"), str) else None,
        ended_at=str(meta["ended_at"]) if isinstance(meta.get("ended_at"), str) else None,
        exit_code=exit_code
        if isinstance(exit_code, int) and not isinstance(exit_code, bool)
        else None,
        killed=bool(meta.get("killed")),
        transcript_roles=_transcript_roles(runs_dir, run_id),
    )


def scan_runs(runs_dir: Path) -> tuple[RunRef, ...]:
    """Return every parseable run, newest ``started_at`` first.

    Null-tolerant: a missing ``runs_dir``, an unreadable dir, or a run
    with no/unparseable ``meta.json`` is skipped rather than raising.
    """
    if not runs_dir.exists() or not runs_dir.is_dir():
        return ()
    try:
        children = [c for c in runs_dir.iterdir() if c.is_dir()]
    except OSError as exc:
        logger.warning("model_dialog.runs_iter_failed", extra={"error": str(exc)})
        return ()
    refs: list[RunRef] = []
    for child in children:
        ref = _read_run_ref(runs_dir, child.name)
        if ref is not None:
            refs.append(ref)
    # Sort by started_at desc (ULID run_ids order the same, but started_at
    # is the authoritative clock). None sorts last.
    refs.sort(key=lambda r: r.started_at or "", reverse=True)
    return tuple(refs)


def runs_for_issue(runs: tuple[RunRef, ...], issue_number: int) -> tuple[RunRef, ...]:
    """Filter an already-scanned run list to one issue (newest first)."""
    return tuple(r for r in runs if r.issue_number == issue_number)


def issues_with_runs(runs: tuple[RunRef, ...]) -> tuple[int, ...]:
    """Distinct issue numbers that have at least one run, newest activity first.

    Order follows the (newest-first) run order so the most recently-active
    issue is the natural default for the page's picker.
    """
    seen: list[int] = []
    for r in runs:
        if r.issue_number is not None and r.issue_number not in seen:
            seen.append(r.issue_number)
    return tuple(seen)


def latest_run_per_role(runs: tuple[RunRef, ...]) -> dict[str, RunRef]:
    """Map each role -> its newest run within the supplied (sorted) list.

    A run is attributed to a role if either its ``meta.role`` matches OR it
    carries that role's transcript file (covers multi-transcript run dirs).
    ``runs`` is assumed newest-first, so the first hit per role wins.
    """
    out: dict[str, RunRef] = {}
    for r in runs:
        candidate_roles = set(r.transcript_roles)
        if r.role:
            candidate_roles.add(r.role)
        for role in candidate_roles:
            out.setdefault(role, r)
    return out


def active_run(runs: tuple[RunRef, ...]) -> RunRef | None:
    """Return the newest run still in flight (``is_live``), or None.

    Used by the page's 'Live now' panel. A stranded run (killed mid-flight
    but never finalized) is excluded via the ``killed`` guard in
    :attr:`RunRef.is_live`; a truly hung run will still surface here, which
    is the correct signal (it IS the most recent activity).
    """
    for r in runs:  # newest-first
        if r.is_live:
            return r
    return None
