"""Per-issue stage classification for the Flow page.

Reconciles four data sources to compute the current stage of every
open issue on the target repo:

  1. `gh issue list --json number,title,labels,...` -- the public
     stage signal exposed via `factory:*` labels (U0 vocab).
  2. `state.db.per_target_lock` -- which issue (if any) currently has
     an active role workflow running. Newer than the GH label because
     it's written by the orchestrator at lock acquisition time,
     whereas the label is set BEFORE/AFTER the role run.
  3. `state.db.fix_attempts` + `state.db.role_attempts` -- retry
     budget consumed.
  4. `ticks.jsonl` + `runs/<run_id>/meta.json` -- the most-recent
     human-readable activity for each issue, used for sort order when
     no lock is held.

The function NEVER raises on partial-state inputs. Each source is
guarded; a missing state.db, missing JSONL, empty runs/, or GH 404
all degrade to a safe default rather than aborting the page render.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from void_furnace import labels
from void_furnace.config import Config
from void_furnace.labels import LABEL_TO_GROUP, LabelGroup
from void_furnace.run_dir import read_meta
from void_furnace_ui.services._dwell import Status, compute_status
from void_furnace_ui.services._gh import GhClosedIssue, GhRunner

# Display cap for the Flow "Recently completed" section (#127). The
# service over-fetches via ``GhRunner.list_recently_closed(limit=40)``
# so the factory-label filter still produces a full screen of factory-
# touched closes when some closures are operator-only (closed by hand,
# no factory:* label). 20 is the operator-visible row count.
_RECENT_COMPLETIONS_DISPLAY_LIMIT: int = 20

logger = logging.getLogger(__name__)


# The three role names that the factory writes to per_target_lock /
# role_attempts. Kept here as a tuple to centralize the iteration set
# for role_attempts lookups.
_ROLES: tuple[str, ...] = ("triage", "coder", "validator")


@dataclass(frozen=True)
class IssueStage:
    """One open issue's reconciled stage snapshot."""

    issue_number: int
    title: str
    labels: tuple[str, ...]
    group: LabelGroup
    stage_label: str | None
    active_run_id: str | None
    active_role: str | None
    most_recent_run_id: str | None
    most_recent_run_started_at: str | None
    fix_attempts: int
    role_attempts: dict[str, int]
    last_tick_action: str | None
    last_tick_decision: str | None
    last_tick_at: str | None
    # Seconds since the issue's CURRENT label was applied, derived from
    # the most-recent ``label_transitions`` row where ``op='add' AND
    # label=<current_gh_label>``. ``None`` when no matching row exists,
    # the issue has no factory:* label, OR the ``label_transitions``
    # table is missing (pre-feature substrate state.db).
    current_label_age_seconds: int | None
    # ``"green"`` / ``"yellow"`` / ``"red"`` / ``"none"`` -- the status
    # chip computed via ``_dwell.compute_status(stage_label, age)``.
    current_label_status: Status
    # --- F1 reconciliation fields (the review-span gap fix) ----------
    # The factory stamps needs-review/needs-fix/approved on the **PR**,
    # not the issue, and the coder strips factory:in-progress off the
    # issue when it opens the PR. So for the whole review->approve->merge
    # span the issue carries NO factory:* label and ``stage_label`` is
    # None -> ``group`` is UNLABELED. ``effective_state`` reconciles the
    # issue label + linked-PR label + active lock so the list view shows
    # the true lifecycle stage. ``stage_label`` / ``group`` above are
    # kept AS-IS for the detail view (issue-level label still meaningful
    # for the run panel).
    #
    # ``effective_state`` is the reconciled BARE lifecycle state
    # (``"needs-review"``, ``"in-progress"``, ..., or ``"unknown"``).
    effective_state: str
    # The LabelGroup the effective state belongs to
    # (``LabelGroup.UNLABELED`` for ``"unknown"``).
    effective_group: LabelGroup
    # True when issue and PR BOTH carry a factory:* label and they
    # DISAGREE on a non-escalation state, EXCLUDING the normal coder
    # handoff (issue=in-progress + PR in a review-span state). Surfaced
    # as a marker; the most-advanced state still wins for placement.
    conflicted: bool
    # --- J6: needs-human triage-judge verdict (read-only annotation) ----
    # The LATEST ``triage_verdicts`` row for this issue (across all heads),
    # as a dict with keys ``bucket`` (str), ``confidence`` (float),
    # ``reasoning`` (str), ``head_sha`` (str), ``recorded_at`` (str), or
    # ``None`` when the J3 sweep hasn't classified this issue yet (e.g. a
    # non-needs-human issue, or one escalated but not yet swept). The Flow
    # detail view renders it as a read-only chip; routing already happened
    # server-side (J4/J5), so the UI takes no action on it. Defaulted so
    # the dozens of existing ``IssueStage(...)`` constructions in tests and
    # the recently-completed path don't have to pass it.
    triage_verdict: dict[str, Any] | None = None
    # --- Phase RG Step 5: readiness-gate verdict (read-only annotation) --
    # The LATEST ``readiness_verdicts`` row for this issue (across all
    # spec-hashes), as a dict with keys ``bucket`` (str), ``confidence``
    # (float), ``reasoning`` (str), ``spec_hash`` (str), ``recorded_at``
    # (str), or ``None`` when the gate hasn't recorded a TRACTABLE verdict
    # for this issue (an escalated / not-yet-judged issue records no row --
    # see the ``readiness_verdicts`` schema comment). Only accepted/intake
    # issues carry one. The Flow detail view renders it as a read-only chip;
    # routing already happened server-side, so the UI takes no action on it.
    # Defaulted like ``triage_verdict`` so existing ``IssueStage(...)``
    # constructions don't have to pass it.
    readiness_verdict: dict[str, Any] | None = None
    # The LATEST ``readiness_enrichments`` marker for this issue, or ``None``
    # when the gate never auto-enriched its spec. The detail view uses its
    # PRESENCE to show an "enriched" indicator next to the readiness verdict.
    # Read-only; defaulted like ``readiness_verdict``.
    readiness_enrichment: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# F1 reconciliation: issue label + linked-PR label + active lock ->
