"""False-reject backlog format + filesystem round-trip (Phase J Step 5).

The needs-human triage judge (J2/J3) classifies each ``factory:needs-human``
escalation into ``false_reject`` / ``mis_scope`` / ``genuine``. A
``false_reject`` verdict means the FACTORY's own gate (validator / critic)
wrongly rejected a PR that should have shipped -- a self-improvement signal,
not an operator chore. J5 makes that signal VISIBLE on disk: each routed
``false_reject`` writes one structured finding to the
``harness/false_rejects/`` backlog, which the operator-triggered Phase N
proposer reads (via :mod:`void_furnace.autoresearch.feedback`) as
self-improvement fuel.

SURFACE, NEVER MASK. A noisy false-reject queue is the point -- it is the
raw material the proposer thrives on. These files are visible, append-only,
and never auto-consumed; the proposer stays operator-triggered. J5 only
makes the signal available + visible.

HOLDOUT BOUNDARY (CLAUDE.md "holdout principle" / KDD-2). A
:class:`FalseRejectFinding` carries ONLY validator-/spec-derived,
holdout-safe fields: the issue number, the PR head SHA, the judge's
confidence, and the judge's own ``reasoning`` + ``proposed_action`` text.
It carries NO coder-internal artifact -- no transcript, no run-dir, no
role-stdout. The triage judge itself never sees coder artifacts (its
:class:`~void_furnace.judges.context.EscalationContext` is validator-visible
only), so a finding written from a verdict cannot leak one. Do NOT add a
coder-internal field to this dataclass.

FORMAT -- ALL fields in the YAML frontmatter (round-trip is provably exact).
Every field, including the free-text ``reasoning`` + ``proposed_action``, is
stored in the ``---``-delimited YAML frontmatter, written via
``yaml.safe_dump`` and read back via ``yaml.safe_load``. A human-readable
body (an H1 + two ``## `` sections echoing the two free-text fields) is
ALSO rendered for an auditor skimming the file, but it is NOT parsed back --
:func:`_read_finding` reads every field from the frontmatter, so the
write -> read round-trip is byte-exact for ARBITRARY ``reasoning`` /
``proposed_action`` text, including text that itself contains lines like
``## Reasoning``, ``## Proposed action``, or ``---``.

DIVERGENCE FROM :mod:`void_furnace.autoresearch.improvement` (deliberate).
improvement.py stores its free-text fields as ``## ``-delimited markdown
BODY sections and parses them back, with the stated rationale of "avoiding
YAML multi-line escaping (folded vs literal scalars, indent leakage)". That
rationale is about HUMAN-edited YAML, where folded-vs-literal ambiguity and
indent leakage make hand-authored multi-line scalars error-prone. THIS
module's findings are MACHINE-written (``yaml.safe_dump``) and
MACHINE-read (``yaml.safe_load``): safe_dump emits a quoted or block scalar
for any multi-line / special-char string and safe_load reconstructs the
EXACT string, so the round-trip is reliable and collision-proof -- unlike a
``## ``-heading-delimited body, where a free-text field containing a line
that matches a section heading would mis-route or truncate content (a
corrupted finding feeding the Phase N proposer). Frontmatter-for-everything
is the simpler, provably-exact choice for a write-via-safe_dump /
read-via-safe_load record; improvement.py's body-section format is kept for
its own (human-edit-friendly) reasons. A small LOCAL frontmatter parser is
used (rather than importing improvement.py's private helpers) so this module
owns its format outright and stays decoupled from the Improvement schema.
"""

from __future__ import annotations

import dataclasses
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from ulid import ULID

logger = logging.getLogger(__name__)

# Human-readable body section headings below the H1 title. These label the
# rendered (NOT parsed-back) echo of the two free-text fields for an auditor
# skimming the file; the authoritative copy of every field lives in the YAML
# frontmatter, so a heading-shaped line inside the free text cannot corrupt
# the round-trip (it is just body text -- never re-read).
_SECTION_REASONING = "Reasoning"
_SECTION_PROPOSED_ACTION = "Proposed action"

