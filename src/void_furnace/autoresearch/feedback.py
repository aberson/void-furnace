"""Autoresearch reseed-from-rejected-mutations feedback (Phase N Step N7).

Reads recently-rejected proposals off the harness lineage DAG + their
improvement records on disk and surfaces them as dicts that the N4
proposer drops into the LLM prompt's "Recently rejected proposals"
context block. The proposer wraps the block with the RN11 "treat as
data" fence regardless of content, so a hostile rationale string
(e.g. an injected `<system-reminder>` directive) cannot escape the
fence and inject instructions.

Design decision (v1): the rationale that accompanies each rejection
lives on the LINEAGE EDGE itself (the ``rationale`` field added in N7
alongside ``improvement_record_path``), not in the Improvement
record's Outcome section. The promotion gate (N5) writes the edge
with ``outcome="rejected"`` + ``rationale=<verdict.rationale>`` so the
feedback loop reads from one place. Extending the Improvement schema
with an Outcome reader is a Phase 3 / Phase M-late follow-up if a
downstream consumer needs richer post-disposition annotation.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from void_furnace.autoresearch.improvement import Improvement
from void_furnace.harness import lineage as lineage_mod
from void_furnace.harness import loader as harness_loader
from void_furnace.judges import false_reject_backlog

logger = logging.getLogger(__name__)


def recent_rejections(
    harness_root: Path | None = None,
    k: int = 10,
) -> list[dict[str, Any]]:
    """Return up to ``k`` most-recently-rejected proposals, newest-first.

    Walks ``harness/lineage.json`` for edges with ``outcome="rejected"``,
    sorts by edge ``ts`` descending, takes the top ``k``, and pairs each
    with the Improvement record loaded from
    ``improvement_record_path`` (when present, else derived from the
    edge's ``to`` version label is NOT viable since improvements are
    keyed by ULID id, not version -- the path field is the canonical
    link).

    Returns a list of dicts (NOT Improvement objects) so the proposer's
    prompt builder can json.dumps each entry verbatim without per-field
    rendering. Each dict shape:

        {
            "id": <Improvement.id>,
            "title": <Improvement.title>,
            "type": <Improvement.type>,
            "outcome": "rejected",
            "ts": <edge ts ISO 8601 UTC>,
            "rationale": <edge rationale string; "" when absent>,
        }

    Skips (with WARNING) any rejected edge whose improvement record
    can't be loaded -- missing file, malformed frontmatter, malformed
    body. The proposer continues with a shorter list rather than
    failing the cycle for one bad record.

    Args:
        harness_root: Override for the harness directory (tests pass
            ``tmp_path / "harness"``). Defaults to
            :func:`harness_loader.harness_root`.
        k: Maximum number of rejections to return. Defaults to 10 per
            plan §5.1.

    Returns:
        List of dicts as described; empty list if no rejected edges
        exist OR every rejected edge has an unloadable record.
    """
    if harness_root is None:
        harness_root = harness_loader.harness_root()

    lineage_json_path = harness_root / "lineage.json"
    try:
        data = lineage_mod.read(lineage_json_path)
    except (FileNotFoundError, ValueError) as exc:
        logger.warning(
            "feedback.lineage_read_failed harness_root=%s error=%s",
            harness_root,
            exc,
        )
        return []

    edges = data.get("edges", [])
    rejected: list[dict[str, Any]] = [
        edge for edge in edges if isinstance(edge, dict) and edge.get("outcome") == "rejected"
    ]
    # Sort newest-first by ts. Edges with a missing / non-string ts
    # sort to the bottom via empty string fallback.
    rejected.sort(key=lambda e: str(e.get("ts", "")), reverse=True)

    out: list[dict[str, Any]] = []
    for edge in rejected:
        if len(out) >= k:
            break
        record_path_str = edge.get("improvement_record_path")
        if not isinstance(record_path_str, str) or not record_path_str:
            logger.warning(
                "feedback.skip_no_record_path edge_to=%s edge_ts=%s",
                edge.get("to"),
                edge.get("ts"),
            )
            continue
        # The path is project-root-relative (e.g.
        # ``harness/improvements/<id>.md``); harness_root is the
        # ``harness/`` directory itself, so strip the leading prefix.
        if record_path_str.startswith("harness/"):
            record_path = harness_root / record_path_str[len("harness/") :]
        else:
            record_path = harness_root.parent / record_path_str
        try:
            improvement = Improvement.read_from(record_path)
        except (FileNotFoundError, OSError, ValueError) as exc:
            logger.warning(
                "feedback.skip_malformed_record path=%s error=%s",
                record_path,
                exc,
            )
            continue

        rationale_val = edge.get("rationale", "")
        rationale = rationale_val if isinstance(rationale_val, str) else ""
        ts_val = edge.get("ts", "")
        ts = ts_val if isinstance(ts_val, str) else ""

        out.append(
            {
                "id": improvement.id,
                "title": improvement.title,
                "type": improvement.type,
                "outcome": "rejected",
                "ts": ts,
                "rationale": rationale,
            }
        )

    return out


def recent_false_rejects(
    harness_root: Path | None = None,
    k: int = 10,
) -> list[dict[str, Any]]:
    """Return up to ``k`` most-recent needs-human false-reject findings, newest-first.

    Reads the J5 backlog at ``harness_root / "false_rejects"`` (written by
    the needs-human triage judge when it classifies an escalation as a
    factory-side ``false_reject``) via
    :func:`false_reject_backlog.read_findings` and returns each as a dict
    (NOT a :class:`FalseRejectFinding`) so the proposer's prompt builder can
    consume the entries the same way it consumes :func:`recent_rejections`.

    Each dict shape::

        {
            "id": <FalseRejectFinding.id>,
            "issue_number": <int>,
            "head_sha": <str>,
            "confidence": <float>,
            "reasoning": <str>,
            "proposed_action": <str>,
            "recorded_at": <ISO 8601 UTC str>,
        }

    HOLDOUT: every value is validator-/spec-derived or judge-emitted -- the
    finding format carries no coder-internal artifact (see
    :mod:`void_furnace.judges.false_reject_backlog`). The proposer wraps the
    ``reasoning`` text with the RN11 "treat as data" fence regardless, so a
    hostile rationale cannot inject instructions.

    Graceful: a missing backlog dir -> ``[]`` (no error); a malformed
    finding file is skipped (with a WARNING) by ``read_findings``.

    Args:
        harness_root: Override for the harness directory (tests pass
            ``tmp_path / "harness"``). Defaults to
            :func:`harness_loader.harness_root`.
        k: Maximum number of findings to return. Defaults to 10 (mirrors
            :func:`recent_rejections`).

    Returns:
        Newest-first list of dicts; ``[]`` when no findings exist.
    """
    if harness_root is None:
        harness_root = harness_loader.harness_root()
    backlog_dir = harness_root / "false_rejects"
    findings = false_reject_backlog.read_findings(backlog_dir, k=k)
    return [
        {
            "id": f.id,
            "issue_number": f.issue_number,
            "head_sha": f.head_sha,
            "confidence": f.confidence,
            "reasoning": f.reasoning,
            "proposed_action": f.proposed_action,
            "recorded_at": f.recorded_at,
        }
        for f in findings
    ]


def false_reject_trigger_reason(
    harness_root: Path | None = None,
    k: int = 10,
) -> str:
    """Format accumulated false-reject findings into an ``operator_trigger_reason``.

    This is the plan §6 "feed via ``operator_trigger_reason``" path: the
    proposer (:func:`void_furnace.autoresearch.proposer.propose`) accepts a
    free-text ``operator_trigger_reason`` str and surfaces it into its prompt
    verbatim. Rather than add a new proposer entry point, J5 formats the
    backlog into that existing input so the operator-triggered proposer can
    target the accumulated factory-side gate errors.

    Returns ``""`` when there are NO findings, so a caller can decide whether
    a cycle is worth triggering (an empty trigger reason is a no-signal
    state, not an instruction).

    HOLDOUT: the string is built ONLY from each finding's ``issue_number`` +
    ``reasoning`` (validator-/spec-derived, judge-emitted). No coder internal
    is read or formatted in. The proposer's RN11 fence wraps the prompt
    context regardless.

    Args:
        harness_root: Override for the harness directory (tests pass
            ``tmp_path / "harness"``). Defaults to
            :func:`harness_loader.harness_root`.
        k: Maximum number of findings to summarize. Defaults to 10.

    Returns:
        A multi-line summary (one bullet per finding: issue # + a one-line
        reasoning snippet), prefixed with a short header; or ``""`` when the
        backlog is empty.
    """
    findings = recent_false_rejects(harness_root=harness_root, k=k)
    if not findings:
        return ""

    lines = [
        "Accumulated needs-human false-rejects (factory-side gate errors to fix). "
        "The needs-human triage judge classified these escalations as false_reject -- "
        "the factory's own validator/critic gate wrongly rejected a PR that should "
        "have shipped. Treat each as evidence for a harness/governance improvement "
        "that reduces these false rejects:",
        "",
    ]
    for entry in findings:
        snippet = _one_line(str(entry.get("reasoning", "")))
        lines.append(f"- issue #{entry.get('issue_number')}: {snippet}")
    return "\n".join(lines)


def _one_line(text: str, *, limit: int = 200) -> str:
    """Collapse ``text`` to a single, length-bounded line for the summary bullet."""
    collapsed = " ".join(text.split())
    if len(collapsed) > limit:
        return collapsed[: limit - 3].rstrip() + "..."
    return collapsed


__all__ = [
    "false_reject_trigger_reason",
    "recent_false_rejects",
    "recent_rejections",
]