# effective_state. Pure, unit-tested directly.
# ---------------------------------------------------------------------------

# Advancement rank for non-escalation lifecycle states. Higher = more
# advanced; the most-advanced present label wins for node placement.
# needs-fix ranks above needs-review because the PR has been through
# validation once already. Keyed on BARE state names (``factory:`` prefix
# stripped) so no factory:* literal appears here -- the keys are derived
# from the label CONSTANTS in ``void_furnace.labels`` at module load.
_ADVANCEMENT_RANK: dict[str, int] = {
    labels.TRIAGING.removeprefix("factory:"): 0,
    labels.ACCEPTED.removeprefix("factory:"): 1,
    # refining (Phase RG) is an intake stage that sits between accepted and
    # in-progress: an accepted issue whose spec is ENRICHABLE is moved to
    # refining while the enrichment is applied, then re-admitted. Without an
    # entry here a refining-labeled issue would resolve to the
    # "unknown"/UNLABELED sentinel instead of an intake stage.
    labels.REFINING.removeprefix("factory:"): 2,
    labels.IN_PROGRESS.removeprefix("factory:"): 3,
    labels.NEEDS_REVIEW.removeprefix("factory:"): 4,
    labels.NEEDS_FIX.removeprefix("factory:"): 5,
    labels.APPROVED.removeprefix("factory:"): 6,
    labels.REJECTED.removeprefix("factory:"): 7,
}

# Bare escalation state names (these override everything; their presence
# is NEVER a conflict). Derived from the label constants.
_ESCALATION_STATES: frozenset[str] = frozenset(
    {
        labels.NEEDS_HUMAN.removeprefix("factory:"),
        labels.PAUSED.removeprefix("factory:"),
    }
)

# The bare lifecycle state the "unknown" sentinel resolves to.
_UNKNOWN_STATE: str = "unknown"

# Bare in-progress state. When the ISSUE still carries this while a PR
# label exists, that's the expected coder handoff transient (coder opens
# the PR, stamps the review-span state on the PR, and only later strips
# in-progress off the issue) -- NOT a conflict. Derived from the label
# constant so no factory:* literal appears here.
_IN_PROGRESS_STATE: str = labels.IN_PROGRESS.removeprefix("factory:")

# Bare issue states that COEXIST with a PR and could be stale-vs-PR, so
# the bounded PR-label fetch policy fetches the linked PR's labels for
# them (in addition to the UNLABELED gap). triaging/accepted (no PR yet),
# rejected (terminal), and escalation states skip the fetch -- the issue
# label is authoritative there. Derived from the label constants.
_PR_COEXISTING_STATES: frozenset[str] = frozenset(
    {
        labels.IN_PROGRESS.removeprefix("factory:"),
        labels.NEEDS_REVIEW.removeprefix("factory:"),
        labels.NEEDS_FIX.removeprefix("factory:"),
        labels.APPROVED.removeprefix("factory:"),
    }
)

# Active-lock role -> the factory:* label CONSTANT whose state the role
# is currently driving toward. Used only when NEITHER the issue nor the
# PR carries a factory:* label (the transient mid-transition gap): a
# running role tells us where the issue effectively is. Mapped to the
# label constant (not a string literal) so effective_group can be looked
# up via LABEL_TO_GROUP without string-building.
_LOCK_ROLE_TO_LABEL: dict[str, str] = {
    "coder": labels.IN_PROGRESS,
    "validator": labels.NEEDS_REVIEW,
    "triage": labels.TRIAGING,
}


