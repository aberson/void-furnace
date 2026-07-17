"""Crash-recovery sweep — deterministic side-effecting cleaner.

Implements the enumerated inconsistency cases from master_plan.md §
Recovery sweep, extended to six in Phase 1.5 H2. Idempotent: calling
repeatedly with no new state is a no-op.

Cases:
  1. Issue labeled ``factory:in-progress`` with no open PR linked.
  2. PR labeled ``factory:needs-review`` with no validator comment for
     the current head SHA (detection-only; next tick's validator picks
     it up).
  3. Issue with ``fix_attempts.count >= FIX_BUDGET`` ->
     ``factory:needs-human`` (coder DLQ). Also removes
     ``factory:in-progress`` so the picker drops the issue from
     IN_FLIGHT consideration (bug #51).
  4. SQLite ``per_target_lock`` row past its ``expires_at`` -> DELETE.
  5. Issue with ``role_attempts.count >= ROLE_ATTEMPT_CAP`` for triage
     or validator -> ``factory:needs-human`` (per-role DLQ). Closes the
     gap that previously let triage / validator silent-loop on a poison
     issue until the daily ``usd_signal`` cap killed the whole factory.
     Also removes ``factory:in-progress`` to clear the IN_FLIGHT marker
     (bug #51).
  6. Issue labeled ``factory:needs-fix`` whose ``role_attempts.last_attempt_at``
     for the coder is older than ``STALE_NEEDS_FIX_HOURS`` with no open
     PR linked -> ``factory:needs-human``. Also removes
     ``factory:needs-fix`` so the picker doesn't keep re-dispatching the
     escalated issue (bug #51).

We accept `gh_module` as a parameter (rather than importing
`void_furnace.github` directly) so tests can swap in a fake.
"""

from __future__ import annotations

import logging
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

from void_furnace import labels
from void_furnace import run_dir as run_dir_module
from void_furnace.state import State

logger = logging.getLogger(__name__)

FIX_BUDGET = 2  # >= triggers Case 3
ROLE_ATTEMPT_CAP = 2  # >= triggers Case 5 (per-role DLQ for triage / validator)
STALE_NEEDS_FIX_HOURS = 24  # >= triggers Case 6; module-level so tests can monkeypatch


def _load_meta(runs_dir: Path, run_id: str) -> dict[str, Any]:
    """Read ``runs/<run_id>/meta.json`` defensively.

    Delegates to :func:`run_dir.read_meta` so the recovery sweep shares
    one parser with the writer. Returns ``{}`` on any I/O or parse
    failure -- the sweep must not crash on a half-written run dir.

    Per the H1 contract, ``meta.json`` is written eagerly at run start
    by every workflow, so on a normal run this returns a populated dict;
    on a stranded-mid-write run the result may be empty. Both cases are
    handled by callers (case 1 needs ``issue_number`` + ``ended_at``).
    """
    return run_dir_module.read_meta(runs_dir, run_id)


def _has_label(item: dict[str, Any], name: str) -> bool:
    labels = item.get("labels") or []
    for lbl in labels:
        if isinstance(lbl, dict) and lbl.get("name") == name:
            return True
        if isinstance(lbl, str) and lbl == name:
            return True
    return False


