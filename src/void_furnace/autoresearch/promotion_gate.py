"""Autoresearch promotion gate (Phase N Step N5).

Given a draft candidate harness emitted by the Proposer (Phase N Step N4),
the promotion gate decides whether to PROMOTE / REJECT / DEFER the
candidate. The six-step pipeline (plan §5.1) runs cheap-to-expensive so
the operator only spends benchmark + compare cost on candidates that
clear validation and the daily budget cap:

1. Validation gate (calls :func:`autoresearch.validation.validate`).
   REJECT(holdout-violation) on failure; benchmark + compare are NOT
   called.
2. Budget gate (calls :func:`autoresearch.cost_attribution.daily_spent`).
   If ``daily_spent + ESTIMATED_CYCLE_COST_USD > DAILY_BUDGET_USD``,
   REJECT(budget-exceeded) AND set the autoresearch lock holder to
   ``"operator-paused"`` so subsequent invocations also pause until the
   operator clears the lock. When invoked by the autoresearch CLI the
   lock is already held by ``"autoresearch"``; the gate releases that
   holder first so the pause-flag persists after the CLI exits.
3. Benchmark gate. For each role touched by the improvement, runs the
   M7 benchmark (N=1 judge = ``anthropic_cli/claude-sonnet-4-6``) on the
   parent + candidate. If any role's mean score regresses more than
   ``REGRESSION_FLOOR_PCT``, REJECT(regression-floor).
4. Compare gate. Runs :func:`harness.compare.run` on
   ``BENCHMARK_SEEDS_PER_ROLE`` seeds. Three outcomes per plan §5.1
   step 4:

   - Parent wins all seeds → REJECT(compare-regression).
   - Candidate wins all seeds → PROMOTE (skips step 5; the unanimous
     A/B win is sufficient signal even if the bench gain is marginal).
   - Otherwise (mixed wins, ties) → continue to step 5 to differentiate
     via the improvement-threshold check.
5. Improvement-threshold check. Only fires on the "mixed compare"
   branch. If benchmark gain < ``IMPROVEMENT_THRESHOLD_PCT`` on every
   touched role, DEFER(marginal); otherwise PROMOTE.
6. PROMOTE. Atomically rewrite ``harness/CURRENT`` to the candidate
   version, then append the lineage edge with ``outcome="promoted"``.

REJECT and DEFER paths ALSO append lineage edges (``outcome="rejected"``
/ ``outcome="deferred"``) so the DAG records the disposition of every
proposal, not just the promoted ones. Per N4's contract the proposer
deliberately omits the ``"created"`` edge so this gate is the SOLE
writer of the v1 disposition edge.

Touched-role derivation (v1):

- ``prompt_edit``: parse ``improvement.files_touched`` for paths of the
  form ``harness/<version>/prompts/<role>.md`` and benchmark only those
  roles. Falls back to the full benchmark role list when no prompt
  file path matches (defensive against a hallucinated files_touched
  list).
- ``model_swap`` / ``slot_config``: benchmark all seven roles. Both
  mutation kinds can touch any subset of roles via models.toml; without
  parsing the TOML to compute the delta, we conservatively benchmark
  the full set.

Compare seed selection (v1):

- A fixed placeholder tuple in :data:`DEFAULT_COMPARE_SEEDS`. v1 does
  NOT load from the M8 frozen benchmark suite -- production callers
  (the autoresearch CLI in N8) override via the ``compare_seeds``
  kwarg, and tests pass their own seed list. Loading from M8 is a
  follow-up.

Dependency-injection seams: ``benchmark_runner_factory`` and
``compare_runner_factory`` are critical for tests since both calls are
expensive production invocations. The default factories wire to the
real M7 / M10 entry points so production callers omit the seams and
get the real behavior.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from void_furnace.autoresearch import cost_attribution, lock, validation
from void_furnace.autoresearch.improvement import Improvement
from void_furnace.harness import lineage as lineage_mod
from void_furnace.harness import loader as harness_loader
from void_furnace.state import State

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------- #
# Constants (plan §5.1 + §6.4 + §6.7)
# --------------------------------------------------------------------- #

# REJECT if any role's mean score drops more than this percentage from
# the parent benchmark. 5% per plan §5.1 step 3.
REGRESSION_FLOOR_PCT: float = 5.0

# DEFER if every role's mean score gain is below this percentage. 5%
# per plan §5.1 step 5.
IMPROVEMENT_THRESHOLD_PCT: float = 5.0

# Hard cap on rolling 24h autoresearch spend across all cycles. Per
# plan §6.4: "$5/day hard auto-pause". When tripped, the gate also
# writes a pause-flag to the autoresearch lock so subsequent
# invocations skip cleanly.
DAILY_BUDGET_USD: float = 5.00

# Conservative upfront estimate of what one full PROMOTE-path cycle
# costs (proposer + benchmark + compare + judges). Plan §6.4 quotes a
# "$2-$6" range; we take the top of the range so the gate refuses to
# start a cycle that would push us PAST the daily cap, not one that
# would land us AT the cap. The actual cycle cost is recorded in the
# cost-ledger rows tagged with the active ``autoresearch_iteration_id``.
ESTIMATED_CYCLE_COST_USD: float = 5.00

# N=1 judge model id per plan §6.7. A future phase that wants to add
# more judges updates this list in one place.
JUDGE_MODEL_ID: str = "anthropic_cli/claude-sonnet-4-6"

# Number of seeds passed to the compare gate. 3 per plan §5.1 step 4
# ("3-seed sample").
BENCHMARK_SEEDS_PER_ROLE: int = 3

# Default seeds for the compare gate. Placeholder issue ids; production
# callers (the autoresearch CLI in N8) override via the ``compare_seeds``
# kwarg. v1 does NOT load these from the M8 frozen benchmark suite --
# that wiring is a follow-up; tests + early CLI runs pass their own seed
# list so this default is only used as a defensive fallback.
DEFAULT_COMPARE_SEEDS: tuple[int, ...] = (1, 2, 3)

# Holder name for the budget-exceeded pause-flag. The operator clears
# this via the autoresearch-pause / autoresearch-resume launcher dance
# (N8/N9).
_BUDGET_PAUSE_HOLDER: str = "operator-paused"

# Full role set for ``model_swap`` / ``slot_config`` benchmarks. Mirrors
# the v1 role set declared in :data:`benchmark.runner.VALID_ROLES` but
# duplicated here so the gate's policy is explicit (a future role-set
# addition must be reviewed at this seam).
_ALL_ROLES: tuple[str, ...] = (
    "triage",
    "coder",
    "validator",
    "validator_primary",
    "validator_adversarial",
    "retro",
    "replay",
)

# Role names that have a ``prompts/<role>.md`` file in the harness tree.
# Used by the prompt_edit derivation to map file paths to roles.
_PROMPT_ROLES: tuple[str, ...] = ("triage", "coder", "critic", "retro")

# Map prompt filename stem to the benchmark role(s) that consume it.
# ``critic`` is the validator's prompt across the three validator slots
# (single-critic ``validator`` + ``validator_primary`` + ``validator_adversarial``)
# so a critic edit touches all three roles in the benchmark gate.
_PROMPT_TO_ROLES: dict[str, tuple[str, ...]] = {
    "triage": ("triage",),
    "coder": ("coder",),
    "critic": ("validator", "validator_primary", "validator_adversarial"),
    "retro": ("retro",),
}


# --------------------------------------------------------------------- #
# Public verdict
# --------------------------------------------------------------------- #


GateDecision = Literal["PROMOTE", "REJECT", "DEFER"]
RejectionReason = Literal[
    "holdout-violation",
    "budget-exceeded",
    "regression-floor",
    "compare-regression",
    "marginal",
]


@dataclass(frozen=True)
class GateVerdict:
    """Result of running the promotion gate on one candidate harness."""

    decision: GateDecision
    rationale: str
    benchmark_deltas: dict[str, float] = field(default_factory=dict)
    compare_results: dict[str, str] = field(default_factory=dict)
    total_cycle_cost: float = 0.0
    rejection_reason: str | None = None


# --------------------------------------------------------------------- #
# Dependency-injection seam types
# --------------------------------------------------------------------- #


# A benchmark-runner returns a tuple of (parent_mean, candidate_mean) for
# a single role. Tests stub this; production wires through M7.
BenchmarkRunner = Callable[[str], tuple[float, float]]
BenchmarkRunnerFactory = Callable[[Path, Path, str], BenchmarkRunner]

# A compare-runner returns the per-seed winner dict: seed-id -> "parent"
# / "candidate" / "tie". Tests stub this; production wires through M10.
CompareRunner = Callable[[list[int]], dict[int, str]]
CompareRunnerFactory = Callable[[str, str], CompareRunner]


# --------------------------------------------------------------------- #
# Touched-role derivation
# --------------------------------------------------------------------- #


def _derive_touched_roles(improvement: Improvement) -> tuple[str, ...]:
    """Return the benchmark roles touched by ``improvement``.

    See module docstring "Touched-role derivation" for the v1 algorithm.
    Returns a deterministic tuple (sorted) so logs + JSON serializations
    don't churn across runs.
    """
    if improvement.type == "prompt_edit":
        roles: set[str] = set()
        for path in improvement.files_touched:
            # Match harness/<anything>/prompts/<role>.md
            parts = path.split("/")
            if (
                len(parts) >= 4
                and parts[0] == "harness"
                and parts[-2] == "prompts"
                and parts[-1].endswith(".md")
            ):
                stem = parts[-1][: -len(".md")]
                if stem in _PROMPT_TO_ROLES:
                    roles.update(_PROMPT_TO_ROLES[stem])
        if roles:
            return tuple(sorted(roles))
        # No prompt path matched -- fall back to the full role set.
        logger.warning(
            "promotion_gate.touched_roles.fallback_to_full_set improvement_id=%s files_touched=%s",
            improvement.id,
            improvement.files_touched,
        )
        return _ALL_ROLES
    # model_swap / slot_config: benchmark all roles (conservative v1).
    return _ALL_ROLES


# --------------------------------------------------------------------- #
# Default factories (production wiring; tests override)
# --------------------------------------------------------------------- #


def _default_benchmark_runner_factory(
    harness_root: Path,
    candidate_dir: Path,
    parent_version: str,
) -> BenchmarkRunner:
    """Production benchmark runner: dispatches the real M7 benchmark.

    The returned callable, given a role, runs the M7 benchmark against
    BOTH the parent harness and the candidate harness and returns
    ``(parent_mean, candidate_mean)``. Reads the standard frozen
    benchmark suite under ``harness/benchmarks/<suite>.yaml`` (or
    skips when the suite file is missing -- the gate then treats the
    role as a tie via mean=0.0 on both sides, which keeps the gate
    behaviour conservative under partial-suite deployments).

    The candidate's benchmark needs ``CURRENT`` temporarily flipped so
    :func:`benchmark.runner._resolve_prompt_template` reads from the
    candidate. We use a strict-read of the original pointer so a
    finally arm can restore it without conflating "absent" vs.
    "unreadable".

    Not exercised in unit tests -- the gate tests inject their own
    factory. Integration coverage lives in the live Phase N substrate
    UAT (N11).
    """

    # Local import keeps cli parse-time and unit-test imports light --
    # benchmark module pulls model adapters transitively.
    from void_furnace.benchmark import runner as benchmark_runner

    def _benchmark_role(role: str) -> tuple[float, float]:
        # Resolve suite path. v1 maps the validator-family roles to
        # validator.yaml; other roles map 1:1 to their own yaml file.
        suite_role = role
        if role.startswith("validator"):
            suite_role = "validator"
        suite_path = harness_root / "benchmarks" / f"{suite_role}.yaml"
        if not suite_path.is_file():
            logger.warning(
                "promotion_gate.benchmark.suite_missing role=%s suite=%s",
                role,
                suite_path,
            )
            return (0.0, 0.0)

        # Load the suite once.
        import yaml

        raw = yaml.safe_load(suite_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and "entries" in raw:
            entries = raw["entries"]
        else:
            entries = raw
        if not isinstance(entries, list) or not entries:
            return (0.0, 0.0)

        def _run_with_current(version: str) -> float:
            saved = harness_loader.read_current_pointer(harness_root)
            pointer = harness_root / harness_loader.CURRENT_POINTER
            try:
                harness_loader.atomic_write_text(pointer, f"{version}\n")
                report = benchmark_runner.run(
                    role=role,
                    models=[JUDGE_MODEL_ID],
                    judges=[JUDGE_MODEL_ID],
                    suite=list(entries),
                    suite_path=str(suite_path),
                )
            finally:
                if saved is not None:
                    harness_loader.atomic_write_text(pointer, f"{saved}\n")
            ok_rows = [r for r in report.rows if r.error is None]
            if not ok_rows:
                return 0.0
            return sum(r.judge_scores.mean for r in ok_rows) / len(ok_rows)

        parent_mean = _run_with_current(parent_version)
        candidate_mean = _run_with_current(candidate_dir.name)
        return (parent_mean, candidate_mean)

    return _benchmark_role


def _default_compare_runner_factory(
    parent_version: str,
    candidate_version: str,
) -> CompareRunner:
    """Production compare runner: dispatches the real M10 compare CLI.

    Returns a callable that, given a list of seed ids, runs the M10
    A/B compare against a dedicated test target repo and returns the
    per-seed winner dict (seed -> "parent" / "candidate" / "tie").
    The default target repo is read from the ``VF_COMPARE_TARGET_REPO``
    env var; absent that, the runner raises -- the gate's caller must
    configure a test target before the production path is exercised.

    Not exercised in unit tests; the gate tests inject their own
    factory. Live coverage in the Phase N substrate UAT (N11).
    """

    def _compare(seeds: list[int]) -> dict[int, str]:
        # Local imports to keep unit-test paths light.
        import os

        from void_furnace.harness import compare as compare_mod

        target_repo = os.environ.get("VF_COMPARE_TARGET_REPO")
        if not target_repo:
            raise RuntimeError(
                "promotion_gate: VF_COMPARE_TARGET_REPO must be set to a "
                "dedicated test target repo (e.g. "
                "'aberson/void_furnace_calc_test') before the promotion "
                "gate's compare runner can dispatch a real A/B sweep"
            )

        report = compare_mod.run(
            version_a=parent_version,
            version_b=candidate_version,
            seeds=list(seeds),
            target_repo=target_repo,
            tick_runner=compare_mod._default_tick_runner,
        )

        winners: dict[int, str] = {}
        for seed in seeds:
            parent_row = next(
                (r for r in report.rows if r.seed == seed and r.version == parent_version),
                None,
            )
            cand_row = next(
                (r for r in report.rows if r.seed == seed and r.version == candidate_version),
                None,
            )
            parent_score = parent_row.judge_scores.mean if parent_row is not None else 0.0
            cand_score = cand_row.judge_scores.mean if cand_row is not None else 0.0
            # Fall back on pr_merged when judge scores are 0 on both
            # sides (benchmarking disabled).
            if parent_score == 0.0 and cand_score == 0.0:
                parent_merged = parent_row.outcome.pr_merged if parent_row is not None else False
                cand_merged = cand_row.outcome.pr_merged if cand_row is not None else False
                if parent_merged and not cand_merged:
                    winners[seed] = "parent"
                elif cand_merged and not parent_merged:
                    winners[seed] = "candidate"
                else:
                    winners[seed] = "tie"
                continue
            if cand_score > parent_score:
                winners[seed] = "candidate"
            elif parent_score > cand_score:
                winners[seed] = "parent"
            else:
                winners[seed] = "tie"
        return winners

    return _compare


# --------------------------------------------------------------------- #
# Lineage edge helpers
# --------------------------------------------------------------------- #


def _append_disposition_edge(
    *,
    parent_version: str,
    candidate_version: str,
    improvement: Improvement,
    outcome: str,
    harness_root: Path,
    swallow_failures: bool,
    rationale: str | None = None,
) -> None:
    """Append a lineage edge stamping ``outcome`` on the parent->candidate edge.

    Also ensures the candidate node is registered (idempotent
    :func:`lineage.add_node` call) so :func:`lineage.append_edge`'s
    DAG validation finds both endpoints. The N4 proposer creates the
    candidate dir via ``record_lineage=False`` so this gate is the
    sole writer of both the node and the disposition edge.

    ``swallow_failures`` semantics:

    - ``False`` (PROMOTE path): failures are logged at WARNING and
      re-raised. The CURRENT pointer has already flipped; surfacing the
      lineage gap is the caller's signal to repair.
    - ``True`` (REJECT/DEFER paths): failures are logged at WARNING
      and swallowed. Lineage is best-effort metadata for non-promoting
      verdicts; verdict computation is the load-bearing output and the
      caller should still receive it.

    ``rationale`` (Phase N Step N7) optionally stamps the gate's
    verdict rationale on the edge. N7's feedback module surfaces this
    field to the proposer's "recently rejected proposals" context block.
    """
    record_path = f"harness/improvements/{improvement.id}.md"
    lineage_json_path = harness_root / "lineage.json"
    try:
        lineage_mod.add_node(candidate_version, origin="autoresearch", path=lineage_json_path)
        lineage_mod.append_edge(
            from_v=parent_version,
            to_v=candidate_version,
            harness_origin="autoresearch",
            improvement_title=improvement.title,
            outcome=outcome,
            path=lineage_json_path,
            improvement_record_path=record_path,
            rationale=rationale,
        )
    except (ValueError, OSError) as exc:
        logger.warning(
            "promotion_gate.lineage_append_failed outcome=%s candidate=%s error=%s",
            outcome,
            candidate_version,
            exc,
        )
        if not swallow_failures:
            raise


def _atomic_checkout(harness_root: Path, version: str) -> None:
    """Rewrite ``harness/CURRENT`` to point at ``version``.

    Mirrors :func:`harness.cli.cmd_checkout`'s atomic write but without
    the operator-facing prints. Used only on the PROMOTE path so the
    pointer flip lands as a single ``os.replace`` against the inode.
    """
    pointer = harness_root / harness_loader.CURRENT_POINTER
    harness_loader.atomic_write_text(pointer, f"{version}\n")


# --------------------------------------------------------------------- #
# Sub-checks (return a GateVerdict or None)
# --------------------------------------------------------------------- #


def _check_validation(
    candidate_dir: Path,
    parent_version: str,
) -> GateVerdict | None:
    """Run the N1 validation gate. Returns a REJECT verdict on failure."""
    verdict = validation.validate(candidate_dir, parent_version=parent_version)
    if verdict.decision == "PASS":
        return None
    detail = ", ".join(verdict.details) if verdict.details else ""
    rationale = f"validation rejected: {verdict.reason}"
    if detail:
        rationale = f"{rationale} ({detail})"
    return GateVerdict(
        decision="REJECT",
        rationale=rationale,
        rejection_reason="holdout-violation",
    )


def _check_budget(
    state: State,
    cost_ledger_path: Path | None,
) -> tuple[GateVerdict | None, float]:
    """Run the budget gate. Returns (verdict_or_none, daily_spent).

    On REJECT also writes the pause-flag (``operator-paused`` holder)
    so subsequent invocations skip cleanly.

    Production wiring detail: the autoresearch CLI (N8) calls
    :func:`gate_check` while holding the autoresearch lock as
    ``holder="autoresearch"``. A naive ``lock.acquire("operator-paused")``
    in that context raises :class:`LockHeldError` and the pause-flag
    silently never persists. We instead release any ``"autoresearch"``
    holder first (idempotent if not held by that name) and then
    acquire ``"operator-paused"``. If the lock is already held by a
    DIFFERENT third party (e.g. a stale ``"factory"`` holder), we
    swallow the LockHeldError + log -- the other holder's pause-flag
    takes precedence.
    """
    if cost_ledger_path is None:
        return None, 0.0
    daily = cost_attribution.daily_spent(state, cost_ledger_path)
    if daily + ESTIMATED_CYCLE_COST_USD > DAILY_BUDGET_USD:
        # Release any "autoresearch" holder (the CLI's own lock from N8)
        # so the operator-paused holder can take the row. This is a no-op
        # if "autoresearch" is not the current holder.
        try:
            lock.release(state, "autoresearch")
        except Exception as exc:  # defensive -- release is documented as no-raise
            logger.warning(
                "promotion_gate.budget_release_autoresearch_failed error=%s",
                exc,
            )
        try:
            lock.acquire(state, _BUDGET_PAUSE_HOLDER)
        except lock.LockHeldError as exc:
            logger.warning(
                "promotion_gate.budget_pause_flag_skipped existing_holder=%r",
                exc.holder,
            )
        rationale = (
            f"budget exceeded: daily_spent=${daily:.4f} + "
            f"estimated_cycle=${ESTIMATED_CYCLE_COST_USD:.4f} > "
            f"daily_budget=${DAILY_BUDGET_USD:.4f}"
        )
        return (
            GateVerdict(
                decision="REJECT",
                rationale=rationale,
                rejection_reason="budget-exceeded",
                total_cycle_cost=0.0,
            ),
            daily,
        )
    return None, daily


def _check_benchmarks(
    improvement: Improvement,
    benchmark_runner: BenchmarkRunner,
) -> tuple[GateVerdict | None, dict[str, float]]:
    """Run the benchmark gate. Returns (verdict_or_none, deltas).

    ``deltas`` is a dict mapping role -> percentage delta (positive =
    improvement, negative = regression). On any role's regression beyond
    :data:`REGRESSION_FLOOR_PCT` returns a REJECT verdict.

    The percentage uses parent_mean as the denominator; when parent_mean
    is 0.0 we sidestep div-by-zero by using the absolute delta as the
    "percentage" (so a 0.5 raw delta on a 0.0 baseline reads as 50.0).
    """
    roles = _derive_touched_roles(improvement)
    deltas: dict[str, float] = {}
    worst_role: str | None = None
    worst_delta: float = 0.0
    for role in roles:
        parent_mean, candidate_mean = benchmark_runner(role)
        if parent_mean > 0.0:
            delta_pct = ((candidate_mean - parent_mean) / parent_mean) * 100.0
        else:
            # Parent had a zero mean (no successful judged calls); use
            # absolute delta scaled by 100 so the units stay comparable
            # to the percentage case for the regression/improvement
            # thresholds.
            delta_pct = (candidate_mean - parent_mean) * 100.0
        deltas[role] = delta_pct
        if delta_pct < worst_delta:
            worst_delta = delta_pct
            worst_role = role

    if worst_role is not None and worst_delta < -REGRESSION_FLOOR_PCT:
        rationale = (
            f"benchmark regression on role={worst_role!r}: "
            f"delta={worst_delta:.2f}% < -{REGRESSION_FLOOR_PCT:.1f}%"
        )
        return (
            GateVerdict(
                decision="REJECT",
                rationale=rationale,
                rejection_reason="regression-floor",
                benchmark_deltas=deltas,
            ),
            deltas,
        )
    return None, deltas


def _check_compare(
    compare_runner: CompareRunner,
    seeds: list[int],
) -> tuple[GateVerdict | None, dict[int, str], bool]:
    """Run the compare gate. Returns ``(verdict_or_none, winners, candidate_wins_all)``.

    Three outcomes per plan §5.1 step 4:

    - Parent wins all seeds → REJECT(compare-regression). Returns a
      REJECT verdict; ``candidate_wins_all`` is False.
    - Candidate wins all seeds → returns ``(None, winners, True)`` so
      the caller can short-circuit step 5 and PROMOTE directly.
    - Mixed wins / ties → returns ``(None, winners, False)`` so the
      caller falls through to the improvement-threshold check.
    """
    winners = compare_runner(seeds)
    if winners and all(w == "parent" for w in winners.values()):
        rationale = (
            f"compare regression: parent won all {len(winners)} seeds ({sorted(winners.keys())})"
        )
        return (
            GateVerdict(
                decision="REJECT",
                rationale=rationale,
                rejection_reason="compare-regression",
                compare_results={str(k): v for k, v in winners.items()},
            ),
            winners,
            False,
        )
    candidate_wins_all = bool(winners) and all(w == "candidate" for w in winners.values())
    return None, winners, candidate_wins_all


def _check_improvement_threshold(
    deltas: dict[str, float],
) -> GateVerdict | None:
    """Improvement-threshold check: DEFER if every role gain is marginal."""
    if not deltas:
        return None
    if all(d < IMPROVEMENT_THRESHOLD_PCT for d in deltas.values()):
        rationale = (
            f"marginal improvement: every role gain < "
            f"{IMPROVEMENT_THRESHOLD_PCT:.1f}% (deltas={deltas})"
        )
        return GateVerdict(
            decision="DEFER",
            rationale=rationale,
            rejection_reason="marginal",
            benchmark_deltas=deltas,
        )
    return None


# --------------------------------------------------------------------- #
# Public entry point
# --------------------------------------------------------------------- #


def gate_check(
    state: State,
    improvement: Improvement,
    candidate_dir: Path,
    *,
    harness_root: Path | None = None,
    cost_ledger_path: Path | None = None,
    benchmark_runner_factory: BenchmarkRunnerFactory | None = None,
    compare_runner_factory: CompareRunnerFactory | None = None,
    compare_seeds: list[int] | None = None,
    parent_version: str | None = None,
) -> GateVerdict:
    """Run the 6-step promotion gate per plan §5.1.

    See module docstring for the step-by-step flow and design decisions.
    Returns a :class:`GateVerdict`; also writes the matching lineage
    edge (``outcome="promoted"`` / ``"rejected"`` / ``"deferred"``) and,
    on PROMOTE, atomically rewrites ``harness/CURRENT`` to the candidate
    version.

    Args:
        state: SQLite state handle (used for budget gate + pause-flag).
        improvement: The proposer-emitted improvement record. The
            promotion gate consumes ``files_touched`` (for touched-role
            derivation) and ``id`` / ``title`` (for the lineage edge's
            ``improvement_record_path`` + ``improvement_title``).
        candidate_dir: Absolute path to the candidate harness directory
            (e.g. ``harness/v2``). The candidate version name is taken
            from ``candidate_dir.name`` so the gate matches the layout
            the proposer produced.
        harness_root: Override for ``harness/`` (tests pass ``tmp_path
            / "harness"``). Defaults to :func:`harness_loader.harness_root`.
        cost_ledger_path: Path to the cost ledger JSONL. When None the
            budget gate is skipped (defensive: tests that don't care
            about budget pass None and the gate behaves as if spend is 0).
        benchmark_runner_factory: Test seam. When None the production
            factory (which runs real M7 benchmarks) is used.
        compare_runner_factory: Test seam. When None the production
            factory (which runs real M10 compare) is used.
        compare_seeds: Test seam for the compare gate's seed list.
            Defaults to :data:`DEFAULT_COMPARE_SEEDS`.
        parent_version: Override for the parent version. When None we
            read ``harness/CURRENT`` -- the production code path.
    """
    if harness_root is None:
        harness_root = harness_loader.harness_root()
    if compare_seeds is None:
        compare_seeds = list(DEFAULT_COMPARE_SEEDS)
    if parent_version is None:
        resolved_parent = harness_loader.read_current_pointer(harness_root)
        if resolved_parent is None:
            # No pointer; gate cannot identify the parent, can't proceed.
            return GateVerdict(
                decision="REJECT",
                rationale=(
                    f"harness CURRENT pointer missing under {harness_root}; "
                    "cannot resolve parent version"
                ),
                rejection_reason="holdout-violation",
            )
        parent_version = resolved_parent
    candidate_version = candidate_dir.name

    # Capture the cost-ledger baseline so total_cycle_cost on the
    # returned verdict reflects what THIS gate invocation spent.
    # Benchmark + compare runners write cost rows during the gate's
    # execution window; daily_spent(now) - daily_spent(start) = the
    # delta. When cost_ledger_path is None (tests, dev), we report 0.0.
    start_spent = (
        cost_attribution.daily_spent(state, cost_ledger_path)
        if cost_ledger_path is not None
        else 0.0
    )

    def _cycle_cost() -> float:
        if cost_ledger_path is None:
            return 0.0
        return cost_attribution.daily_spent(state, cost_ledger_path) - start_spent

    def _stamp(verdict: GateVerdict) -> GateVerdict:
        """Return ``verdict`` with ``total_cycle_cost`` set to the live delta."""
        return GateVerdict(
            decision=verdict.decision,
            rationale=verdict.rationale,
            benchmark_deltas=verdict.benchmark_deltas,
            compare_results=verdict.compare_results,
            total_cycle_cost=_cycle_cost(),
            rejection_reason=verdict.rejection_reason,
        )

    # Step 1: validation gate.
    validation_verdict = _check_validation(candidate_dir, parent_version)
    if validation_verdict is not None:
        _append_disposition_edge(
            parent_version=parent_version,
            candidate_version=candidate_version,
            improvement=improvement,
            outcome="rejected",
            harness_root=harness_root,
            swallow_failures=True,
            rationale=validation_verdict.rationale,
        )
        return _stamp(validation_verdict)

    # Step 2: budget gate.
    budget_verdict, daily = _check_budget(state, cost_ledger_path)
    if budget_verdict is not None:
        _append_disposition_edge(
            parent_version=parent_version,
            candidate_version=candidate_version,
            improvement=improvement,
            outcome="rejected",
            harness_root=harness_root,
            swallow_failures=True,
            rationale=budget_verdict.rationale,
        )
        return _stamp(budget_verdict)

    # Step 3: benchmark gate.
    if benchmark_runner_factory is None:
        benchmark_runner = _default_benchmark_runner_factory(
            harness_root, candidate_dir, parent_version
        )
    else:
        benchmark_runner = benchmark_runner_factory(harness_root, candidate_dir, parent_version)
    benchmark_verdict, deltas = _check_benchmarks(improvement, benchmark_runner)
    if benchmark_verdict is not None:
        _append_disposition_edge(
            parent_version=parent_version,
            candidate_version=candidate_version,
            improvement=improvement,
            outcome="rejected",
            harness_root=harness_root,
            swallow_failures=True,
            rationale=benchmark_verdict.rationale,
        )
        return _stamp(benchmark_verdict)

    # Step 4: compare gate.
    if compare_runner_factory is None:
        compare_runner = _default_compare_runner_factory(parent_version, candidate_version)
    else:
        compare_runner = compare_runner_factory(parent_version, candidate_version)
    # Cap seeds at BENCHMARK_SEEDS_PER_ROLE.
    sample = list(compare_seeds[:BENCHMARK_SEEDS_PER_ROLE])
    compare_verdict, winners, candidate_wins_all = _check_compare(compare_runner, sample)
    if compare_verdict is not None:
        # Carry the benchmark deltas through to the verdict so the
        # operator sees both signals on the rejected record.
        compare_verdict = GateVerdict(
            decision=compare_verdict.decision,
            rationale=compare_verdict.rationale,
            benchmark_deltas=deltas,
            compare_results=compare_verdict.compare_results,
            total_cycle_cost=compare_verdict.total_cycle_cost,
            rejection_reason=compare_verdict.rejection_reason,
        )
        _append_disposition_edge(
            parent_version=parent_version,
            candidate_version=candidate_version,
            improvement=improvement,
            outcome="rejected",
            harness_root=harness_root,
            swallow_failures=True,
            rationale=compare_verdict.rationale,
        )
        return _stamp(compare_verdict)

    # Step 5: improvement-threshold check -- ONLY on the mixed-compare
    # branch. If the compare gate already showed candidate winning all
    # seeds we skip directly to PROMOTE (plan §5.1 step 4).
    if not candidate_wins_all:
        threshold_verdict = _check_improvement_threshold(deltas)
        if threshold_verdict is not None:
            threshold_verdict = GateVerdict(
                decision=threshold_verdict.decision,
                rationale=threshold_verdict.rationale,
                benchmark_deltas=deltas,
                compare_results={str(k): v for k, v in winners.items()},
                total_cycle_cost=threshold_verdict.total_cycle_cost,
                rejection_reason=threshold_verdict.rejection_reason,
            )
            _append_disposition_edge(
                parent_version=parent_version,
                candidate_version=candidate_version,
                improvement=improvement,
                outcome="deferred",
                harness_root=harness_root,
                swallow_failures=True,
                rationale=threshold_verdict.rationale,
            )
            return _stamp(threshold_verdict)

    # Step 6: PROMOTE. Atomically flip CURRENT, then append the lineage
    # edge. The pointer flip MUST land before the lineage edge so a
    # crash between the two leaves the substrate on the new version
    # (which the lineage will catch up to via the next promotion's
    # append). A reversed order would leave the lineage claiming a
    # promotion while CURRENT still pointed at the parent.
    _atomic_checkout(harness_root, candidate_version)
    promotion_path = "candidate-wins-all-compare" if candidate_wins_all else "improvement-threshold"
    rationale = (
        f"PROMOTE {parent_version}->{candidate_version} via {promotion_path}: "
        f"benchmark_deltas={deltas}, compare_winners={winners}, "
        f"daily_spent_pre_cycle=${daily:.4f}"
    )
    _append_disposition_edge(
        parent_version=parent_version,
        candidate_version=candidate_version,
        improvement=improvement,
        outcome="promoted",
        harness_root=harness_root,
        swallow_failures=False,
        rationale=rationale,
    )
    return GateVerdict(
        decision="PROMOTE",
        rationale=rationale,
        benchmark_deltas=deltas,
        compare_results={str(k): v for k, v in winners.items()},
        total_cycle_cost=_cycle_cost(),
        rejection_reason=None,
    )


__all__ = [
    "BENCHMARK_SEEDS_PER_ROLE",
    "DAILY_BUDGET_USD",
    "DEFAULT_COMPARE_SEEDS",
    "ESTIMATED_CYCLE_COST_USD",
    "IMPROVEMENT_THRESHOLD_PCT",
    "JUDGE_MODEL_ID",
    "REGRESSION_FLOOR_PCT",
    "BenchmarkRunner",
    "BenchmarkRunnerFactory",
    "CompareRunner",
    "CompareRunnerFactory",
    "GateDecision",
    "GateVerdict",
    "RejectionReason",
    "gate_check",
]
