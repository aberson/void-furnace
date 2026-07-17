"""Parse critic PR-comment markdown into a structured verdict.

Factory-side module (NOT under ``void_furnace_ui/``) so both factory
workflows (``workflows/coder.py`` will inject prior critic feedback into
the fix-pr coder prompt in R1) and the operator UI (``2_Flow.py`` will
render the loop progression in R3) can import without creating a
factory -> UI back-coupling.

The critic prompt at ``prompts/critic.md`` lines 77-78 emits ONLY two
markers in its output block:

    VERDICT: <PASS|NEEDS_FIX|REJECT>
    REASON: <one-paragraph reason -- what evidence drove the verdict>

There is no ``REQUIRED:`` marker. The validator workflow embeds
additional decoration around these markers when it posts the comment
(see ``workflows/validator.py:_format_comment``): a ``## Dark Factory
Validation`` heading, bold ``**Verdict:**`` / ``**Reason:**`` lines,
PR / head-SHA fields, and an HTML idempotency marker. Our parser is
tolerant of arbitrary surrounding markdown -- it just searches for
``VERDICT:`` anywhere in the body (case-insensitive) and the first
``REASON:`` line after it.

Parse failures (no ``VERDICT:`` match, or unknown token) return
``CriticVerdict(verdict="NEEDS_FIX", reason="parse_failure", ...)`` to
match the validator's reject-bias safety pattern (``NEEDS_FIX`` is
"coder gets another attempt" -- safer than ``REJECT`` on ambiguous
input). Missing/empty ``REASON:`` is rendered as
``"(no reason provided)"`` for the same parity reasons.

The dataclass intentionally carries no ``role`` or ``run_id`` field --
this parser is caller-agnostic. Compare ``workflows/validator.py``'s
``parse_verdict`` which hard-codes ``role="validator"`` and is bound to
its own run; that parser is fine for its in-process use but unsuitable
for parsing comments after the fact.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

# ``VERDICT:`` may appear anywhere in the comment body -- the validator
# wraps it in markdown formatting (``**Verdict:** PASS``), GitHub may
# add quoted-reply prefixes, etc. Case-insensitive; tolerates
# whitespace AND markdown bold/italic decoration (``*``) between the
# colon and the verdict token. The captured token is constrained to
# identifier characters (letters + underscore) so we don't accidentally
# absorb trailing ``**`` markdown markers; downstream we still upper-
# case + strip trailing ``:,.;`` for parity with the validator's
# normalization at ``workflows/validator.py:300``.
_VERDICT_LINE_RE = re.compile(r"VERDICT\s*:[\s*]*([A-Za-z_]+)", re.IGNORECASE)

# ``REASON:`` similarly tolerant of markdown bold/italic between the
# colon and the reason text. The capture stops at end-of-line; a
# multi-paragraph reason yields only the first line, matching the
# validator's behaviour (``workflows/validator.py:70``). Reasons that
# extend over multiple lines in a real critic comment would be
# unparseable safely either way.
_REASON_LINE_RE = re.compile(r"REASON\s*:[\s*]*(.+?)\s*$", re.IGNORECASE | re.MULTILINE)


# Public alias renamed from `Verdict` to avoid collision with
# `void_furnace.types.Verdict` (the validator's in-process dataclass).
# Importers wanting the literal use `CriticVerdictLiteral`; the dataclass
# itself is `CriticVerdict`.
CriticVerdictLiteral = Literal["PASS", "NEEDS_FIX", "REJECT"]


@dataclass(frozen=True)
class CriticVerdict:
    """A parsed critic verdict.

    Attributes:
        verdict: One of ``PASS`` / ``NEEDS_FIX`` / ``REJECT``. On parse
            failure, ``NEEDS_FIX`` (reject-bias safety per
            ``workflows/validator.py:309``).
        reason: The text after ``REASON:`` on its line, trimmed.
            ``"(no reason provided)"`` when missing.
            ``"parse_failure"`` when ``verdict`` parse failed.
        head_sha: The PR head SHA the verdict was for. Caller-supplied
            (the parser does not extract it from the comment body even
            though validator comments embed it -- callers already know
            this from the comment context and supplying it keeps the
            parser free of validator-specific format coupling).
        posted_at: ISO 8601 timestamp of the comment. Caller-supplied.
        raw_body: The unparsed markdown for debug / postmortem display.
    """

    verdict: CriticVerdictLiteral
    reason: str
    head_sha: str
    posted_at: str
    raw_body: str


def parse_critic_comment(
    body: str,
    *,
    head_sha: str = "",
    posted_at: str = "",
) -> CriticVerdict:
    """Parse one critic PR-comment body into a :class:`CriticVerdict`.

    Tolerant of arbitrary markdown decoration: searches for
    ``VERDICT:`` anywhere in ``body`` (case-insensitive), takes the
    FIRST match, then searches for the first ``REASON:`` line after the
    verdict's position.

    On any parse failure, returns a verdict of ``NEEDS_FIX`` with
    ``reason="parse_failure"`` -- the reject-bias safety pattern
    documented at ``workflows/validator.py:309``. The original body is
    always preserved as ``raw_body`` for downstream debug.
    """
    verdict_match = _VERDICT_LINE_RE.search(body)
    if verdict_match is None:
        return CriticVerdict(
            verdict="NEEDS_FIX",
            reason="parse_failure",
            head_sha=head_sha,
            posted_at=posted_at,
            raw_body=body,
        )
    token = verdict_match.group(1).strip().upper().rstrip(":,.;")
    if token == "PASS":
        verdict: CriticVerdictLiteral = "PASS"
    elif token == "NEEDS_FIX":
        verdict = "NEEDS_FIX"
    elif token == "REJECT":
        verdict = "REJECT"
    else:
        return CriticVerdict(
            verdict="NEEDS_FIX",
            reason="parse_failure",
            head_sha=head_sha,
            posted_at=posted_at,
            raw_body=body,
        )

    reason_match = _REASON_LINE_RE.search(body, verdict_match.end())
    reason = reason_match.group(1).strip() if reason_match is not None else ""
    if not reason:
        reason = "(no reason provided)"

    return CriticVerdict(
        verdict=verdict,
        reason=reason,
        head_sha=head_sha,
        posted_at=posted_at,
        raw_body=body,
    )