def _case1_stranded_in_progress(
    gh_module: ModuleType,
    state: State,
    target_repo: str,
    runs_dir: Path,
) -> int:
    """Issue labeled `factory:in-progress` with no open PR linked."""
    fixed = 0
    issues = gh_module.list_issues_by_label(target_repo, labels.IN_PROGRESS)
    for issue in issues:
        number = issue.get("number")
        if not isinstance(number, int):
            continue
        pr = gh_module.get_pr_for_issue(target_repo, number)
        if pr is not None:
            # A PR exists. If it carries any lifecycle label, the coder's
            # handoff completed (or recovery already reconciled it) -- leave it
            # to the normal validate / fix-pr flow.
            if (
                _has_label(pr, labels.NEEDS_REVIEW)
                or _has_label(pr, labels.NEEDS_FIX)
                or _has_label(pr, labels.NEEDS_HUMAN)
            ):
                continue
            # PR has NO lifecycle label: the coder opened it but was killed
            # before Step 8 labeled it needs-review (e.g. WSL2 SIGTERM mid-run,
            # issue #32) -- the issue is stranded at in-progress forever (no
            # picker matches an unlabeled PR, and this case used to `continue`
            # here on `pr is not None`). Complete the interrupted handoff:
            # label the PR needs-review + drop in-progress off the issue, so the
            # validator picks it up next tick.
            pr_number = pr.get("number")
            if isinstance(pr_number, int):
                gh_module.add_label(target_repo, pr_number, labels.NEEDS_REVIEW)
                state.record_label_transition(
                    pr_number, op="add", label=labels.NEEDS_REVIEW, role="recovery", run_id=None
                )
                gh_module.remove_label(target_repo, number, labels.IN_PROGRESS)
                state.record_label_transition(
                    number, op="remove", label=labels.IN_PROGRESS, role="recovery", run_id=None
                )
                fixed += 1
                logger.info(
                    "recovery.case1.stranded_unlabeled_pr",
                    extra={"issue_number": number, "pr_number": pr_number},
                )
            continue
        # Fix.
        gh_module.remove_label(target_repo, number, labels.IN_PROGRESS)
        state.record_label_transition(
            number,
            op="remove",
            label=labels.IN_PROGRESS,
            role="recovery",
            run_id=None,
        )
        gh_module.add_label(target_repo, number, labels.ACCEPTED)
        state.record_label_transition(
            number,
            op="add",
            label=labels.ACCEPTED,
            role="recovery",
            run_id=None,
        )
        # Drop any worktree/run dir referenced (best-effort; we don't
        # have the run_id here from labels alone — the orchestrator
        # would have written runs/<run_id>/ but we have no link from
        # issue->run_id without SQLite. Sweep `_partial_*` markers if
        # any exist.)
        if runs_dir.exists():
            for child in runs_dir.iterdir():
                if not child.is_dir():
                    continue
                data = _load_meta(runs_dir, child.name)
                if not data:
                    continue
                if data.get("issue_number") == number and data.get("ended_at") is None:
                    shutil.rmtree(child, ignore_errors=True)
        fixed += 1
        logger.info(
            "recovery.case1.stranded_in_progress",
            extra={"issue_number": number},
        )
    return fixed


def _linked_issue_number(pr: dict[str, Any]) -> int | None:
    """First linked issue number from a PR's ``closingIssuesReferences``, or None."""
    refs = pr.get("closingIssuesReferences") or []
    if isinstance(refs, list) and refs:
        ref0 = refs[0]
        if isinstance(ref0, dict):
            num = ref0.get("number")
            if isinstance(num, int):
                return num
    return None