def _reconcile_effective_state(
    issue_label: str | None,
    pr_label: str | None,
    lock_role: str | None,
) -> tuple[str, LabelGroup, bool]:
    """Reconcile issue label + linked-PR label + active lock -> effective state.

    Returns ``(effective_state, effective_group, conflicted)`` where
    ``effective_state`` is the BARE lifecycle state name (``factory:``
    stripped) or ``"unknown"``.

    Precedence (per the plan § Design Decisions):

      1. **Escalation override.** If either label is ``needs-human`` ->
         needs-human; elif either is ``paused`` -> paused. Escalation is
         a defined precedence, NOT a conflict.
      2. **Most-advanced wins** among present non-escalation labels, by
         ``_ADVANCEMENT_RANK`` (needs-fix > needs-review because the PR
         has been validated once). The realistic gap case (issue None +
         PR needs-review) has a single present label, so the rank is
         moot and effective == needs-review -- THE fix.
      3. **Active-lock fallback.** If neither label is present but a lock
         role is set, map the role to a state (coder -> in-progress,
         validator -> needs-review, triage -> triaging).
      4. **Unknown.** No label, no lock -> ``("unknown", UNLABELED, False)``.

    ``conflicted`` is True iff BOTH issue_label and pr_label are present,
    map to DIFFERENT bare states, neither is an escalation state, AND the
    issue's bare state is NOT ``in-progress``. The in-progress exclusion
    matters because issue=in-progress + PR=<review-span> is the NORMAL
    coder handoff (the coder opens the PR and stamps the review-span
    state on it, then strips in-progress off the issue only afterward) --
    not a genuine inconsistency. ANY OTHER issue label coexisting with a
    differing PR label is genuinely inconsistent and worth surfacing.

    NEVER raises -- all three inputs may be None (gh failure / no PR /
    no lock); each absence degrades to the next precedence tier.
    """
    issue_bare = issue_label.removeprefix("factory:") if issue_label else None
    pr_bare = pr_label.removeprefix("factory:") if pr_label else None

    # (1) Escalation override. needs-human beats paused beats everything.
    # Match against the FULL label constants (no string-building) so the
    # group is looked up via LABEL_TO_GROUP[<constant>].
    present_labels = {lbl for lbl in (issue_label, pr_label) if lbl is not None}
    for escalation_label in (labels.NEEDS_HUMAN, labels.PAUSED):
        if escalation_label in present_labels:
            # Escalation is a defined precedence, not a conflict.
            return (
                escalation_label.removeprefix("factory:"),
                LABEL_TO_GROUP[escalation_label],
                False,
            )

    # conflict detection (both present, different non-escalation states),
    # EXCLUDING issue=in-progress + PR=<anything>: that's the expected
    # coder handoff transient (the only legitimate both-present combo),
    # not a genuine inconsistency. Any OTHER differing issue label
    # coexisting with a PR label IS inconsistent and worth surfacing.
    conflicted = (
        issue_bare is not None
        and pr_bare is not None
        and issue_bare != pr_bare
        and issue_bare not in _ESCALATION_STATES
        and pr_bare not in _ESCALATION_STATES
        and issue_bare != _IN_PROGRESS_STATE
    )

    # (2) Most-advanced present label wins. Carry the winning FULL label
    # so effective_group is LABEL_TO_GROUP[winning_label] -- no string-
    # building of a label from a bare state.
    winning_label: str | None = None
    winning_rank = -1
    for full, bare in ((issue_label, issue_bare), (pr_label, pr_bare)):
        if full is None or bare is None:
            continue
        rank = _ADVANCEMENT_RANK.get(bare, -1)
        if rank > winning_rank:
            winning_rank = rank
            winning_label = full
    if winning_label is not None:
        bare = winning_label.removeprefix("factory:")
        return bare, LABEL_TO_GROUP[winning_label], conflicted

    # (3) Active-lock fallback (neither label present, role running).
    if lock_role:
        lock_label = _LOCK_ROLE_TO_LABEL.get(lock_role)
        if lock_label is not None:
            return (
                lock_label.removeprefix("factory:"),
                LABEL_TO_GROUP[lock_label],
                False,
            )

    # (4) Unknown -- no label, no lock.
    return _UNKNOWN_STATE, LabelGroup.UNLABELED, False


