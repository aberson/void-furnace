"""Single source of truth for the ``factory:*`` GitHub label vocabulary.

The 10 labels below are the COMPLETE set exposed by void_furnace to its
target repo (``void_furnace_calc``). New labels are introduced ONLY here
-- never as inline literals in workflows. The AST regression guard in
``tests/test_labels.py`` enforces this: any ``"factory:..."`` string
literal that lands outside ``labels.py`` will trip the test.

Lifecycle grouping (``LabelGroup`` + ``LABEL_TO_GROUP``) is consumed by
the Phase 1.7 operator UI to classify the per-issue stage on the Flow
page. Adding a new label requires updating both ``ALL_LABELS`` and
``LABEL_TO_GROUP``; the parity guard test catches drift.

See ``documentation/archive/plans/phase-1.7-operator-ui.md`` § Step U0 for the
plan-side requirements this module satisfies.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Final

# ---------------------------------------------------------------------------
# Label vocabulary (the 10 canonical factory:* labels).
# ---------------------------------------------------------------------------

TRIAGING: Final[str] = "factory:triaging"
ACCEPTED: Final[str] = "factory:accepted"
# Phase RG Step 3: the readiness-gate intake stage. RESERVED. The Step-4
# automated spec-enrichment path is a deterministic SINGLE-tick edit that keeps
# the issue at ACCEPTED the entire time (crash-safety: a tick that dies
# mid-enrichment must leave a live-pool label so the issue re-gates next tick,
# not orphan a refining-only issue) -- so it applies NO transient REFINING label.
# The label stays defined here (and in the UI dwell/flow-state maps) as a
# reserved INTAKE-group state for a future multi-tick refine, alongside
# TRIAGING / ACCEPTED.
REFINING: Final[str] = "factory:refining"
IN_PROGRESS: Final[str] = "factory:in-progress"
NEEDS_REVIEW: Final[str] = "factory:needs-review"
APPROVED: Final[str] = "factory:approved"
NEEDS_FIX: Final[str] = "factory:needs-fix"
REJECTED: Final[str] = "factory:rejected"
NEEDS_HUMAN: Final[str] = "factory:needs-human"
PAUSED: Final[str] = "factory:paused"

# ---------------------------------------------------------------------------
# Adjacent ``factory:``-prefix constants that are NOT labels.
#
# These are intentionally OUTSIDE the label vocabulary (``ALL_LABELS`` /
# ``LABEL_TO_GROUP``) -- they are namespace-shared prefixes used in PR
# titles and validator-comment markers respectively. They live here so
# the AST regression guard in ``tests/test_labels.py`` does not trip on
# them in their consuming modules.
# ---------------------------------------------------------------------------

# Bare ``factory:`` namespace prefix. ``factory_spec._bare`` strips this off a
# label to derive its state-machine node name; defining it here (the single
# source of truth for the ``factory:*`` vocabulary) lets the factory-side
# consumer reference the prefix WITHOUT re-introducing a ``"factory:"`` literal,
# keeping the ``tests/test_labels.py`` AST regression guard green.
LABEL_PREFIX: Final[str] = "factory:"

# Coder PR-title prefix: produces titles like ``factory: <issue title>``.
PR_TITLE_PREFIX: Final[str] = "factory: "

# Validator HTML-comment marker prefix: full marker is
# ``<!-- factory:validator head=<sha> -->`` (idempotency guard).
VALIDATOR_MARKER_PREFIX: Final[str] = "factory:validator"

# Needs-human triage-judge HTML-comment marker prefix (Phase J Step 4):
# full marker is ``<!-- factory:triage-judge head=<short_sha> -->``,
# embedded in the mis_scope re-scope-proposal comment for traceability
# (mirrors the validator marker's shape). NOT a lifecycle label -- it is a
# comment-marker prefix, so it stays OUTSIDE ``ALL_LABELS`` / ``LABEL_TO_GROUP``.
TRIAGE_JUDGE_MARKER_PREFIX: Final[str] = "factory:triage-judge"

# Gate-evidence block fences (Phase CV Step 2): the validator embeds a
# machine-captured RED-gate evidence section BETWEEN these two HTML-comment
# fences inside its NEEDS_FIX comment (``workflows/validator.py:
# _render_gate_evidence``); the coder's ``_fetch_prior_critic_feedback``
# (``workflows/coder.py``) extracts the block by exactly this open/close pair
# and threads it into the fix prompt. HTML comments are used (not a markdown
# heading alone) so arbitrary gate text inside the block -- ruff findings,
# pytest reprs, backtick runs -- can never terminate the fence. Defined here,
# in the module BOTH the producer (validator) and consumer (coder) already
# import, so the fence contract has ONE source of truth: a drift between the
# two ends would silently drop the evidence. NOT lifecycle labels, so they stay
# OUTSIDE ``ALL_LABELS`` / ``LABEL_TO_GROUP`` (and are not ``factory:``-prefixed,
# so the ``tests/test_labels.py`` AST guard does not apply).
GATE_EVIDENCE_START: Final[str] = "<!-- gate-evidence:start -->"
GATE_EVIDENCE_END: Final[str] = "<!-- gate-evidence:end -->"

# ---------------------------------------------------------------------------
# Aggregate + lifecycle grouping.
# ---------------------------------------------------------------------------

ALL_LABELS: Final[tuple[str, ...]] = (
    TRIAGING,
    ACCEPTED,
    REFINING,
    IN_PROGRESS,
    NEEDS_REVIEW,
    APPROVED,
    NEEDS_FIX,
    REJECTED,
    NEEDS_HUMAN,
    PAUSED,
)


class LabelGroup(StrEnum):
    """Lifecycle grouping for UI stage classification (Phase 1.7 U1)."""

    INTAKE = "intake"  # TRIAGING, ACCEPTED, REFINING
    IN_FLIGHT = "in-flight"  # IN_PROGRESS, NEEDS_REVIEW
    TERMINAL_OK = "terminal-ok"  # APPROVED (auto-merge will close)
    NEEDS_RETRY = "needs-retry"  # NEEDS_FIX
    TERMINAL_REJECTED = "terminal-rejected"  # REJECTED
    ESCALATION = "escalation"  # NEEDS_HUMAN, PAUSED
    UNLABELED = "unlabeled"  # No factory:* label — transient state-machine gap
    # mid-transition (e.g. label-remove succeeded but label-add failed) OR a
    # genuinely fresh issue pre-triage. Distinct from INTAKE so the UI doesn't
    # mis-classify mid-iteration issues as "ready to be picked up".
    # Intentionally has no LABEL_TO_GROUP entry (no label maps to it).


LABEL_TO_GROUP: Final[dict[str, LabelGroup]] = {
    TRIAGING: LabelGroup.INTAKE,
    ACCEPTED: LabelGroup.INTAKE,
    REFINING: LabelGroup.INTAKE,
    IN_PROGRESS: LabelGroup.IN_FLIGHT,
    NEEDS_REVIEW: LabelGroup.IN_FLIGHT,
    APPROVED: LabelGroup.TERMINAL_OK,
    NEEDS_FIX: LabelGroup.NEEDS_RETRY,
    REJECTED: LabelGroup.TERMINAL_REJECTED,
    NEEDS_HUMAN: LabelGroup.ESCALATION,
    PAUSED: LabelGroup.ESCALATION,
}