def _case2_unverdicted_pr(
    gh_module: ModuleType,
    state: State,
    target_repo: str,
) -> int:
    """PR labeled `factory:needs-review`, reconciled or left for next tick.

    Two outcomes per needs-review PR:

      - **Orphaned** (bug #154): the linked issue is ``factory:needs-human``
        (escalated). The picker skips such PRs forever (needs-human exclusion),
        so the PR sits at needs-review unvalidated -- and the sweep used to just
        log ``unverdicted_pr_detected`` every tick without acting (the operator-
        observed spin). We now RECONCILE it: move the PR off needs-review onto
        needs-human so it leaves the validate pool and is marked for human
        attention. Non-destructive (the PR stays open; reversible by re-labeling).
      - **Live**: the linked issue is not escalated -- detection-only; next
        tick's validator picks it up.

    Returns the count touched (reconciled + detected) for telemetry.
    """
    touched = 0
    # gh pr list filtered by label -- we use a JSON shape similar to issues.
    try:
        gh_json = getattr(gh_module, "_gh_json", None)
        if gh_json is None:
            raise AttributeError("_gh_json")
        out = gh_json(
            [
                "pr",
                "list",
                "--repo",
                target_repo,
                "--state",
                "open",
                "--label",
                labels.NEEDS_REVIEW,
                "--json",
                "number,headRefOid,labels,closingIssuesReferences",
            ]
        )
    except AttributeError:
        # Allow tests to provide a simpler list_prs_by_label shim.
        if hasattr(gh_module, "list_prs_by_label"):
            out = gh_module.list_prs_by_label(target_repo, labels.NEEDS_REVIEW)
        else:
            return 0
    if not isinstance(out, list):
        return 0
    for pr in out:
        if not isinstance(pr, dict):
            continue
        pr_number = pr.get("number")
        issue_number = _linked_issue_number(pr)
        # Orphaned-PR reconcile: linked issue escalated to needs-human while the
        # PR sits at needs-review (bug #154).
        if isinstance(pr_number, int) and isinstance(issue_number, int):
            try:
                issue = gh_module.get_issue(target_repo, issue_number)
            except Exception as exc:  # noqa: BLE001 — sweep must not crash on drift
                logger.warning(
                    "recovery.case2.issue_fetch_failed",
                    extra={"issue_number": issue_number, "error": str(exc)},
                )
                issue = None
            if issue is not None and _has_label(issue, labels.NEEDS_HUMAN):
                try:
                    gh_module.add_label(target_repo, pr_number, labels.NEEDS_HUMAN)
                    state.record_label_transition(
                        pr_number, op="add", label=labels.NEEDS_HUMAN, role="recovery", run_id=None
                    )
                    gh_module.remove_label(target_repo, pr_number, labels.NEEDS_REVIEW)
                    state.record_label_transition(
                        pr_number,
                        op="remove",
                        label=labels.NEEDS_REVIEW,
                        role="recovery",
                        run_id=None,
                    )
                    touched += 1
                    logger.info(
                        "recovery.case2.orphaned_pr_reconciled",
                        extra={"pr_number": pr_number, "issue_number": issue_number},
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "recovery.case2.reconcile_failed",
                        extra={"pr_number": pr_number, "error": str(exc)},
                    )
                continue
        touched += 1
        logger.info(
            "recovery.case2.unverdicted_pr_detected",
            extra={"pr_number": pr_number},
        )
    return touched


def _case3_exhausted_fix_budget(
    gh_module: ModuleType,
    state: State,
    target_repo: str,
) -> int:
    """Issue with fix_attempts.count >= FIX_BUDGET -> ensure factory:needs-human."""
    fixed = 0
    for row in state.list_fix_attempts():
        count = row.get("count")
        issue_number = row.get("issue_number")
        if not isinstance(count, int) or not isinstance(issue_number, int):
            continue
        if count < FIX_BUDGET:
            continue
        try:
            issue = gh_module.get_issue(target_repo, issue_number)
        except Exception as exc:  # noqa: BLE001 — sweep must not crash on remote drift
            logger.warning(
                "recovery.case3.fetch_failed",
                extra={"issue_number": issue_number, "error": str(exc)},
            )
            continue
        if _has_label(issue, labels.NEEDS_HUMAN):
            continue  # idempotent
        gh_module.add_label(target_repo, issue_number, labels.NEEDS_HUMAN)
        state.record_label_transition(
            issue_number,
            op="add",
            label=labels.NEEDS_HUMAN,
            role="recovery",
            run_id=None,
        )
        # Bug #51: clear the competing IN_FLIGHT marker so the picker
        # drops this issue from consideration. Best-effort -- a failure
        # here means the issue carries both labels, which the orchestrator
        # picker's needs-human exclusion handles, but we log so operators
        # see the drift.
        try:
            gh_module.remove_label(target_repo, issue_number, labels.IN_PROGRESS)
            state.record_label_transition(
                issue_number,
                op="remove",
                label=labels.IN_PROGRESS,
                role="recovery",
                run_id=None,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "recovery.case3.in_progress_remove_failed",
                extra={"issue_number": issue_number, "error": str(exc)},
            )
        fixed += 1
        logger.info(
            "recovery.case3.exhausted_fix_budget",
            extra={"issue_number": issue_number, "count": count},
        )
    return fixed


