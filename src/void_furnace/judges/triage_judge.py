"""Idempotent needs-human triage sweep (Phase J Step 3) + routing (Step 4).

Walks every ``factory:needs-human`` issue on the target repo, gathers each
one's holdout-safe :class:`~void_furnace.judges.context.EscalationContext`
(J1), classifies it via :func:`~void_furnace.judges.needs_human_triage.classify`
(J2), and PERSISTS the verdict to the ``triage_verdicts`` store
(:meth:`State.record_triage_verdict`).

CLASSIFY + PERSIST, THEN ROUTE (J4). The sweep classifies + persists each
verdict, then routes the freshly-classified ones via :func:`_route`:

- ``mis_scope`` (confidence >= :data:`ROUTING_CONFIDENCE_THRESHOLD`) ->
  post EXACTLY ONE operator-facing re-scope-proposal comment on the issue.
  NO auto-reseed, NO close, NO lifecycle label -- the operator decides.
- ``genuine`` (or a non-genuine bucket DOWNGRADED to genuine by the
  confidence threshold) -> do NOTHING; the verdict is already recorded for
  the UI (J6) and the issue stays at needs-human for the human.
- ``false_reject`` (confidence >= threshold) -> write ONE holdout-safe
  finding to the ``false_reject_backlog_dir`` (J5). This is the visible
  self-improvement signal the operator-triggered Phase N proposer reads
  (SURFACE, NEVER MASK). When no backlog dir is configured (the J3/J4
  tests), this NO-OPs -- no file is written and the verdict still stands.

Routing fires ONLY on the newly-classified path -- never on the skip path
-- so a re-run (which skips an already-triaged (issue, head)) never
re-comments. The stored verdict ALWAYS keeps its true bucket+confidence
for the UI/audit; only the ROUTING action is made conservative by the
confidence threshold.

IDEMPOTENCY (the cost control). The sweep is meant to run on a cadence
(operator-triggered at v1), so a re-run must NOT re-pay for the same
classification. The ``(issue_number, head_sha)`` pair is the idempotency
key: BEFORE the expensive classify() call we check
:meth:`State.get_triage_verdict` and SKIP the issue when a verdict already
exists at the PR's current head. A verdict is re-computed only when the PR
head advances (a new fix-PR push changes ``headRefOid``) -- exactly the
moment a fresh classification is warranted. An escalation with no open PR
has ``head_sha=""``; once triaged at ``""`` it stays skipped until a PR
appears (which gives it a real head), which is the desired behavior.

ROBUSTNESS. A sweep over many escalated issues must not die on one bad
issue: a drifted gh payload, a :func:`context.gather` failure (its
``get_issue`` call propagates), or a classify() that somehow raises. Each
issue's processing is wrapped in ``except Exception ... # noqa: BLE001``
mirroring the per-case convention in :mod:`void_furnace.recovery`, and the
failure is counted (``errors``) + logged so the sweep continues to the next
issue.

HOLDOUT (CLAUDE.md "holdout principle" / KDD-2). The sweep reaches ONLY for
:func:`context.gather` (J1, holdout-safe -- validator-visible signals only)
+ :func:`classify` (J2) + the verdict store. It never touches a coder
transcript / run-dir / role-stdout reader. Do NOT relax this.

Dependency injection mirrors the recovery sweep + J1/J2: ``gh_module:
ModuleType`` so tests inject a fake gh; ``model_client_factory`` +
``cost_ledger`` thread straight through to :func:`classify` so the
integration test drives the whole sweep with a canned-verdict fake and
never invokes the real Sonnet 4.6 CLI.
"""

from __future__ import annotations

import logging
from types import ModuleType
from typing import TYPE_CHECKING, Any

from void_furnace import labels
from void_furnace.judges import context, false_reject_backlog
from void_furnace.judges.needs_human_triage import classify
from void_furnace.state import State

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from void_furnace.cost import CostLedger
    from void_furnace.judges.needs_human_triage import JudgeModelClient, TriageVerdict

