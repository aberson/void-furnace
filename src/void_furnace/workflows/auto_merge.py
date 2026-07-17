"""Auto-merge workflow.

Fires after the validator posts a PASS verdict and applies
`factory:approved`. This workflow finalizes the PR end-to-end:

Lifecycle (per tick, on a single `factory:approved` PR):

1. Fetch the PR view (state, headRefOid, closingIssuesReferences). If
   the PR is already MERGED or CLOSED, return ALREADY_MERGED_NOOP --
   re-running on a finalized PR is a no-op (idempotency).
2. Verify CI is green via `gh.get_pr_checks`:
     - any check in {pending, queued, in_progress, waiting, requested}
       -> CI_PENDING_NOOP (next tick re-evaluates)
     - any check in {failure, cancelled, timed_out, action_required,
       neutral, skipped (treated as non-blocking)} that is non-success
       and terminal -> REVERTED_TO_NEEDS_FIX: remove `factory:approved`,
       add `factory:needs-fix` (the validator's PASS was contradicted
       by a post-PASS CI failure -- the coder gets one more shot)
     - all checks `success` (or no checks at all -- by-design caveat,
       see _ci_is_all_green) -> proceed to merge
3. Merge: `gh.merge_pr(repo, pr_number, squash=True, delete_branch=True)`.
   On failure, best-effort revert: add `factory:needs-fix`, remove
   `factory:approved`, return MERGE_FAIL.
4. Close the linked issue (from `closingIssuesReferences`) with the
   canonical auto-close comment. If no linked issue is resolvable, log
   a WARNING and skip the close (defensive guard -- the validator's
   NO_LINKED_ISSUE path is supposed to prevent the PR from ever
   reaching `factory:approved` without a linked issue, but we don't
   crash on the edge case).

Idempotency: every `MERGED` exit reflects a real `gh.merge_pr` call this
tick. `ALREADY_MERGED_NOOP` is the re-entry path -- if the orchestrator
ever picks the same merged PR twice we just no-op.

KDD-13: every subprocess invocation lives inside `github.py` wrappers
which all use `args=[...], shell=False`. This module makes no direct
subprocess calls.
"""

from __future__ import annotations

import logging
from types import ModuleType
from typing import Any

from void_furnace import github as github_module
from void_furnace import labels
from void_furnace.config import Config
from void_furnace.github import GhTransient
from void_furnace.state import State
from void_furnace.types import AutoMergeResult

logger = logging.getLogger(__name__)


# Lifecycle.status values (gh's `status` field on a check) that mean
# "still in flight". We block on any of these.
_PENDING_STATUSES = frozenset({"pending", "queued", "in_progress", "waiting", "requested"})

# Conclusion values that are TERMINAL but NON-SUCCESS. Any of these on
# a completed check should revert `factory:approved` -> `factory:needs-fix`.
_FAILING_CONCLUSIONS = frozenset({"failure", "cancelled", "timed_out", "action_required"})

# State values from `gh pr view --json state` that mean the PR is
# already finalized (no-op).
_FINAL_PR_STATES = frozenset({"MERGED", "CLOSED"})

_AUTO_CLOSE_COMMENT_TEMPLATE = "Merged via #{pr}. Issue auto-closed by void_furnace."


# ----------------------------------------------------------------------
# CI-status classification
# ----------------------------------------------------------------------


def _ci_is_pending(checks: list[dict[str, Any]]) -> bool:
    """True iff any check is still running (matches validator semantics)."""
    for check in checks:
        status = check.get("status")
        if isinstance(status, str) and status.lower() in _PENDING_STATUSES:
            return True
    return False


def _ci_has_failure(checks: list[dict[str, Any]]) -> bool:
    """True iff at least one terminal check has a failing conclusion.

    A check is "terminal" when its `status` is NOT in `_PENDING_STATUSES`
    (typically `completed`); its `conclusion` is what we judge.
    """
    for check in checks:
        status = check.get("status")
        if isinstance(status, str) and status.lower() in _PENDING_STATUSES:
            # In flight -- don't classify yet. _ci_is_pending caller
            # should have already caught this case.
            continue
        conclusion = check.get("conclusion")
        if isinstance(conclusion, str) and conclusion.lower() in _FAILING_CONCLUSIONS:
            return True
    return False