def _case4_stale_lock(state: State) -> int:
    """SQLite per_target_lock row with expires_at < now -> DELETE."""
    n = state.delete_expired_target_locks()
    if n:
        logger.info("recovery.case4.stale_locks_deleted", extra={"count": n})
    return n


def _case5_per_role_dlq(
    gh_module: ModuleType,
    state: State,
    target_repo: str,
) -> int:
    """Per-role DLQ: triage/validator looped on a poison issue.

    If ``role_attempts.count >= ROLE_ATTEMPT_CAP`` for ``triage`` or
    ``validator`` on an issue, label the GitHub issue
    ``factory:needs-human`` with reason "<role> repeatedly failed;
    manual triage required". Idempotent -- the label may already be set
    from case 3 (coder DLQ) or a previous sweep.

    Only ``triage`` / ``validator`` rows fire this case; coder retries
    are already covered by ``fix_attempts`` -> case 3. We intentionally
    do not double-count coder failures here.
    """
    fixed = 0
    seen_already_labeled: set[int] = set()
    for row in state.list_role_attempts():
        count = row.get("count")
        issue_number = row.get("issue_number")
        role = row.get("role")
        if not isinstance(count, int) or not isinstance(issue_number, int):
            continue
        if not isinstance(role, str) or role not in {"triage", "validator"}:
            continue
        if count < ROLE_ATTEMPT_CAP:
            continue
        if issue_number in seen_already_labeled:
            # Two rows (triage AND validator) over-cap on the same
            # issue -- only one label flip needed.
            continue
        try:
            issue = gh_module.get_issue(target_repo, issue_number)
        except Exception as exc:  # noqa: BLE001 — sweep must not crash on remote drift
            logger.warning(
                "recovery.case5.fetch_failed",
                extra={"issue_number": issue_number, "role": role, "error": str(exc)},
            )
            continue
        if _has_label(issue, labels.NEEDS_HUMAN):
            seen_already_labeled.add(issue_number)
            continue  # idempotent
        gh_module.add_label(target_repo, issue_number, labels.NEEDS_HUMAN)
        state.record_label_transition(
            issue_number,
            op="add",
            label=labels.NEEDS_HUMAN,
            role="recovery",
            run_id=None,
        )
        # Bug #51: clear the competing IN_FLIGHT marker so the picker
        # drops this issue from consideration. Best-effort.
        try:
            gh_module.remove_label(target_repo, issue_number, labels.IN_PROGRESS)
            state.record_label_transition(
                issue_number,
                op="remove",
                label=labels.IN_PROGRESS,
                role="recovery",
                run_id=None,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "recovery.case5.in_progress_remove_failed",
                extra={"issue_number": issue_number, "role": role, "error": str(exc)},
            )
        seen_already_labeled.add(issue_number)
        fixed += 1
        logger.info(
            "recovery.case5.per_role_dlq",
            extra={
                "issue_number": issue_number,
                "role": role,
                "count": count,
                "reason": f"{role} repeatedly failed; manual triage required",
            },
        )
    return fixed