logger = logging.getLogger(__name__)

# v1 routes a verdict at confidence >= 0.6; below that the issue is treated
# as genuine (left for the human -- fail toward the operator). Single
# constant, re-tunable after J7's accuracy measurement. (plan §8 resolved
# decision #1.)
ROUTING_CONFIDENCE_THRESHOLD: float = 0.6


def _triage_judge_marker(head_sha: str) -> str:
    """The traceability marker embedded in the J4 mis_scope re-scope comment.

    Mirrors :func:`void_furnace.workflows.validator.marker_for`'s SHAPE
    (``<!-- factory:validator head=<sha> -->``) -- a future reader can grep
    which triage-judge head produced the comment. The prefix lives in
    :data:`labels.TRIAGE_JUDGE_MARKER_PREFIX` (the AST regression guard in
    ``test_labels.py`` forbids ``factory:`` literals outside ``labels.py``).
    The short SHA is ``head_sha[:12]`` (an escalation with no open PR has
    ``head_sha == ""`` -> ``"nopr"`` so the marker is never empty).

    NOTE: J4 idempotency comes from the J3 verdict-store skip, NOT from
    scanning for this marker -- there is no ``get_issue_comments`` reader.
    """
    short_sha = head_sha[:12] or "nopr"
    return f"<!-- {labels.TRIAGE_JUDGE_MARKER_PREFIX} head={short_sha} -->"


