"""Scan retrospectives + cross-reference merged PRs to find ripe-for-retro candidates.

The Retro launchpad page (Step U2) renders a "ripe" list of merged PRs
on the target repo that no retrospective has cited yet. The
`target-retro` skill convention (per its SKILL.md Phase 4 Output) is
that every retro lists its retro'd PRs as `PR #<N>` in the `## Context`
section.

This module reads the local filesystem (`documentation/retrospectives/`)
to enumerate retros, and accepts a tuple of `MergedPR` records (sourced
from `GhRunner.list_merged_prs`) to compute the set difference.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)


# Filename convention: <YYYY-MM-DD>-<target>.md (with optional
# `-<HHMM>` suffix when multiple retros land on the same day for the
# same target). Anchored at the start so a stray `2026-05-13-foo.md`
# substring inside a body file can't bypass it.
_FILENAME_RE = re.compile(
    r"^(?P<date>\d{4}-\d{2}-\d{2})-(?P<target>[A-Za-z0-9_.-]+?)(?:-\d{4})?\.md$"
)

# `PR #<N>` citation -- matches the target-retro skill spec. Word
# boundary on the trailing side so `PR #10` and `PR #10000` parse
# distinctly (no accidental subnumber matches).
_PR_CITE_RE = re.compile(r"PR\s+#(\d+)\b")


@dataclass(frozen=True)
class Retro:
    """One retrospective markdown file."""

    path: Path
    date: str  # "YYYY-MM-DD" from filename
    target: str  # "void_furnace_calc" or similar from filename
    pr_numbers_cited: tuple[int, ...]  # parsed from `PR #<N>` anywhere in the body


@dataclass(frozen=True)
class MergedPR:
    """A merged PR on the target repo (from `gh pr list --state merged --json ...`).

    Fields map 1:1 from gh's JSON: `number`, `title`, `mergedAt`, `url`.
    """

    number: int
    title: str
    merged_at: str
    url: str


@dataclass(frozen=True)
class RipePR:
    """A `MergedPR` with no matching retro citation.

    Same field set as `MergedPR`. The type distinction prevents passing
    an unchecked `MergedPR` where the caller expects a ripe one.
    """

    number: int
    title: str
    merged_at: str
    url: str


def list_retros(retros_dir: Path) -> tuple[Retro, ...]:
    """Scan `retros_dir/*.md` for retrospective files, parse + return sorted by date desc.

    Files whose names don't match the `<YYYY-MM-DD>-<target>.md` convention
    are skipped (log + drop). Body-read failures (OSError) similarly skip
    that file. Returns `()` if `retros_dir` doesn't exist (fresh
    checkout, paused factory).
    """
    if not retros_dir.exists() or not retros_dir.is_dir():
        return ()

    retros: list[Retro] = []
    for entry in sorted(retros_dir.iterdir()):
        if not entry.is_file() or entry.suffix != ".md":
            continue
        m = _FILENAME_RE.match(entry.name)
        if m is None:
            # Note: `extra` key MUST NOT be "name" -- it collides with
            # LogRecord's own `name` attribute (the logger name field)
            # and raises KeyError on makeRecord. Use `entry_name` instead.
            logger.debug(
                "retro_inventory.skip_filename",
                extra={"path": str(entry), "entry_name": entry.name},
            )
            continue
        try:
            body = entry.read_text(encoding="utf-8")
        except OSError as exc:
            logger.warning(
                "retro_inventory.read_failed",
                extra={"path": str(entry), "error": str(exc)},
            )
            continue
        pr_numbers = tuple(sorted({int(x) for x in _PR_CITE_RE.findall(body)}))
        retros.append(
            Retro(
                path=entry,
                date=m.group("date"),
                target=m.group("target"),
                pr_numbers_cited=pr_numbers,
            )
        )

    # Sort by date desc; tie-break on filename desc so multiple
    # same-day retros are deterministic.
    retros.sort(key=lambda r: (r.date, r.path.name), reverse=True)
    return tuple(retros)


def _parse_iso_utc(ts: str) -> datetime | None:
    """Parse an ISO8601 timestamp into a timezone-aware ``datetime``, or ``None``.

    Tolerates both common UTC suffixes:

      - ``Z`` (RFC3339, returned by the GitHub API:
        ``"2026-05-15T08:00:00Z"``).
      - ``+00:00`` (Python's ``datetime.now(UTC).isoformat()``:
        ``"2026-05-15T08:00:00+00:00"``).

    Cross-format comparison via raw lex compare is broken: at byte 19
    ``'Z'`` (0x5A) sorts greater than ``'+'`` (0x2B), so a PR merged
    BEFORE an iteration's start would lex-sort AFTER it and be wrongly
    admitted to the window. Normalizing to ``datetime`` objects makes
    the compare timezone-aware.

    Returns ``None`` on empty / unparseable input -- callers treat that
    as "fail closed: don't admit to the window."
    """
    if not ts:
        return None
    # Python's fromisoformat handles `Z` natively from CPython 3.11+,
    # but the replace fallback keeps this portable across the broader
    # subprocess-isoformat surface (e.g. a
    # ``"2026-05-15T08:00:00.123Z"`` value with millisecond fraction).
    candidate = ts.replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(candidate)
    except ValueError:
        return None


def retro_in_iteration_window(
    retro: Retro,
    started_at: str,
    ended_at: str | None,
    merged_prs_by_number: dict[int, MergedPR],
) -> bool:
    """Return True iff any of ``retro``'s cited PRs merged in the iteration window.

    Window is ``[started_at, ended_at or +inf)``, compared as
    timezone-aware ``datetime`` objects (see :func:`_parse_iso_utc`).
    An earlier iteration of this filter lex-compared raw ISO8601
    strings; that broke across the ``Z`` (gh) vs ``+00:00`` (Python
    ``isoformat()``) UTC-suffix mismatch (Phase A Step 3 iter-1 F2).

    Retros whose cited PRs are all absent from ``merged_prs_by_number``
    (e.g. the PR was closed not merged, or it's older than gh's default
    merged-PR list cap) fall through to ``False``. Unparseable
    timestamps on either side also fail closed -- the filter never
    admits a retro on garbage input.

    Pure function: no I/O, no side effects. Tested by
    ``test_retro_inventory.py`` including the cross-format case
    (``Z`` vs ``+00:00``) that motivated the fix.
    """
    started_at_dt = _parse_iso_utc(started_at)
    if started_at_dt is None:
        return False
    ended_at_dt = _parse_iso_utc(ended_at) if ended_at else None
    for pr_number in retro.pr_numbers_cited:
        pr = merged_prs_by_number.get(pr_number)
        if pr is None:
            continue
        merged_at_dt = _parse_iso_utc(pr.merged_at)
        if merged_at_dt is None:
            continue
        if merged_at_dt < started_at_dt:
            continue
        if ended_at_dt is not None and merged_at_dt > ended_at_dt:
            continue
        return True
    return False


def find_ripe_for_retro(
    merged_prs: tuple[MergedPR, ...], retros: tuple[Retro, ...]
) -> tuple[RipePR, ...]:
    """Return `merged_prs` whose `.number` is in NO `retros.pr_numbers_cited`.

    Sorted by `merged_at` desc (most recent first). Each returned
    `RipePR` is constructed from the source `MergedPR`'s fields.
    """
    cited: set[int] = set()
    for r in retros:
        cited.update(r.pr_numbers_cited)

    ripe = [
        RipePR(number=pr.number, title=pr.title, merged_at=pr.merged_at, url=pr.url)
        for pr in merged_prs
        if pr.number not in cited
    ]
    ripe.sort(key=lambda p: p.merged_at, reverse=True)
    return tuple(ripe)