def _case6_stale_needs_fix(
    gh_module: ModuleType,
    state: State,
    target_repo: str,
) -> int:
    """Issue with `factory:needs-fix` and last_attempt_at > N hours ago.

    Escalate to ``factory:needs-human`` with reason "needs-fix
    unattended >24h" when:
      - issue has the ``factory:needs-fix`` label,
      - the coder ``role_attempts.last_attempt_at`` (or, fallback,
        ``fix_attempts.last_attempt_at``) is older than
        ``STALE_NEEDS_FIX_HOURS``,
      - the issue has no open PR linked (an open PR means the coder is
        mid-fix; not stale).

    Idempotent -- skips issues already labeled ``factory:needs-human``.
    """
    fixed = 0
    try:
        issues = gh_module.list_issues_by_label(target_repo, labels.NEEDS_FIX)
    except Exception as exc:  # noqa: BLE001
        logger.warning("recovery.case6.list_failed", extra={"error": str(exc)})
        return 0
    threshold = datetime.now(UTC) - timedelta(hours=STALE_NEEDS_FIX_HOURS)
    for issue in issues:
        number = issue.get("number")
        if not isinstance(number, int):
            continue
        if _has_label(issue, labels.NEEDS_HUMAN):
            continue  # idempotent
        last_at_str = _coder_last_attempt_at(state, number)
        if last_at_str is None:
            # No recorded attempt -- can't decide staleness; skip.
            continue
        try:
            last_at = datetime.fromisoformat(last_at_str)
        except ValueError:
            logger.warning(
                "recovery.case6.bad_timestamp",
                extra={"issue_number": number, "last_attempt_at": last_at_str},
            )
            continue
        if last_at >= threshold:
            continue  # not stale yet
        # Check for an open PR linked to this issue; if one exists, the
        # coder is mid-fix and we should NOT escalate.
        try:
            pr = gh_module.get_pr_for_issue(target_repo, number)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "recovery.case6.pr_lookup_failed",
                extra={"issue_number": number, "error": str(exc)},
            )
            continue
        if pr is not None:
            continue
        gh_module.add_label(target_repo, number, labels.NEEDS_HUMAN)
        state.record_label_transition(
            number,
            op="add",
            label=labels.NEEDS_HUMAN,
            role="recovery",
            run_id=None,
        )
        # Bug #51: clear the competing NEEDS_FIX marker so the picker
        # doesn't keep re-dispatching the escalated issue. Best-effort.
        try:
            gh_module.remove_label(target_repo, number, labels.NEEDS_FIX)
            state.record_label_transition(
                number,
                op="remove",
                label=labels.NEEDS_FIX,
                role="recovery",
                run_id=None,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "recovery.case6.needs_fix_remove_failed",
                extra={"issue_number": number, "error": str(exc)},
            )
        fixed += 1
        logger.info(
            "recovery.case6.stale_needs_fix",
            extra={
                "issue_number": number,
                "last_attempt_at": last_at_str,
                "reason": "needs-fix unattended >24h",
            },
        )
    return fixed


def _coder_last_attempt_at(state: State, issue_number: int) -> str | None:
    """Most recent coder attempt for ``issue_number``, or None.

    Prefers ``role_attempts(role='coder')``, falls back to
    ``fix_attempts.last_attempt_at``. Either one is a valid signal that
    the coder has touched this issue at least once.
    """
    _, role_ts = state.role_attempts(issue_number, "coder")
    if role_ts is not None:
        return role_ts
    for row in state.list_fix_attempts():
        if row.get("issue_number") == issue_number:
            ts = row.get("last_attempt_at")
            if isinstance(ts, str):
                return ts
    return None


def sweep(
    state: State,
    gh_module: ModuleType,
    factory_repo: str,
    target_repo: str,
    runs_dir: Path,
) -> dict[str, int]:
    """Run all six cases; return per-case counts for telemetry."""
    return {
        "case1": _case1_stranded_in_progress(gh_module, state, target_repo, runs_dir),
        "case2": _case2_unverdicted_pr(gh_module, state, target_repo),
        "case3": _case3_exhausted_fix_budget(gh_module, state, target_repo),
        "case4": _case4_stale_lock(state),
        "case5": _case5_per_role_dlq(gh_module, state, target_repo),
        "case6": _case6_stale_needs_fix(gh_module, state, target_repo),
    }