def sweep(
    state: State,
    gh_module: ModuleType,
    target_repo: str,
    *,
    model_client_factory: Callable[[], JudgeModelClient] | None = None,
    cost_ledger: CostLedger | None = None,
    iteration_id: int | None = None,
    false_reject_backlog_dir: Path | None = None,
) -> dict[str, int]:
    """Classify + persist a triage verdict for every un-triaged needs-human issue.

    For each open ``factory:needs-human`` issue on ``target_repo``:

    1. ``context.gather`` -> the holdout-safe :class:`EscalationContext`
       (this resolves the PR's current head into ``ctx.pr_head_sha``;
       ``""`` when there is no open PR).
    2. Idempotency check: if :meth:`State.get_triage_verdict` already has a
       row for ``(issue_number, ctx.pr_head_sha)``, SKIP (no classify call).
    3. Else ``classify`` the context (``run_id=""`` lets classify synthesize
       a per-(issue, head) ledger run_id) and
       :meth:`State.record_triage_verdict` the result.
    4. ROUTE the freshly-classified verdict via :func:`_route` (J4/J5):
       ``mis_scope`` (>= threshold) -> one operator re-scope comment;
       ``genuine`` / downgraded -> nothing; ``false_reject`` (>= threshold)
       -> write one holdout-safe finding to ``false_reject_backlog_dir``
       (J5) when configured, else nothing. Routing failures are logged +
       swallowed.

    Routing fires ONLY on the newly-classified path (step 4) -- never on the
    skip path (step 2) -- so a re-run never re-comments. See the module
    docstring. The returned counts dict shape is unchanged (J4 surfaces
    routing outcomes via the structured logger, not a new counts key).

    Args:
        state: The state store (verdict idempotency check + persist).
        gh_module: The github module (or a test fake) exposing
            ``list_issues_by_label`` + the four holdout-safe readers
            ``context.gather`` needs (``get_issue`` / ``get_pr_for_issue`` /
            ``get_pr_comments`` / ``get_pr_diff``).
        target_repo: The target repo slug (``owner/name``).
        model_client_factory: DI seam threaded into :func:`classify`; ``None``
            uses classify's production default (Sonnet 4.6 via OAuth).
        cost_ledger: Threaded into :func:`classify` for token-usage
            attribution; ``None`` disables ledgering.
        iteration_id: Open-iteration id for ledger attribution, or ``None``.
        false_reject_backlog_dir: The ``harness/false_rejects/`` directory a
            ``false_reject`` verdict's finding is written to (J5). ``None``
            (the J3/J4 test path) NO-OPs the false_reject branch so no file
            is written.

    Returns:
        Per-outcome telemetry counts: ``{"triaged": N, "skipped": M,
        "errors": K}`` (mirrors :func:`recovery.sweep`'s per-case dict).
    """
    triaged = 0
    skipped = 0
    errors = 0

    issues = gh_module.list_issues_by_label(target_repo, labels.NEEDS_HUMAN)
    for issue in issues:
        issue_number_raw = _issue_number(issue)
        if issue_number_raw is None:
            errors += 1
            logger.warning(
                "judges.triage_judge.skipped_non_int_issue_number",
                extra={"raw": str(issue.get("number") if isinstance(issue, dict) else issue)},
            )
            continue
        issue_number = issue_number_raw
        try:
            ctx = context.gather(
                issue_number,
                state=state,
                gh_module=gh_module,
                target_repo=target_repo,
            )
            existing = state.get_triage_verdict(issue_number, ctx.pr_head_sha)
            if existing is not None:
                # Already triaged at this exact head -- skip the LLM call.
                skipped += 1
                continue
            verdict = classify(
                ctx,
                model_client_factory=model_client_factory,
                cost_ledger=cost_ledger,
                run_id="",
                iteration_id=iteration_id,
            )
            state.record_triage_verdict(
                issue_number,
                ctx.pr_head_sha,
                verdict.bucket,
                verdict.confidence,
                verdict.reasoning,
                verdict.proposed_action,
            )
            triaged += 1
            # Route the freshly-classified verdict (J4). The verdict is
            # already persisted; a routing failure (e.g. a gh comment error)
            # is logged + swallowed so it neither crashes the sweep nor loses
            # the recorded verdict. Routing fires ONLY here on the
            # newly-classified path -- a re-run skips an already-triaged
            # (issue, head) before reaching this point, so no re-comment.
            try:
                outcome = _route(
                    gh_module,
                    target_repo,
                    issue_number,
                    verdict,
                    false_reject_backlog_dir=false_reject_backlog_dir,
                )
                logger.info(
                    "judges.triage_judge.routed",
                    extra={"issue_number": issue_number, "outcome": outcome},
                )
            except Exception as exc:  # noqa: BLE001 — routing failure must not crash the sweep or lose the verdict
                logger.warning(
                    "judges.triage_judge.route_failed",
                    extra={"issue_number": issue_number, "error": str(exc)},
                )
        except Exception as exc:  # noqa: BLE001 — sweep must not crash on one bad issue
            errors += 1
            logger.warning(
                "judges.triage_judge.issue_sweep_failed",
                extra={"issue_number": issue_number, "error": str(exc)},
            )

    logger.info(
        "judges.triage_judge.sweep_complete",
        extra={"triaged": triaged, "skipped": skipped, "errors": errors},
    )
    return {"triaged": triaged, "skipped": skipped, "errors": errors}