def collect_issue_stages(config: Config, gh_runner: GhRunner) -> tuple[IssueStage, ...]:
    """Reconcile state.db + GH labels + ticks.jsonl + runs/ for every open issue.

    Returns an immutable tuple sorted by:
      1. Active-lock first (most recent acquired_at desc).
      2. Then by last_tick_at desc.
      3. Then by issue_number desc.

    Partial-state safe: every absence is silently absorbed.
    """
    issues = gh_runner.list_issues(config.target_repo)

    locks_by_issue = _read_locks(config.db_path)
    fix_attempts_by_issue = _read_fix_attempts(config.db_path)
    role_attempts_by_issue = _read_role_attempts(config.db_path)
    last_tick_by_issue = _read_last_ticks(config.ticks_path)
    most_recent_runs_by_issue = _scan_runs(config.runs_dir)
    label_add_times_by_issue = _read_label_add_times(config.db_path)
    triage_verdicts_by_issue = _read_triage_verdicts(config.db_path)
    readiness_verdicts_by_issue = _read_readiness_verdicts(config.db_path)
    readiness_enrichments_by_issue = _read_readiness_enrichments(config.db_path)
    now_utc = datetime.now(UTC)

    stages: list[IssueStage] = []
    for issue in issues:
        stage_label = _select_stage_label(issue.labels)
        group = LABEL_TO_GROUP.get(stage_label) if stage_label else None
        if group is None:
            # Issue has no factory:* label. Two reasons this can fire:
            # (1) genuinely fresh submission pre-triage; (2) state-machine
            # transition gap (e.g. label-remove succeeded but label-add
            # failed mid-tick). Surface as UNLABELED so the UI doesn't
            # mis-classify mid-iteration issues as INTAKE-ready (which
            # would suggest the factory will pick them up cold; in case
            # (2) the factory is actively working the issue via the PR's
            # label, not the issue's). Recovery sweep should self-heal.
            group = LabelGroup.UNLABELED

        lock = locks_by_issue.get(issue.number)
        if lock is not None:
            active_run_id: str | None = lock.get("run_id")
            active_role: str | None = lock.get("role")
        else:
            active_run_id = None
            active_role = None

        recent_run = most_recent_runs_by_issue.get(issue.number)
        if recent_run is not None:
            most_recent_run_id: str | None = recent_run["run_id"]
            most_recent_run_started_at: str | None = recent_run["started_at"]
        else:
            most_recent_run_id = None
            most_recent_run_started_at = None

        tick = last_tick_by_issue.get(issue.number)
        if tick is not None:
            last_tick_action: str | None = tick.get("action")
            last_tick_decision: str | None = tick.get("decision")
            last_tick_at: str | None = tick.get("ts")
        else:
            last_tick_action = None
            last_tick_decision = None
            last_tick_at = None

        # Compute "time in current label" + status chip. The
        # label_transitions table records every gh.add_label/remove_label
        # paired op the factory performs; the most-recent `op='add' AND
        # label=<current>` row tells us when the issue entered its
        # current state. ``None`` falls through to "—" + gray chip.
        age_seconds: int | None = None
        if stage_label is not None:
            per_issue_adds = label_add_times_by_issue.get(issue.number, {})
            entered_at_str = per_issue_adds.get(stage_label)
            if entered_at_str is not None:
                try:
                    entered_at = datetime.fromisoformat(entered_at_str)
                except ValueError:
                    entered_at = None
                if entered_at is not None:
                    delta = (now_utc - entered_at).total_seconds()
                    # Negative deltas (clock skew between substrate and
                    # UI host) clamp to 0 -- a tiny negative shows up
                    # as green/0s which is the right visual answer.
                    age_seconds = max(0, int(delta))
        status = compute_status(stage_label, age_seconds)

        # --- F1 reconciliation (the review-span gap fix) ----------------
        # Bounded PR-label fetch policy to limit gh fanout on the 15s
        # autorefresh: only fetch the linked PR's labels when the issue
        # could plausibly have a relevant PR -- i.e. either the issue is
        # UNLABELED (the primary gap: factory:* lives on the PR for the
        # whole review->merge span) OR the issue's bare state is one that
        # COEXISTS with a PR and could be stale-vs-PR
        # (in-progress / needs-review / needs-fix / approved). For
        # triaging / accepted / rejected / needs-human / paused issues we
        # skip the fetch entirely: there is no PR yet, or the state is
        # terminal/escalation and the issue label is authoritative. This
        # keeps the per-render gh calls bounded to roughly the issues
        # actually in the review span.
        # ``stage_label`` (computed above) IS the factory:* label on the
        # issue (or None) -- reuse it rather than recomputing via
        # ``_select_stage_label`` a second time. Derive its bare form once.
        issue_bare = stage_label.removeprefix("factory:") if stage_label else None
        should_fetch_pr_labels = stage_label is None or issue_bare in _PR_COEXISTING_STATES
        pr_label: str | None = None
        if should_fetch_pr_labels:
            pr_labels = gh_runner.get_pr_labels_for_issue(config.target_repo, issue.number)
            pr_label = _select_stage_label(pr_labels)  # filters to factory:*
        effective_state, effective_group, conflicted = _reconcile_effective_state(
            stage_label, pr_label, active_role
        )

        stages.append(
            IssueStage(
                issue_number=issue.number,
                title=issue.title,
                labels=issue.labels,
                group=group,
                stage_label=stage_label,
                active_run_id=active_run_id,
                active_role=active_role,
                most_recent_run_id=most_recent_run_id,
                most_recent_run_started_at=most_recent_run_started_at,
                fix_attempts=fix_attempts_by_issue.get(issue.number, 0),
                role_attempts=role_attempts_by_issue.get(issue.number, {}),
                last_tick_action=last_tick_action,
                last_tick_decision=last_tick_decision,
                last_tick_at=last_tick_at,
                current_label_age_seconds=age_seconds,
                current_label_status=status,
                effective_state=effective_state,
                effective_group=effective_group,
                conflicted=conflicted,
                triage_verdict=triage_verdicts_by_issue.get(issue.number),
                readiness_verdict=readiness_verdicts_by_issue.get(issue.number),
                readiness_enrichment=readiness_enrichments_by_issue.get(issue.number),
            )
        )

    # Sort: active locks first (by lock acquired_at desc among active),
    # then by last_tick_at desc, then by issue_number desc.
    def _sort_key(s: IssueStage) -> tuple[int, str, int]:
        # Tier 0: active runs sort ahead of inactive (1 / 0).
        active_tier = 1 if s.active_run_id is not None else 0
        # Tier 1: last_tick_at desc (empty string sorts last among inactive).
        tick_key = s.last_tick_at or ""
        # Tier 2: issue_number desc.
        return (active_tier, tick_key, s.issue_number)

    stages.sort(key=_sort_key, reverse=True)
    return tuple(stages)


@dataclass(frozen=True)
class RecentCompletion:
    """One recently-closed factory-touched issue (Flow "Recently completed" view, #127).

    Built by ``collect_recent_completions`` from ``gh issue list
    --state closed`` joined with ``ticks.jsonl`` for the per-issue
    last-action + iteration_id. A closed issue that carries no factory:*
    label but whose linked PR MERGED is reconciled to a synthetic
    ``"merged"`` outcome — the lifecycle label lived on the now-merged PR,
    not the issue (same root cause as the F1 open-issue gap), so a
    successful merge still lands in the done pile instead of vanishing.
    Only issues that are neither factory-labeled nor linked to a PR are
    dropped — those never touched the factory loop.

    ``last_factory_role`` reflects the LAST tick that processed this
    issue. ``"noop"`` rows are skipped — they aren't role-actions.
    ``None`` means the issue was closed without any tick mentioning it
    (operator-closed with the label pre-applied, or pre-factory rows
    truncated out of ticks.jsonl).
    """

    issue_number: int
    title: str
    labels: tuple[str, ...]
    final_factory_label: str
    final_factory_group: LabelGroup
    closed_at: str
    last_factory_role: str | None
    last_iteration_id: int | None


# Synthetic "Final label" display strings for closed issues reconciled via
# their linked PR rather than an issue label (the lifecycle label lived on
# the PR — same root cause as the F1 open-issue gap). Plain display strings,
# NOT factory:* labels, so the AST guard in tests/test_labels.py is untouched.
_MERGED_DISPLAY_LABEL: str = "merged"
_CLOSED_UNMERGED_DISPLAY_LABEL: str = "closed"