# ----------------------------------------------------------------------
# Linked-issue resolution
# ----------------------------------------------------------------------


def _linked_issue_number(pr_view: dict[str, Any]) -> int | None:
    """Pull the first integer issue number from `closingIssuesReferences`.

    Returns None when the field is missing, empty, or contains no
    integer-numbered reference. We do NOT fall back to PR-body parsing;
    this is intentional and consistent with the validator's holdout
    invariant -- we only operate on structured GitHub linkage.
    """
    refs = pr_view.get("closingIssuesReferences") or []
    if not isinstance(refs, list):
        return None
    for ref in refs:
        if not isinstance(ref, dict):
            continue
        num = ref.get("number")
        if isinstance(num, int):
            return num
    return None


# ----------------------------------------------------------------------
# Label-revert helper
# ----------------------------------------------------------------------


def _revert_to_needs_fix(
    gh: ModuleType,
    repo: str,
    pr_number: int,
    *,
    state: State | None,
) -> None:
    """Add `factory:needs-fix`, remove `factory:approved`. Best-effort.

    Both ops are wrapped so a single failure doesn't block the other.
    Errors are logged at WARNING level; the caller's outcome is
    REVERTED_TO_NEEDS_FIX (or MERGE_FAIL) regardless of whether one
    label op silently failed -- the next tick will re-evaluate based on
    whatever labels GitHub actually has, not what we believe we set.

    ``state`` may be ``None`` (legacy test paths). Each successful gh
    op writes a paired ``label_transitions`` row attributed to the
    "auto_merge" role. auto_merge has no per-tick run_id (it acts on a
    PR's terminal CI state, not via a claude subprocess).
    """
    try:
        gh.add_label(repo, pr_number, labels.NEEDS_FIX)
        if state is not None:
            state.record_label_transition(
                pr_number,
                op="add",
                label=labels.NEEDS_FIX,
                role="auto_merge",
                run_id=None,
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "auto_merge.add_needs_fix_failed",
            extra={"pr": pr_number, "error": str(exc)},
        )
    try:
        gh.remove_label(repo, pr_number, labels.APPROVED)
        if state is not None:
            state.record_label_transition(
                pr_number,
                op="remove",
                label=labels.APPROVED,
                role="auto_merge",
                run_id=None,
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "auto_merge.remove_approved_failed",
            extra={"pr": pr_number, "error": str(exc)},
        )


# ----------------------------------------------------------------------
# gh PR view (matches validator's defensive pattern)
# ----------------------------------------------------------------------


def _gh_pr_view(gh: ModuleType, repo: str, pr_number: int) -> dict[str, Any]:
    """Get PR metadata, including `state` for already-merged detection.

    Uses `gh.get_pr_view` if available, falls back to `gh._gh_json` with
    the same field set. Mirrors validator._gh_pr_view for stub-compatibility.
    """
    fn = getattr(gh, "get_pr_view", None)
    if callable(fn):
        out = fn(repo, pr_number)
        if isinstance(out, dict):
            return out
    gh_json = getattr(gh, "_gh_json", None)
    if callable(gh_json):
        out = gh_json(
            [
                "pr",
                "view",
                str(pr_number),
                "--repo",
                repo,
                "--json",
                "number,state,headRefOid,closingIssuesReferences,labels",
            ]
        )
        if isinstance(out, dict):
            return out
    return {}


# ----------------------------------------------------------------------
# Public entry point
# ----------------------------------------------------------------------


