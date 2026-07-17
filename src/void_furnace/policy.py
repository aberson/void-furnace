"""Factory-wide policy constants.

Single source of truth for data-shape constants referenced from more than
one module (per ``.claude/rules/code-quality.md`` § "One source of truth
for data-shape constants"). Per that rule, duplicate definitions silently
drift and tests with mocks can't catch the drift.

When adding a constant here:
- Make it a leaf module (only ``from __future__`` imports + standard typing).
- Have every producer + consumer ``from void_furnace.policy import <NAME>``;
  never redefine the value in the consuming module.
- Add a regression test that asserts the consuming-module attribute *is*
  the same object as the ``policy`` attribute (see
  ``tests/test_policy.py``).
"""

from __future__ import annotations

from typing import Final

# Pre-flight + validation size cap for a coder PR.
#
# Triage rejects an issue at this cap (H4 pre-flight) to avoid burning a
# ~20-minute coder run on an issue that would inevitably be size-capped at
# PR validation. The validator independently enforces the same cap on the
# resulting diff additions+deletions. Both call sites import this constant
# from here; do not redefine it in either workflow module.
#
# MUST equal the target repo's constitution cap (``FACTORY_RULES.md`` §
# "Quality gates" rule 1 + § "Triage" accept rule, both 250). The target
# constitution is authoritative for "what the factory may build" (it is a
# protected, read-only-from-the-factory doc); this constant is the factory's
# enforced mirror of it. The two drifted (this was 200 while the constitution
# said 250 -- "Raised from 200 to accommodate the UI module plus its AppTest
# harness in a single PR"), which silently rejected governance-compliant
# 250-line PRs. If the constitution's cap changes, change this in lockstep.
PR_SIZE_CAP_LINES: Final[int] = 250


# --------------------------------------------------------------------------
# Protected files allowlist.
#
# Imported by:
#   - ``workflows.coder`` for the pre-merge protected-files check that
#     blocks the coder PR from opening at all.
#   - ``iterations`` for the post-merge re-check (V2 Phase A Step 5 score
#     gate ``no_protected_files``) -- catches the case where a pre-merge
#     gate let a protected edit slip through OR where a future coder PR
#     allowlist drifts away from the score gate.
#
# Both consumers MUST import these names rather than redefining the
# tuple/frozenset locally. ``tests/test_policy.py`` asserts byte-identity
# via ``is`` so a future re-duplication trips CI.
#
# Filename-only check: ``pyproject.toml`` deps-block drift is owned by
# the pre-merge coder allowlist (``_pyproject_deps_changed``), NOT this
# post-merge re-check. The post-merge gate only looks at whole-file
# touches.
PROTECTED_FILES: Final[frozenset[str]] = frozenset(
    {
        "MISSION.md",
        "FACTORY_RULES.md",
        "CLAUDE.md",
        "scripts/ui-smoke.sh",
    }
)
PROTECTED_PREFIXES: Final[tuple[str, ...]] = (".github/",)


# --------------------------------------------------------------------------
# Telemetry decision strings.
#
# ``DECISION_SUBPROCESS_UNKILLABLE`` is the value the orchestrator writes
# into ``ticks.jsonl`` rows' ``decision`` field on the ``SubprocessUnkillable``
# catch path. Score Gate 4 (``no_unkillable_subprocesses``) counts ticks
# carrying this exact string -- producer + consumer share one constant per
# ``.claude/rules/code-quality.md`` § "Grep all downstream consumers when
# changing a key/id shape".
DECISION_SUBPROCESS_UNKILLABLE: Final[str] = "subprocess-unkillable"


# --------------------------------------------------------------------------
# Per-issue escalation ceilings (R4).
#
# Each ceiling is independent; the orchestrator escalates the issue to
# ``factory:needs-human`` as soon as ANY ceiling is reached, recording a
# ``record_escalation_reason`` row in state.db so retros + forensics can
# attribute the escalation. Defaults are tunable; chosen conservatively
# to catch problems early (M1 burned $8 on one issue before
# ``fix_attempts >= 2`` fired -- R4 gates fire BEFORE that).
#
# Producer (orchestrator gate) + consumer (forensics summary line) both
# import these names from here. ``forensics.py`` keeps a documented
# local copy until R4 lands; once this commit ships, the forensics
# constants become aliases.
PER_ISSUE_COST_CEILING_USD: Final[float] = 2.00
PER_ISSUE_TIME_CEILING_S: Final[float] = 3600.0  # 60 minutes
CONVERGENCE_SIMILARITY_THRESHOLD: Final[float] = 0.80

# Convergence-gate DELTA floor (Phase CV Step 1).
#
# The convergence gate compares the two most-recent DISTINCT coder runs.
# It USED to escalate on ``SequenceMatcher(cumulative_diff_old,
# cumulative_diff_new).ratio() >= CONVERGENCE_SIMILARITY_THRESHOLD`` -- but
# both diffs are ``git diff master HEAD`` of the whole PR, so a small
# responsive fix (e.g. 10 lines) on a large PR (e.g. 202 lines) scores
# ~0.99 BY CONSTRUCTION (the shared, unchanged PR body dominates the
# ratio). That false-escalated the green, mergeable PR #199 as
# ``convergence_0.99`` while 85/85 tests passed with one ruff line left.
#
# The gate now measures the PER-ROUND DELTA instead: the number of
# changed-content lines that DIFFER between the two consecutive cumulative
# diffs (the symmetric difference of their +/- line multisets). A genuine
# fix moves a substantive number of lines; a re-emitted (stalled) change
# or a near-noop moves ~0. A round whose delta is AT OR BELOW this floor is
# a stall candidate. A ratio can never defeat the shared-body domination
# (any normalization is dominated by the unchanged lines), so this is an
# ABSOLUTE line count, not a ratio. Kept small + conservative: the
# deterministic-progress override (validator gates getting greener) fires
# BEFORE this check, so a tiny-but-genuine fix that IS making progress is
# already protected; this floor only catches tiny NON-improving churn.
CONVERGENCE_MIN_DELTA_LINES: Final[int] = 2