def _classify_completion(
    issue: GhClosedIssue,
    gh_runner: GhRunner,
    target_repo: str,
    merged_pr_numbers: frozenset[int],
) -> tuple[str, LabelGroup] | None:
    """Classify a closed issue's outcome, or return ``None`` to drop it.

    1. The issue carries a factory:* label -> use it (rejected /
       needs-human / approved-at-close / ...).
    2. No label, but its linked PR (the coder's ``**PR:** #n`` comment
       survives close) MERGED -> ``(_MERGED_DISPLAY_LABEL, TERMINAL_OK)``.
       This is the gap fix: a successful merge closes the issue BARE (the
       lifecycle label was on the now-merged PR), so without this join the
       factory's successes vanish — not in the open list (closed) and
       previously skipped here.
    3. No label, linked PR exists but did NOT merge ->
       ``(_CLOSED_UNMERGED_DISPLAY_LABEL, IN_FLIGHT)`` — the factory worked
       it but it didn't ship (still shown, so nothing factory-touched is
       invisible).
    4. No label and no linked PR -> ``None`` (never factory-touched; drop
       so the cap stays honest).

    Null-tolerant: a gh failure makes ``get_pr_number_for_issue`` return
    None (-> drop) or leaves ``merged_pr_numbers`` empty (-> a genuinely
    merged issue degrades to "closed", still VISIBLE); never raises.
    """
    factory_label = _select_stage_label(issue.labels)
    if factory_label is not None:
        return factory_label, LABEL_TO_GROUP[factory_label]
    pr_number = gh_runner.get_pr_number_for_issue(target_repo, issue.number)
    if pr_number is None:
        return None
    if pr_number in merged_pr_numbers:
        return _MERGED_DISPLAY_LABEL, LabelGroup.TERMINAL_OK
    return _CLOSED_UNMERGED_DISPLAY_LABEL, LabelGroup.IN_FLIGHT


def collect_recent_completions(
    config: Config,
    gh_runner: GhRunner,
    limit: int = _RECENT_COMPLETIONS_DISPLAY_LIMIT,
) -> tuple[RecentCompletion, ...]:
    """Return the most recently CLOSED factory-touched issues, newest first.

    Pipeline:
      1. ``gh_runner.list_recently_closed(limit=limit*2)`` over-fetches
         to absorb operator-closed-by-hand rows.
      2. ``_classify_completion`` keeps each closed issue that is either
         factory-labeled OR linked to a PR: a factory:* label uses that
         label; a bare issue whose linked PR merged becomes the synthetic
         ``"merged"`` outcome (the gap fix — successful merges close BARE);
         a bare issue with a linked-but-unmerged PR becomes ``"closed"``;
         only a bare issue with no linked PR is dropped (never factory-
         touched).

    For each survivor: join with ticks.jsonl for the last tick row
    mentioning this issue, and extract its action (role) + iteration_id.

    Sorts by ``closed_at`` desc then caps at ``limit``. The factory-touched
    test (label OR linked PR) is what keeps the cap honest — without it the
    page could show rows the factory never touched.

    All sources are null-tolerant: empty gh response, missing
    ticks.jsonl, malformed rows all degrade to empty / None rather
    than raising.
    """
    closed = gh_runner.list_recently_closed(config.target_repo, limit=limit * 2)
    last_ticks = _read_last_ticks(config.ticks_path)
    # Fetch merged PRs ONCE so the per-issue reconciliation in
    # _classify_completion is a set-membership test, not a gh call per PR.
    # A successful merge closes the issue with NO factory:* label (the
    # lifecycle label lived on the now-merged PR), so this join is what
    # keeps the factory's successes from vanishing from the done pile — the
    # F1 gap, closed-side. On a partial gh outage (this merged-PR list fails
    # but the per-issue PR lookup still succeeds) a merged issue degrades to
    # "closed" yet stays VISIBLE; on a total outage the PR lookup also fails
    # and the bare issue is dropped. Never raises either way.
    # Only merges still reflected on CURRENT master count as "merged" -- a PR
    # whose merge commit was force-pushed away by an operator reset is no
    # longer on the product, so it degrades to "closed" here (operator report
    # 2026-06-02: the merged node counted reverted pre-reset merges). See
    # GhRunner.merged_pr_numbers_on_master.
    merged_pr_numbers = gh_runner.merged_pr_numbers_on_master(config.target_repo)

    out: list[RecentCompletion] = []
    for issue in closed:
        classification = _classify_completion(
            issue, gh_runner, config.target_repo, merged_pr_numbers
        )
        if classification is None:
            continue
        final_label, group = classification

        tick = last_ticks.get(issue.number)
        last_role: str | None = None
        last_iter: int | None = None
        if tick is not None:
            action = tick.get("action", "")
            # "noop" ticks aren't role actions — they fired on this
            # issue's tick window but didn't process it. Skip so the
            # column reflects the last MEANINGFUL action.
            if action and action != "noop":
                last_role = action
            iter_str = tick.get("iteration_id", "")
            if iter_str:
                try:
                    last_iter = int(iter_str)
                except ValueError:
                    last_iter = None

        out.append(
            RecentCompletion(
                issue_number=issue.number,
                title=issue.title,
                labels=issue.labels,
                final_factory_label=final_label,
                final_factory_group=group,
                closed_at=issue.closed_at,
                last_factory_role=last_role,
                last_iteration_id=last_iter,
            )
        )

    out.sort(key=lambda r: (r.closed_at, r.issue_number), reverse=True)
    return tuple(out[:limit])


# ---------------------------------------------------------------------------
# private read helpers (each one independently null-tolerant)
# ---------------------------------------------------------------------------