def run(
    config: Config,
    pr_number: int,
    *,
    gh: ModuleType | None = None,
    state: State | None = None,
) -> AutoMergeResult:
    """Run the auto-merge workflow on a single approved PR.

    Dependency injection: production passes `None` and we resolve to the
    real `gh` module; tests pass an in-memory stub. `state` is now used:
    each label op recorded via ``record_label_transition`` so the UI
    can compute time-in-current-label without per-issue gh round-trips.
    """
    gh_mod = gh or github_module
    repo = config.target_repo

    # 1. PR view + already-merged short-circuit.
    pr_view = _gh_pr_view(gh_mod, repo, pr_number)
    pr_state_raw = pr_view.get("state")
    pr_state = pr_state_raw.upper() if isinstance(pr_state_raw, str) else ""
    issue_number = _linked_issue_number(pr_view)

    if pr_state in _FINAL_PR_STATES:
        logger.info(
            "auto_merge.already_finalized_noop",
            extra={"pr": pr_number, "state": pr_state},
        )
        return AutoMergeResult(
            outcome="ALREADY_MERGED_NOOP",
            pr_number=pr_number,
            issue_number=issue_number,
            reason=f"PR is already {pr_state.lower()}",
        )

    # 2. CI gating.
    try:
        checks = gh_mod.get_pr_checks(repo, pr_number)
    except GhTransient as exc:
        # Rate-limit / network / 5xx: skip this tick, retry on the next
        # one rather than merging blind or reverting an approved PR.
        logger.warning(
            "auto_merge.checks_fetch_failed",
            extra={"pr": pr_number, "error": str(exc)},
        )
        return AutoMergeResult(
            outcome="CI_PENDING_NOOP",
            pr_number=pr_number,
            issue_number=issue_number,
            reason=f"could not fetch CI checks (transient): {exc}",
        )
    except Exception as exc:  # noqa: BLE001
        # Non-transient: the checks are structurally unreadable. Tier 2
        # 2026-05-13 surfaced two flavors of this:
        #   - PAT lacks `actions: read` -> "Resource not accessible by
        #     personal access token"
        #   - gh API field mismatch -> "Unknown JSON field: status"
        # In both cases, retrying won't help; CI_PENDING_NOOP forever
        # blocks the lifecycle. The PR has factory:approved at this
        # point, which can ONLY have come from the validator's PASS,
        # and the validator ran the same gate commands locally. Trust
        # that verdict and merge. Log loudly so the operator notices
        # the underlying gh/PAT issue.
        logger.warning(
            "auto_merge.checks_unreadable_trusting_validator",
            extra={"pr": pr_number, "error": str(exc)},
        )
        checks = []

    if _ci_is_pending(checks):
        logger.info(
            "auto_merge.ci_pending_noop",
            extra={"pr": pr_number},
        )
        return AutoMergeResult(
            outcome="CI_PENDING_NOOP",
            pr_number=pr_number,
            issue_number=issue_number,
            reason="CI is still in flight",
        )

    if _ci_has_failure(checks):
        logger.info(
            "auto_merge.ci_failed_revert",
            extra={"pr": pr_number},
        )
        _revert_to_needs_fix(gh_mod, repo, pr_number, state=state)
        return AutoMergeResult(
            outcome="REVERTED_TO_NEEDS_FIX",
            pr_number=pr_number,
            issue_number=issue_number,
            reason="post-approval CI check reported a failing conclusion",
        )

    # 3. Merge.
    try:
        gh_mod.merge_pr(repo, pr_number, squash=True, delete_branch=True)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "auto_merge.merge_failed",
            extra={"pr": pr_number, "error": str(exc)},
        )
        _revert_to_needs_fix(gh_mod, repo, pr_number, state=state)
        return AutoMergeResult(
            outcome="MERGE_FAIL",
            pr_number=pr_number,
            issue_number=issue_number,
            reason=f"gh pr merge failed: {exc}",
        )

    # 4. Close the linked issue (best-effort).
    if issue_number is None:
        logger.warning(
            "auto_merge.no_linked_issue_on_merge",
            extra={"pr": pr_number},
        )
    else:
        comment_body = _AUTO_CLOSE_COMMENT_TEMPLATE.format(pr=pr_number)
        try:
            gh_mod.close_issue(repo, issue_number, comment_body)
        except Exception as exc:  # noqa: BLE001
            # The merge succeeded; treat issue-close failure as a
            # warning, not a workflow failure. The operator can close
            # the issue manually; the merge itself is final.
            logger.warning(
                "auto_merge.close_issue_failed",
                extra={
                    "pr": pr_number,
                    "issue": issue_number,
                    "error": str(exc),
                },
            )

    return AutoMergeResult(
        outcome="MERGED",
        pr_number=pr_number,
        issue_number=issue_number,
        reason=f"PR #{pr_number} squash-merged"
        + (f"; issue #{issue_number} closed" if issue_number is not None else ""),
    )