# The H1 title every finding carries. Fixed prose -- the per-finding signal
# lives in the frontmatter, not the title.
_TITLE = "Needs-human false-reject (factory gate error)"


@dataclass(frozen=True)
class FalseRejectFinding:
    """One holdout-safe false-reject finding written to the backlog.

    HOLDOUT-SAFE FIELDS ONLY -- every field here is validator-/spec-derived
    or judge-emitted; none is a coder-internal artifact. See the module
    docstring's "HOLDOUT BOUNDARY" note. Adding a coder field (transcript,
    run_dir, stdout, ...) would breach the holdout principle and is forbidden
    by the holdout test in ``tests/test_judges/test_false_reject_backlog.py``.

    Attributes:
        id: A ULID string (lexicographically time-sortable; newest = highest).
        issue_number: The escalated issue number on the target repo.
        head_sha: The PR head SHA the verdict was for (``""`` when the
            escalation had no open PR).
        confidence: The judge's confidence in ``[0.0, 1.0]``.
        reasoning: The judge's one-paragraph rationale (validator-/spec-
            derived; treated as DATA by the proposer's RN11 fence).
        proposed_action: The judge's short human-prose next step.
        recorded_at: ISO 8601 UTC timestamp the finding was written.
    """

    id: str
    issue_number: int
    head_sha: str
    confidence: float
    reasoning: str
    proposed_action: str
    recorded_at: str


def write_finding(
    backlog_dir: Path,
    *,
    issue_number: int,
    head_sha: str,
    confidence: float,
    reasoning: str,
    proposed_action: str,
    ts: str | None = None,
) -> Path:
    """Write one false-reject finding to ``backlog_dir/<ulid>.md``; return the path.

    Generates a fresh ULID for the finding id (non-deterministic -- callers
    that need the path back must use the returned value, not predict the id).
    Creates ``backlog_dir`` if missing. The record stores EVERY field
    (``id`` / ``issue_number`` / ``head_sha`` / ``confidence`` / ``reasoning``
    / ``proposed_action`` / ``recorded_at``) in the ``---``-delimited YAML
    frontmatter (so the round-trip is byte-exact for arbitrary free text),
    followed by a human-readable ``## Reasoning`` + ``## Proposed action``
    body that echoes the two free-text fields for an auditor but is NOT
    parsed back. See the module docstring's FORMAT note.

    Args:
        backlog_dir: The ``harness/false_rejects/`` directory (or a test
            tmp dir).
        issue_number: The escalated issue number.
        head_sha: The PR head SHA the verdict was for (``""`` if no PR).
        confidence: The judge's confidence in ``[0.0, 1.0]``.
        reasoning: The judge's rationale (holdout-safe text).
        proposed_action: The judge's proposed next step (holdout-safe text).
        ts: Override for ``recorded_at`` (tests pin it); defaults to
            ``datetime.now(UTC).isoformat()``.

    Returns:
        The absolute path of the written ``<ulid>.md`` file.
    """
    finding_id = str(ULID())
    recorded_at = ts if ts is not None else datetime.now(UTC).isoformat()
    finding = FalseRejectFinding(
        id=finding_id,
        issue_number=issue_number,
        head_sha=head_sha,
        confidence=confidence,
        reasoning=reasoning,
        proposed_action=proposed_action,
        recorded_at=recorded_at,
    )
    backlog_dir.mkdir(parents=True, exist_ok=True)
    path = backlog_dir / f"{finding_id}.md"
    path.write_text(_render_markdown(finding), encoding="utf-8")
    return path