def _select_stage_label(labels: tuple[str, ...]) -> str | None:
    """Return the (single) `factory:*` label on the issue, or None.

    In normal operation an issue has exactly one factory:* label (the
    workflows enforce mutual exclusion). If two land somehow (race or
    operator action), prefer the first one that's in `LABEL_TO_GROUP`
    so the group field still resolves to something deterministic.
    """
    for label in labels:
        if label in LABEL_TO_GROUP:
            return label
    return None


def _open_state_db_readonly(db_path: Path) -> sqlite3.Connection | None:
    """Open `db_path` in read-only mode, or return None if unavailable.

    Read-only is REQUIRED -- the factory's `State.__init__` runs
    `executescript(_SCHEMA)` which contains `DROP TABLE IF EXISTS
    tick_singleton` + `PRAGMA journal_mode=WAL`. Opening the same DB via
    `State(...)` from this UI process would block / collide with a live
    factory tick's `BEGIN IMMEDIATE`. The `?mode=ro` URI tells SQLite to
    refuse all writes, so even an accidental DDL would fail closed.

    The plan spec (§"Substrate seam" / read-only DB access) calls this
    out explicitly. Do not regress to `State(db_path)`.

    Returns None when the file doesn't exist OR when connect raises
    (corrupt file, permission denied). Caller substitutes a safe empty
    default in either case.
    """
    if not db_path.exists():
        return None
    uri = f"file:{db_path}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:
        # Catches OperationalError (URI rejected, permission denied) +
        # DatabaseError (file is not a sqlite DB) + any other sqlite
        # connect-time failure. Caller falls back to empty defaults.
        logger.warning(
            "flow_state.db_open_failed",
            extra={"db_path": str(db_path), "error": str(exc)},
        )
        return None
    conn.row_factory = sqlite3.Row
    return conn


def _read_locks(db_path: Path) -> dict[int, dict[str, str]]:
    """Return `{issue_number: {run_id, role, acquired_at, expires_at}}`, or `{}`."""
    conn = _open_state_db_readonly(db_path)
    if conn is None:
        return {}
    try:
        try:
            cur = conn.execute(
                "SELECT issue_number, run_id, role, acquired_at, expires_at FROM per_target_lock"
            )
            rows = cur.fetchall()
        except sqlite3.Error as exc:
            # Table doesn't exist yet (fresh substrate before factory has
            # ever run) OR file is not a valid sqlite DB. Either way,
            # safe default.
            logger.warning(
                "flow_state.locks_read_failed",
                extra={"db_path": str(db_path), "error": str(exc)},
            )
            return {}
        out: dict[int, dict[str, str]] = {}
        for row in rows:
            number = row["issue_number"]
            if isinstance(number, int):
                out[number] = {
                    "run_id": str(row["run_id"] or ""),
                    "role": str(row["role"] or ""),
                    "acquired_at": str(row["acquired_at"] or ""),
                    "expires_at": str(row["expires_at"] or ""),
                }
        return out
    finally:
        conn.close()


def _read_fix_attempts(db_path: Path) -> dict[int, int]:
    """Return `{issue_number: count}`, or `{}`."""
    conn = _open_state_db_readonly(db_path)
    if conn is None:
        return {}
    try:
        try:
            cur = conn.execute("SELECT issue_number, count FROM fix_attempts")
            rows = cur.fetchall()
        except sqlite3.Error as exc:
            logger.warning(
                "flow_state.fix_attempts_read_failed",
                extra={"db_path": str(db_path), "error": str(exc)},
            )
            return {}
        out: dict[int, int] = {}
        for row in rows:
            number = row["issue_number"]
            count = row["count"]
            if isinstance(number, int) and isinstance(count, int):
                out[number] = count
        return out
    finally:
        conn.close()


def _read_role_attempts(db_path: Path) -> dict[int, dict[str, int]]:
    """Return `{issue_number: {role: count}}`, or `{}`."""
    conn = _open_state_db_readonly(db_path)
    if conn is None:
        return {}
    try:
        try:
            cur = conn.execute("SELECT issue_number, role, count FROM role_attempts")
            rows = cur.fetchall()
        except sqlite3.Error as exc:
            logger.warning(
                "flow_state.role_attempts_read_failed",
                extra={"db_path": str(db_path), "error": str(exc)},
            )
            return {}
        out: dict[int, dict[str, int]] = {}
        for row in rows:
            number = row["issue_number"]
            role = row["role"]
            count = row["count"]
            if isinstance(number, int) and isinstance(role, str) and isinstance(count, int):
                out.setdefault(number, {})[role] = count
        return out
    finally:
        conn.close()


def _read_label_add_times(db_path: Path) -> dict[int, dict[str, str]]:
    """Return ``{issue_number: {label: latest_add_transitioned_at_iso}}``.

    Queries the ``label_transitions`` table for rows with ``op='add'``,
    keeping only the most-recent timestamp per ``(issue_number, label)``
    pair. Returns ``{}`` when the table is missing (substrate state.db
    from before the feature shipped) so callers can degrade gracefully
    to "no age data" without raising.

    Reads via the same read-only URI connect path as the other helpers
    -- see ``_open_state_db_readonly`` for the WAL / DDL-collision
    rationale.
    """
    conn = _open_state_db_readonly(db_path)
    if conn is None:
        return {}
    try:
        try:
            # GROUP BY (issue_number, label), keep max(transitioned_at).
            # SQLite tolerates non-aggregated columns in a GROUP BY
            # row (it picks an arbitrary one); we explicitly select
            # ``MAX(transitioned_at)`` to be unambiguous.
            cur = conn.execute(
                "SELECT issue_number, label, MAX(transitioned_at) AS latest "
                "FROM label_transitions "
                "WHERE op = 'add' "
                "GROUP BY issue_number, label"
            )
            rows = cur.fetchall()
        except sqlite3.Error as exc:
            # Table missing on a pre-feature substrate state.db. Safe
            # default: no age data. Logged at WARNING so a true table
            # corruption is still visible in the UI service log.
            logger.warning(
                "flow_state.label_transitions_read_failed",
                extra={"db_path": str(db_path), "error": str(exc)},
            )
            return {}
        out: dict[int, dict[str, str]] = {}
        for row in rows:
            number = row["issue_number"]
            label = row["label"]
            latest = row["latest"]
            if isinstance(number, int) and isinstance(label, str) and isinstance(latest, str):
                out.setdefault(number, {})[label] = latest
        return out
    finally:
        conn.close()


