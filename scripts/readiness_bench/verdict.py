"""Readiness verdict re-exports + the bench's lenient LLM-output parser.

The verdict SCHEMA -- :data:`ReadinessBucket`, the derived
:data:`VALID_BUCKETS`, and the :class:`ReadinessVerdict` dataclass -- now lives
in PRODUCTION at :mod:`void_furnace.readiness.verdict`, promoted out of this
bench in Phase RG Step 2 so there is ONE source of truth. This module simply
re-exports those (the rest of the bench keeps importing them from
``scripts.readiness_bench.verdict``) and adds the BENCH-ONLY
:func:`parse_readiness_verdict`.

:func:`parse_readiness_verdict` is the lenient parser that digs a verdict out of
raw LLM output. It is research-only tooling -- the deterministic production judge
emits a :class:`ReadinessVerdict` directly and needs no parsing -- so it stays
here rather than shipping in the factory. It operates on the promoted
:class:`ReadinessVerdict`.

SAFETY PROPERTY -- "fail toward NOT waving through." A readiness gate exists
to keep infeasible work off the coder and in front of a human. So any
response that cannot be trusted (malformed JSON, wrong top-level type,
unknown bucket value, non-numeric confidence) must fall back to a bucket
that routes to human review, NEVER one that admits the issue to the coder.
The two admit-ish buckets are ``TRACTABLE`` (admit) and ``ENRICHABLE``
(enrich-then-admit); the two escalate buckets are ``INTRACTABLE`` and
``BLOCKED``. The fail-safe default is therefore :data:`SAFE_DEFAULT_BUCKET`
= ``INTRACTABLE`` (escalate), kept as a named constant so the choice is
explicit and auditable. This mirrors the triage judge's "fail toward the
human" (``genuine``) property.
"""

from __future__ import annotations

import json
from typing import Any

from void_furnace.readiness.verdict import (
    VALID_BUCKETS,
    ReadinessBucket,
    ReadinessVerdict,
)

__all__ = [
    "SAFE_DEFAULT_BUCKET",
    "VALID_BUCKETS",
    "ReadinessBucket",
    "ReadinessVerdict",
    "parse_readiness_verdict",
]

#: The fail-toward-safe bucket. An untrustworthy verdict must escalate to a
#: human, never admit the issue to the coder -- see the module docstring. This
#: is a BENCH/parser policy constant (the deterministic production judge never
#: fails toward safe -- it always resolves to a concrete rule), so it lives here
#: rather than in the promoted production schema.
SAFE_DEFAULT_BUCKET: ReadinessBucket = "INTRACTABLE"


def _safe_default(reasoning: str, *, bucket: ReadinessBucket) -> ReadinessVerdict:
    """Build the fail-toward-safe verdict (confidence 0.0, no enrichment)."""
    return ReadinessVerdict(bucket=bucket, confidence=0.0, reasoning=reasoning, enrichment="")


def _snippet(text: str, *, limit: int = 200) -> str:
    """One-line, length-bounded snippet of ``text`` for failure reasoning."""
    collapsed = " ".join(text.split())
    if len(collapsed) > limit:
        return collapsed[:limit] + "..."
    return collapsed


def _extract_json_object(raw_text: str) -> str:
    """Best-effort extraction of a single top-level JSON object from prose.

    Mirrors ``needs_human_triage._extract_json_object``. Models with strong
    "emit only JSON" instructions still routinely preamble with a sentence
    or wrap the JSON in a ```json fence. We:

    1. Strip a single leading/trailing markdown fence if present.
    2. Find the FIRST ``{``.
    3. Walk forward tracking string state + brace depth to find the matching
       closing ``}``.
    4. Return that slice.

    If no balanced object is found, return the (fence-stripped) input so the
    downstream ``json.loads`` raises a clear error with full context.
    """
    text = raw_text.strip()
    if text.startswith("```"):
        first_newline = text.find("\n")
        if first_newline != -1:
            text = text[first_newline + 1 :]
        if text.endswith("```"):
            text = text[:-3]
        text = text.strip()
    open_idx = text.find("{")
    if open_idx == -1:
        return text
    depth = 0
    in_string = False
    escape_next = False
    for i in range(open_idx, len(text)):
        ch = text[i]
        if escape_next:
            escape_next = False
            continue
        if ch == "\\" and in_string:
            escape_next = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[open_idx : i + 1]
    return text