def read_findings(backlog_dir: Path, k: int = 10) -> list[FalseRejectFinding]:
    """Return up to ``k`` findings from ``backlog_dir``, newest-first.

    Globs ``*.md``, sorts by filename DESCENDING (the filename is the ULID,
    which is lexicographically time-sortable, so DESC == newest-first), parses
    each, and takes the first ``k``.

    Graceful, mirroring :func:`feedback.recent_rejections`' discipline:

    - A missing ``backlog_dir`` -> ``[]`` (no error).
    - A malformed ``.md`` file -> skipped with a ``logger.warning`` (the
      sweep continues with a shorter list rather than crashing).

    Args:
        backlog_dir: The ``harness/false_rejects/`` directory.
        k: Maximum number of findings to return (default 10).

    Returns:
        Newest-first list of :class:`FalseRejectFinding`; ``[]`` when the
        directory is absent or every file is unparseable.
    """
    if not backlog_dir.is_dir():
        return []

    # ULID filenames are lexicographically time-sortable; reverse == newest
    # first. Sort by name, not mtime, so the ordering is deterministic and
    # independent of filesystem timestamp resolution.
    paths = sorted(backlog_dir.glob("*.md"), key=lambda p: p.name, reverse=True)

    out: list[FalseRejectFinding] = []
    for path in paths:
        if len(out) >= k:
            break
        try:
            out.append(_read_finding(path))
        except (OSError, ValueError) as exc:
            logger.warning(
                "judges.false_reject_backlog.skip_malformed path=%s error=%s",
                path,
                exc,
            )
            continue
    return out


# ---------------------------------------------------------------------
# Internal: render + parse (module-private; this module owns the format)
# ---------------------------------------------------------------------


def _render_markdown(finding: FalseRejectFinding) -> str:
    """Render a finding to its on-disk markdown form.

    EVERY field -- including the free-text ``reasoning`` + ``proposed_action``
    -- is serialized into the YAML frontmatter via ``yaml.safe_dump`` (which
    emits a quoted/block scalar for any multi-line or special-char string, so
    the round-trip is exact regardless of content). A human-readable ``##``
    body echoing the two free-text fields is rendered AFTER the frontmatter
    for an auditor skimming the file, but it is NOT parsed back -- so a
    free-text field that itself contains a ``## Reasoning`` / ``---`` line
    cannot corrupt the round-trip. See the module docstring's FORMAT note +
    its DIVERGENCE-FROM-improvement.py rationale.
    """
    frontmatter_fields: dict[str, Any] = {
        "id": finding.id,
        "issue_number": finding.issue_number,
        "head_sha": finding.head_sha,
        "confidence": finding.confidence,
        "reasoning": finding.reasoning,
        "proposed_action": finding.proposed_action,
        "recorded_at": finding.recorded_at,
    }
    frontmatter = yaml.safe_dump(
        frontmatter_fields,
        sort_keys=False,
        default_flow_style=False,
        allow_unicode=True,
    ).strip()

    # Human-readable echo of the two free-text fields. NOT parsed back (the
    # authoritative copy is in the frontmatter above), so heading-shaped or
    # ``---`` lines inside the free text are harmless here.
    parts: list[str] = []
    parts.append("---")
    parts.append(frontmatter)
    parts.append("---")
    parts.append("")
    parts.append(f"# {_TITLE}")
    parts.append("")
    parts.append(f"## {_SECTION_REASONING}")
    parts.append("")
    parts.append(finding.reasoning.strip())
    parts.append("")
    parts.append(f"## {_SECTION_PROPOSED_ACTION}")
    parts.append("")
    parts.append(finding.proposed_action.strip())
    return "\n".join(parts) + "\n"