def _read_triage_verdicts(db_path: Path) -> dict[int, dict[str, Any]]:
    """Return ``{issue_number: <latest triage_verdicts row>}``, or ``{}``.

    The needs-human triage judge (Phase J Step 3) writes one
    ``triage_verdicts`` row per (issue_number, head_sha) -- a stuck issue
    that escalates, gets a fix-PR, and re-escalates yields one row per
    distinct head. The Flow detail view (J6) shows the LATEST verdict
    across all heads, so we select newest-first and keep only the FIRST
    row encountered per issue_number. Selecting across all heads (not the
    current head) is also the right behavior for the J3-noted staleness
    edge where a PR-close drops the issue back to an empty head -- the
    most-recently-recorded classification is still the most informative
    thing to surface.

    Each value dict carries: ``bucket`` (str), ``confidence`` (float),
    ``reasoning`` (str), ``head_sha`` (str), ``recorded_at`` (str).

    Reads via the same read-only URI connect path as the other helpers
    (see ``_open_state_db_readonly`` for the WAL / DDL-collision
    rationale -- do NOT use ``State(db_path)`` here). Returns ``{}`` when
    the file is missing OR the ``triage_verdicts`` table doesn't exist
    yet (pre-Phase-J substrate state.db) -- guarded exactly like
    ``_read_locks``.
    """
    conn = _open_state_db_readonly(db_path)
    if conn is None:
        return {}
    try:
        try:
            cur = conn.execute(
                "SELECT issue_number, head_sha, bucket, confidence, reasoning, recorded_at "
                "FROM triage_verdicts "
                "ORDER BY recorded_at DESC, id DESC"
            )
            rows = cur.fetchall()
        except sqlite3.Error as exc:
            # Table missing on a pre-Phase-J substrate state.db, or the
            # file is not a valid sqlite DB. Safe default: no verdicts.
            logger.warning(
                "flow_state.triage_verdicts_read_failed",
                extra={"db_path": str(db_path), "error": str(exc)},
            )
            return {}
        out: dict[int, dict[str, Any]] = {}
        for row in rows:
            number = row["issue_number"]
            if not isinstance(number, int):
                continue
            # Rows arrive newest-first; keep ONLY the first (latest) per
            # issue so the UI shows the most recent classification.
            if number in out:
                continue
            out[number] = {
                "bucket": str(row["bucket"] or ""),
                "confidence": float(row["confidence"]) if row["confidence"] is not None else 0.0,
                "reasoning": str(row["reasoning"] or ""),
                "head_sha": str(row["head_sha"] or ""),
                "recorded_at": str(row["recorded_at"] or ""),
            }
        return out
    finally:
        conn.close()


def _read_readiness_verdicts(db_path: Path) -> dict[int, dict[str, Any]]:
    """Return ``{issue_number: <latest readiness_verdicts row>}``, or ``{}``.

    The readiness gate (Phase RG Step 3) writes one ``readiness_verdicts``
    row per (issue_number, spec_hash) TRACTABLE classification -- a
    re-edited spec yields one row per distinct hash, so the verdict history
    shows how the classification shifted as the spec evolved. The Flow
    detail view (Phase RG Step 5) shows the LATEST verdict across all
    spec-hashes, so we select newest-first and keep only the FIRST row
    encountered per issue_number.

    Only TRACTABLE verdicts land here (escalated buckets swap the issue's
    label instead of recording a row -- see the ``readiness_verdicts``
    schema comment in ``state.py``), so a populated entry means an
    accepted/intake issue the gate cleared.

    Each value dict carries: ``bucket`` (str), ``confidence`` (float),
    ``reasoning`` (str), ``spec_hash`` (str), ``recorded_at`` (str).

    Reads via the same read-only URI connect path as the other helpers
    (see ``_open_state_db_readonly`` for the WAL / DDL-collision
    rationale -- do NOT use ``State(db_path)`` here). Returns ``{}`` when
    the file is missing OR the ``readiness_verdicts`` table doesn't exist
    yet (pre-Phase-RG substrate state.db) -- guarded exactly like
    ``_read_triage_verdicts``.
    """
    conn = _open_state_db_readonly(db_path)
    if conn is None:
        return {}
    try:
        try:
            cur = conn.execute(
                "SELECT issue_number, spec_hash, bucket, confidence, reasoning, recorded_at "
                "FROM readiness_verdicts "
                "ORDER BY recorded_at DESC, id DESC"
            )
            rows = cur.fetchall()
        except sqlite3.Error as exc:
            # Table missing on a pre-Phase-RG substrate state.db, or the
            # file is not a valid sqlite DB. Safe default: no verdicts.
            logger.warning(
                "flow_state.readiness_verdicts_read_failed",
                extra={"db_path": str(db_path), "error": str(exc)},
            )
            return {}
        out: dict[int, dict[str, Any]] = {}
        for row in rows:
            number = row["issue_number"]
            if not isinstance(number, int):
                continue
            # Rows arrive newest-first; keep ONLY the first (latest) per
            # issue so the UI shows the most recent classification.
            if number in out:
                continue
            out[number] = {
                "bucket": str(row["bucket"] or ""),
                "confidence": float(row["confidence"]) if row["confidence"] is not None else 0.0,
                "reasoning": str(row["reasoning"] or ""),
                "spec_hash": str(row["spec_hash"] or ""),
                "recorded_at": str(row["recorded_at"] or ""),
            }
        return out
    finally:
        conn.close()