def _coerce_confidence(value: Any) -> float | None:
    """Coerce a JSON confidence value to a float clamped into ``[0.0, 1.0]``.

    Conservative choices (mirroring the triage judge):
      - Missing / non-numeric / NaN / inf -> ``None`` (caller treats the
        whole verdict as malformed -> safe default).
      - ``bool`` is rejected (``True`` / ``False`` is JSON-numeric in Python
        but not a meaningful confidence).
      - An out-of-range number is CLAMPED rather than rejected: a judge that
        emits ``1.2`` or ``-0.1`` is over/under-shooting a valid intent, so
        clamp to the boundary rather than fail the whole verdict.
    """
    if isinstance(value, bool):
        return None
    if not isinstance(value, (int, float)):
        return None
    f = float(value)
    # Reject NaN / inf (json.loads accepts them as floats by default).
    if f != f or f in (float("inf"), float("-inf")):
        return None
    if f < 0.0:
        return 0.0
    if f > 1.0:
        return 1.0
    return f


def parse_readiness_verdict(
    text: str, *, safe_default_bucket: ReadinessBucket = SAFE_DEFAULT_BUCKET
) -> ReadinessVerdict:
    """Parse one judge response into a :class:`ReadinessVerdict`.

    Lenient by design (matching the triage-judge convention):

    - A well-formed JSON object with keys ``bucket`` / ``confidence`` /
      ``reasoning`` / ``enrichment`` parses directly.
    - A PREAMBLE-PREFIXED response (prose before the JSON, or a ```json
      fenced block) is handled by digging the first balanced ``{...}`` out
      of the surrounding text (:func:`_extract_json_object`).

    On ANY failure -- unparseable JSON, non-object top-level, an
    out-of-range/unknown ``bucket`` value, or a missing/non-numeric
    ``confidence`` -- returns the fail-toward-safe verdict
    (``bucket=safe_default_bucket``, ``confidence=0.0``) whose ``reasoning``
    notes the failure with a short input snippet. ``safe_default_bucket``
    defaults to :data:`SAFE_DEFAULT_BUCKET` (``INTRACTABLE``); callers may
    override it but it must remain an escalate bucket.
    """
    candidate = _extract_json_object(text)

    try:
        obj: Any = json.loads(candidate)
    except (json.JSONDecodeError, ValueError, RecursionError):
        # RecursionError (a RuntimeError subclass, NOT a ValueError) is raised
        # by json.loads on deeply-nested input; the response is untrusted, so
        # it must fail toward safe like any other unparseable input rather
        # than crash the bench.
        return _safe_default(
            f"parse failure: response was not valid JSON; snippet: {_snippet(text)!r}",
            bucket=safe_default_bucket,
        )

    if not isinstance(obj, dict):
        return _safe_default(
            (
                f"parse failure: top-level JSON was {type(obj).__name__}, not an object; "
                f"snippet: {_snippet(text)!r}"
            ),
            bucket=safe_default_bucket,
        )

    raw_bucket = obj.get("bucket")
    if raw_bucket not in VALID_BUCKETS:
        return _safe_default(
            (
                f"parse failure: bucket {raw_bucket!r} is not one of "
                f"{list(VALID_BUCKETS)}; snippet: {_snippet(text)!r}"
            ),
            bucket=safe_default_bucket,
        )
    # raw_bucket is narrowed to a valid bucket string at runtime; the
    # assignment through the Literal type is sound because of the membership
    # check above.
    bucket: ReadinessBucket = raw_bucket

    confidence = _coerce_confidence(obj.get("confidence"))
    if confidence is None:
        return _safe_default(
            (
                f"parse failure: confidence {obj.get('confidence')!r} is missing or "
                f"non-numeric; snippet: {_snippet(text)!r}"
            ),
            bucket=safe_default_bucket,
        )

    reasoning_raw = obj.get("reasoning", "")
    reasoning = reasoning_raw if isinstance(reasoning_raw, str) else str(reasoning_raw)

    enrichment_raw = obj.get("enrichment", "")
    enrichment = enrichment_raw if isinstance(enrichment_raw, str) else str(enrichment_raw)

    return ReadinessVerdict(
        bucket=bucket,
        confidence=confidence,
        reasoning=reasoning,
        enrichment=enrichment,
    )