def _read_finding(path: Path) -> FalseRejectFinding:
    """Parse one ``<ulid>.md`` into a :class:`FalseRejectFinding`.

    Round-trips with :func:`_render_markdown`. EVERY field is read from the
    YAML frontmatter (never from the human-readable body), so the round-trip
    is byte-exact for arbitrary ``reasoning`` / ``proposed_action`` text.
    Raises ``ValueError`` on a malformed frontmatter block, a missing required
    field, or a wrongly-typed scalar -- :func:`read_findings` catches these
    and skips the file.
    """
    text = path.read_text(encoding="utf-8")
    frontmatter = _split_frontmatter(text, path)

    try:
        id_ = str(frontmatter["id"])
        head_sha = str(frontmatter["head_sha"])
        recorded_at = str(frontmatter["recorded_at"])
        reasoning = str(frontmatter["reasoning"])
        proposed_action = str(frontmatter["proposed_action"])
    except KeyError as exc:
        raise ValueError(f"{path}: frontmatter missing required field {exc}") from exc

    raw_issue = frontmatter.get("issue_number")
    # bool is an int subclass; reject a True/False masquerading as a number.
    if not isinstance(raw_issue, int) or isinstance(raw_issue, bool):
        raise ValueError(
            f"{path}: frontmatter issue_number must be an int, got {type(raw_issue).__name__}"
        )
    issue_number = raw_issue

    raw_conf = frontmatter.get("confidence")
    if isinstance(raw_conf, bool) or not isinstance(raw_conf, (int, float)):
        raise ValueError(
            f"{path}: frontmatter confidence must be a number, got {type(raw_conf).__name__}"
        )
    confidence = float(raw_conf)

    return FalseRejectFinding(
        id=id_,
        issue_number=issue_number,
        head_sha=head_sha,
        confidence=confidence,
        reasoning=reasoning,
        proposed_action=proposed_action,
        recorded_at=recorded_at,
    )


def _split_frontmatter(text: str, path: Path) -> dict[str, Any]:
    """Return the frontmatter mapping from a finding file.

    The frontmatter is the block between the first two document-delimiter
    lines. The delimiter is matched EXACTLY (``line == "---"``, no leading
    whitespace) -- NOT ``line.strip() == "---"``. This is load-bearing for the
    frontmatter-everything format: ``yaml.safe_dump`` renders a multi-line
    free-text field (``reasoning`` / ``proposed_action``) as a quoted scalar
    whose continuation lines are INDENTED, so a field whose text contains a
    line ``---`` emits an indented ``  ---`` continuation. A ``.strip()``-based
    match would mistake that continuation for the closing delimiter and cut
    the frontmatter mid-scalar (-> a YAML scan error -> the finding is dropped
    as malformed). Matching the delimiter at column 0 keeps the round-trip
    exact for arbitrary free text. (improvement.py uses ``.strip()`` safely
    only because its frontmatter scalars never contain newlines -- its
    free text lives in the body, not the frontmatter.)

    Raises ``ValueError`` if either delimiter is missing or the YAML is not a
    mapping. The body after the frontmatter is human-readable only and is NOT
    returned (every field is read from the frontmatter). Local helper so this
    module owns its format.
    """
    lines = text.splitlines()
    if not lines or lines[0] != "---":
        raise ValueError(f"{path}: missing opening '---' frontmatter delimiter")
    end_idx: int | None = None
    for i in range(1, len(lines)):
        # Match the delimiter EXACTLY at column 0 -- an indented "  ---" is a
        # multi-line-scalar continuation line, not a document delimiter.
        if lines[i] == "---":
            end_idx = i
            break
    if end_idx is None:
        raise ValueError(f"{path}: missing closing '---' frontmatter delimiter")
    frontmatter_text = "\n".join(lines[1:end_idx])
    parsed: Any = yaml.safe_load(frontmatter_text) if frontmatter_text.strip() else {}
    if not isinstance(parsed, dict):
        raise ValueError(f"{path}: frontmatter YAML must be a mapping, got {type(parsed).__name__}")
    return parsed


def holdout_safe_field_names() -> frozenset[str]:
    """Return the dataclass field names -- for the holdout regression test.

    Exposed so the holdout test can assert the field set is disjoint from a
    coder-internal blocklist without reaching into ``dataclasses`` itself.
    """
    return frozenset(f.name for f in dataclasses.fields(FalseRejectFinding))


__all__ = ["FalseRejectFinding", "holdout_safe_field_names", "read_findings", "write_finding"]