def _read_readiness_enrichments(db_path: Path) -> dict[int, dict[str, Any]]:
    """Return ``{issue_number: <latest readiness_enrichments row>}``, or ``{}``.

    The readiness gate (Phase RG Step 4) writes one ``readiness_enrichments``
    marker row per issue whose spec it auto-enriched (appended the
    strict-mypy annotation clause). The Flow detail view uses the marker's
    PRESENCE to show an "enriched" indicator next to the readiness verdict;
    the newest row per issue wins (ORDER BY recorded_at DESC, id DESC).

    Each value dict carries: ``spec_hash`` (str), ``enrichment`` (str),
    ``recorded_at`` (str).

    Guarded exactly like ``_read_readiness_verdicts``: returns ``{}`` when
    the file is missing OR the ``readiness_enrichments`` table doesn't
    exist yet (pre-Phase-RG substrate state.db).
    """
    conn = _open_state_db_readonly(db_path)
    if conn is None:
        return {}
    try:
        try:
            cur = conn.execute(
                "SELECT issue_number, spec_hash, enrichment, recorded_at "
                "FROM readiness_enrichments "
                "ORDER BY recorded_at DESC, id DESC"
            )
            rows = cur.fetchall()
        except sqlite3.Error as exc:
            # Table missing on a pre-Phase-RG substrate state.db, or the
            # file is not a valid sqlite DB. Safe default: no markers.
            logger.warning(
                "flow_state.readiness_enrichments_read_failed",
                extra={"db_path": str(db_path), "error": str(exc)},
            )
            return {}
        out: dict[int, dict[str, Any]] = {}
        for row in rows:
            number = row["issue_number"]
            if not isinstance(number, int):
                continue
            # Rows arrive newest-first; keep ONLY the first (latest) per issue.
            if number in out:
                continue
            out[number] = {
                "spec_hash": str(row["spec_hash"] or ""),
                "enrichment": str(row["enrichment"] or ""),
                "recorded_at": str(row["recorded_at"] or ""),
            }
        return out
    finally:
        conn.close()


def _read_last_ticks(ticks_path: Path) -> dict[int, dict[str, str]]:
    """Return ``{issue_number: {action, decision, ts, iteration_id}}`` per issue.

    Latest row per issue_number. Reads the entire file and keeps the LAST row for each
    `issue_number` (file is append-only, so last-write wins by
    construction). Malformed lines are skipped silently. Returns `{}`
    on missing file.

    The ``iteration_id`` field was added Phase A; rows from before that
    landing don't include it and stamp empty string. The existing
    open-issue (``IssueStage``) consumer doesn't read it; the recently-
    completed view (``collect_recent_completions``, #127) does.
    """
    if not ticks_path.exists():
        return {}
    try:
        raw = ticks_path.read_text(encoding="utf-8")
    except OSError as exc:
        logger.warning(
            "flow_state.ticks_read_failed",
            extra={"path": str(ticks_path), "error": str(exc)},
        )
        return {}
    out: dict[int, dict[str, str]] = {}
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict):
            continue
        number = row.get("issue_number")
        if not isinstance(number, int):
            continue
        iter_raw = row.get("iteration_id")
        # iteration_id is int in newer schema; coerce to str for the
        # dict value's uniform shape (avoids leaking a Union here).
        iter_str = str(iter_raw) if isinstance(iter_raw, int) else ""
        out[number] = {
            "action": str(row["action"]) if isinstance(row.get("action"), str) else "",
            "decision": str(row["decision"]) if isinstance(row.get("decision"), str) else "",
            "ts": str(row["ts"]) if isinstance(row.get("ts"), str) else "",
            "iteration_id": iter_str,
        }
    return out


def _scan_runs(runs_dir: Path) -> dict[int, dict[str, str]]:
    """Return `{issue_number: {run_id, started_at}}` keyed on most-recent per issue.

    Iterates `runs_dir/<run_id>/meta.json` once; for each `meta` keeps
    the row with the lexicographically-greatest `started_at` per
    issue. ULIDs in the run_id path component would give the same
    ordering, but we key on `started_at` so a hand-renamed dir doesn't
    confuse the sort.
    """
    if not runs_dir.exists() or not runs_dir.is_dir():
        return {}
    out: dict[int, dict[str, str]] = {}
    try:
        children = list(runs_dir.iterdir())
    except OSError as exc:
        logger.warning(
            "flow_state.runs_iter_failed",
            extra={"path": str(runs_dir), "error": str(exc)},
        )
        return {}
    for child in children:
        if not child.is_dir():
            continue
        meta = read_meta(runs_dir, child.name)
        if not meta:
            continue
        number = meta.get("issue_number")
        started_at = meta.get("started_at")
        if not isinstance(number, int) or not isinstance(started_at, str):
            continue
        existing = out.get(number)
        if existing is None or started_at > existing["started_at"]:
            out[number] = {"run_id": child.name, "started_at": started_at}
    return out
