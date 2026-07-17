"""Shared frozen dataclasses for void_furnace.

Vocabulary convention: verdict-shaped enums use SCREAMING_SNAKE strings;
GitHub label names are lowercase (`factory:accepted`, etc.) but those are
GitHub's surface, not ours.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class Verdict:
    """Returned by validator subprocess parse."""

    outcome: Literal["PASS", "NEEDS_FIX", "REJECT"]
    reason: str
    raw_output: str
    role: str  # "validator"
    run_id: str


@dataclass(frozen=True)
class TriageVerdict:
    """Returned by triage subprocess parse.

    H4 pre-flight fields (`estimated_lines`, `touched_paths`,
    `acceptance_tests`) are optional with safe defaults so existing
    test fixtures and pre-H4 stored verdicts parse unchanged. Parse
    failure on any individual H4 field defaults that field to
    ``None`` / empty tuple WITHOUT flipping the verdict -- the
    decision field is independent and continues to drive reject-bias
    routing per KDD-6.
    """

    decision: Literal["ACCEPT", "REJECT", "NEEDS_CLARIFICATION"]
    reason: str
    raw_output: str
    run_id: str
    estimated_lines: int | None = None
    touched_paths: tuple[str, ...] = ()
    acceptance_tests: tuple[str, ...] = ()


@dataclass(frozen=True)
class RoleResult:
    """Returned by subprocess_runner.run_role / run_role_local.

    token_usage shape (when present):
        {
          "input_tokens": int,
          "output_tokens": int,
          "cache_read_tokens": int,
          "source": "claude_json"
                    | "estimated"
                    | "ollama-token-count"
                    | "ollama-unreported",
        }

    R5: local-model variants emit ``source`` values starting with
    ``"ollama"``. ``cost.CostLedger.record`` keys on that prefix to
    force ``usd_signal=0`` (no API marginal cost for local-model runs).
    """

    stdout: str
    stderr: str
    exit_code: int
    duration_s: float
    token_usage: dict[str, int | str] | None
    killed: bool


@dataclass(frozen=True)
class ValidatorResult:
    """Returned by the validator workflow.

    Outcomes:
      - VERDICT_POSTED: the critic ran end-to-end and a verdict comment
        was posted with the appropriate label transition applied.
      - CI_PENDING_NOOP: target-side CI is still in flight; the workflow
        no-ops and the next tick re-evaluates. The critic is NEVER
        invoked while CI is ambiguous.
      - ALREADY_VERDICT_NOOP: a validator verdict comment already exists
        for the current PR head SHA; idempotent re-entry no-ops.
      - GATE_RUN_FAIL: clone or gate-command machinery failed before the
        critic could run; no comment, no label change.
      - SUBPROCESS_FAIL: the critic claude subprocess exited non-zero or
        was killed by the kill chain; defaults to NEEDS_FIX comment.
      - NO_LINKED_ISSUE: the PR has no resolvable linked issue body
        (closingIssuesReferences empty, malformed, or get_issue raised).
        The critic is NEVER invoked -- substituting the PR body would
        break the holdout invariant (KDD-2). The PR is labeled
        `factory:needs-human` and a Dark Factory comment posts.
      - MISSING_NAMED_ARTIFACT: Phase 1.6 P1 deterministic pre-flight.
        MISSION.md names a required artifact (e.g. "a dedicated test"
        whose path is named in CLAUDE.md) and the cloned PR head
        contains neither the artifact in the diff nor in the
        pre-existing tree. Routes to NEEDS_FIX (per D1: coder gets one
        more attempt under the existing ``fix_attempts`` budget).
        The critic is NEVER invoked on this path -- the holdout
        invariant stays intact and substrate time on a deterministically
        rejectable PR is sub-second.

    label_inconsistent: True iff one of the label add/remove operations
        on the PR raised. The verdict outcome is unaffected (the comment
        still posted), but the orchestrator/operator should investigate.
    """

    outcome: Literal[
        "VERDICT_POSTED",
        "CI_PENDING_NOOP",
        "ALREADY_VERDICT_NOOP",
        "GATE_RUN_FAIL",
        "SUBPROCESS_FAIL",
        "NO_LINKED_ISSUE",
        "MISSING_NAMED_ARTIFACT",
    ]
    verdict: Verdict | None
    pr_number: int
    run_id: str
    head_sha: str
    reason: str
    label_inconsistent: bool = False


@dataclass(frozen=True)
class AutoMergeResult:
    """Returned by the auto-merge workflow.

    Outcomes:
      - MERGED: PR squash-merged with --delete-branch; linked issue closed
        with the auto-close comment.
      - REVERTED_TO_NEEDS_FIX: at least one CI check finished in a
        non-success terminal state (failure / cancelled / timed_out);
        `factory:approved` removed and `factory:needs-fix` added so the
        next tick routes through the coder fix-pr path.
      - CI_PENDING_NOOP: at least one CI check is still running
        (pending / queued / in_progress / waiting / requested); no merge,
        no label change. Next tick re-evaluates.
      - ALREADY_MERGED_NOOP: PR is already merged or closed. Idempotent
        re-entry: no merge, no label change, no issue close.
      - MERGE_FAIL: `gh pr merge` raised. Best-effort label revert: add
        `factory:needs-fix`, remove `factory:approved` so a human or the
        next tick can investigate.

    issue_number is the linked issue from `closingIssuesReferences` when
    one was found, else None. On MERGED with no linked issue we log a
    warning and skip the issue close (defensive guard -- the validator's
    NO_LINKED_ISSUE path normally prevents reaching `factory:approved`).
    """

    outcome: Literal[
        "MERGED",
        "REVERTED_TO_NEEDS_FIX",
        "CI_PENDING_NOOP",
        "ALREADY_MERGED_NOOP",
        "MERGE_FAIL",
    ]
    pr_number: int
    issue_number: int | None
    reason: str


@dataclass(frozen=True)
class CoderResult:
    """Returned by the coder workflow.

    Outcomes:
      - PR_OPENED: claude produced a valid diff; PR pushed and opened.
      - PR_UPDATED: fix-pr retry reused the existing PR's branch (bug
        #50). Branch was force-with-lease pushed and the PR's labels
        flipped from ``factory:needs-fix`` to ``factory:needs-review``;
        no new PR was created.
      - SIZE_VIOLATION: diff exceeded the PR_SIZE_CAP_LINES cap; no push.
      - PROTECTED_FILES: claude touched a protected path; no push.
      - SUBPROCESS_FAIL: claude exited non-zero or was killed; no push.
      - PUSH_FAIL: branch push or PR creation failed; no push.
      - FIX_BUDGET_EXHAUSTED: fix_attempts.count >= 2; escalated to needs-human.
    """

    outcome: Literal[
        "PR_OPENED",
        "PR_UPDATED",
        "SIZE_VIOLATION",
        "PROTECTED_FILES",
        "SUBPROCESS_FAIL",
        "PUSH_FAIL",
        "FIX_BUDGET_EXHAUSTED",
    ]
    pr_number: int | None
    branch: str
    run_id: str
    fix_attempts: int
    reason: str