def _route(
    gh_module: ModuleType,
    target_repo: str,
    issue_number: int,
    verdict: TriageVerdict,
    *,
    false_reject_backlog_dir: Path | None = None,
) -> str:
    """Route ONE freshly-classified verdict; return a telemetry-outcome string.

    The STORED verdict keeps its true ``bucket`` + ``confidence`` (for the
    UI/audit); routing alone is made conservative via the confidence
    threshold: a verdict below :data:`ROUTING_CONFIDENCE_THRESHOLD` is routed
    as ``genuine`` (fail toward the human -- no action), regardless of its
    true bucket.

    Branches on the EFFECTIVE bucket:

    - ``mis_scope`` -> post EXACTLY ONE operator-facing re-scope-proposal
      comment (with a traceability marker). NO auto-reseed, NO close, NO
      label. Returns ``"mis_scope_commented"``.
    - ``genuine`` -> do NOTHING (verdict already recorded for the UI; issue
      stays at needs-human). Returns ``"genuine_left"``, or
      ``"low_confidence_left"`` when a non-genuine bucket was downgraded by
      the threshold (distinguished for telemetry).
    - ``false_reject`` -> write ONE holdout-safe finding to
      ``false_reject_backlog_dir`` (J5) -- the visible self-improvement
      signal the Phase N proposer reads. Returns
      ``"false_reject_backlogged"`` on a successful write, or
      ``"false_reject_no_backlog_dir"`` when no backlog dir is configured
      (the J3/J4 test path) -- in which case nothing is written and the
      stored verdict still stands. The proposer is NOT auto-triggered:
      J5 only surfaces the signal, never acts on it.

    NEVER calls ``close_issue``, reseeds, or adds a lifecycle label -- a
    ``factory:triage-*`` label is intentionally omitted (the UI (J6) reads
    the verdict store; a label would force ALL_LABELS / LABEL_TO_GROUP /
    test updates for no benefit).
    """
    downgraded = verdict.confidence < ROUTING_CONFIDENCE_THRESHOLD
    effective = "genuine" if downgraded else verdict.bucket

    if effective == "mis_scope":
        body = _mis_scope_comment_body(verdict)
        gh_module.comment(target_repo, issue_number, body)
        return "mis_scope_commented"

    if effective == "false_reject":
        # J5: write a holdout-safe finding to the filesystem backlog the
        # Phase N proposer reads (SURFACE, NEVER MASK). When no backlog dir
        # is configured (the J3/J4 tests), NO-OP -- nothing is written and
        # the recorded verdict still stands. A backlog-write failure is NOT
        # swallowed here: it propagates to the sweep's per-issue try/except
        # (which logs route_failed + keeps the already-persisted verdict),
        # consistent with the mis_scope comment-failure isolation.
        if false_reject_backlog_dir is None:
            return "false_reject_no_backlog_dir"
        false_reject_backlog.write_finding(
            false_reject_backlog_dir,
            issue_number=issue_number,
            head_sha=verdict.head_sha,
            confidence=verdict.confidence,
            reasoning=verdict.reasoning,
            proposed_action=verdict.proposed_action,
        )
        return "false_reject_backlogged"

    # effective == "genuine": leave it for the human. Distinguish a true
    # genuine verdict from one downgraded by the threshold for telemetry.
    return "low_confidence_left" if downgraded else "genuine_left"


def _mis_scope_comment_body(verdict: TriageVerdict) -> str:
    """The operator-readable re-scope-proposal comment for a mis_scope verdict.

    Contains a heading, the judge's ``proposed_action`` (the re-scope hint),
    the ``reasoning``, the ``confidence``, an explicit "no automatic reseed"
    line, and a trailing traceability marker.
    """
    proposed = verdict.proposed_action.strip() or "(no specific re-scope hint provided)"
    reasoning = verdict.reasoning.strip() or "(no reasoning provided)"
    marker = _triage_judge_marker(verdict.head_sha)
    return (
        "## Triage judge: proposed re-scope (mis_scope)\n\n"
        "The needs-human triage judge classified this escalation as **mis_scope** "
        "-- the spec the factory worked from looks wrong, too big, or mis-ordered.\n\n"
        f"**Proposed re-scope:** {proposed}\n\n"
        f"**Reasoning:** {reasoning}\n\n"
        f"**Confidence:** {verdict.confidence:.2f}\n\n"
        "This is a proposed re-scope -- no automatic reseed has been performed; "
        "review and rewrite the issue spec if you agree.\n\n"
        f"{marker}"
    )


def _issue_number(issue: Any) -> int | None:
    """Extract a non-bool int issue number from a gh issue dict, or None.

    Guards a drifted payload (non-dict entry, missing/non-int ``number``,
    or a bool masquerading as an int) so the sweep skips it cleanly rather
    than crashing -- mirroring the defensive ``isinstance(number, int)``
    guard in :mod:`void_furnace.recovery`.
    """
    if not isinstance(issue, dict):
        return None
    number = issue.get("number")
    # bool is an int subclass; a True/False "number" is malformed payload.
    if isinstance(number, bool):
        return None
    if isinstance(number, int):
        return number
    return None


__all__ = ["sweep"]
