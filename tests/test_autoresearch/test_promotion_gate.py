"""Tests for void_furnace.autoresearch.promotion_gate (Phase N Step N5).

Covers the five primary outcome cases per plan §5.1:

1. PROMOTE -- validation PASS + budget OK + benchmark gain > 5% on every
   touched role + compare candidate wins all 3 seeds.
2. REJECT(regression-floor) -- benchmark shows a role regressed > 5%.
3. REJECT(holdout-violation) -- validation FAILS (early-exit: budget and
   benchmark NOT called, verified via call-count counter).
4. REJECT(budget-exceeded) -- daily_spent + estimated > $5; pause-flag
   row is set; benchmark and compare NOT called.
5. DEFER(marginal) -- benchmark gain < 5% on every role with a mixed
   compare result.

Plus:

- REJECT(compare-regression) -- compare shows parent wins all 3 seeds.
- PROMOTE via candidate-wins-all-compare with marginal bench gain --
  step 4's unanimous compare bypasses the step-5 threshold check.
- PROMOTE via improvement-threshold with a mixed compare result.
- Budget-exceeded pause-flag swap: when the autoresearch CLI's
  "autoresearch" lock is held at gate entry, the gate releases it +
  acquires "operator-paused" so the pause-flag persists.
- REJECT / DEFER lineage failures: best-effort -- the verdict still
  returns and a WARNING is logged.
- total_cycle_cost reflects daily_spent delta across the gate's run.
- Missing CURRENT pointer -> early REJECT.
- GateVerdict frozen-dataclass shape.
- Touched-role derivation: prompt_edit on critic.md → validator family
  roles; model_swap → all roles.

Fixtures clone the on-disk harness/v1 into tmp_path so the N1 validation
gate has a real prompt set to score against. The benchmark + compare
runners are stubbed via the factory seams so unit tests never spawn the
real M7 / M10 work.
"""

from __future__ import annotations

import dataclasses
import json
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from void_furnace.autoresearch import cost_attribution, lock, promotion_gate
from void_furnace.autoresearch.improvement import Improvement
from void_furnace.autoresearch.promotion_gate import (
    DAILY_BUDGET_USD,
    ESTIMATED_CYCLE_COST_USD,
    GateVerdict,
    gate_check,
)
from void_furnace.state import State

_REPO_ROOT = Path(__file__).resolve().parents[2]
_HARNESS_V1 = _REPO_ROOT / "harness" / "v1"


# --------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------- #


def _seed_harness(tmp_path: Path) -> Path:
    """Build a minimal harness layout with v1 (parent) + v2 (candidate).

    Clones the on-disk harness/v1 prompt set into both versions so the
    validation gate's holdout-byte-identity test has real prompts to
    score against. CURRENT points at v1 (the parent). Lineage is seeded
    with v1 already registered.

    Returns the harness root.
    """
    harness_root = tmp_path / "harness"
    harness_root.mkdir(parents=True, exist_ok=True)
    shutil.copytree(_HARNESS_V1, harness_root / "v1")
    # Make v2 a literal copy of v1 so validation passes by default.
    shutil.copytree(_HARNESS_V1, harness_root / "v2")
    (harness_root / "CURRENT").write_text("v1\n", encoding="utf-8")
    (harness_root / "lineage.json").write_text(
        json.dumps(
            {"nodes": [{"version": "v1", "origin": "manual"}], "edges": []},
            indent=2,
        ),
        encoding="utf-8",
    )
    return harness_root


def _make_improvement(
    *,
    files_touched: list[str] | None = None,
    type_: str = "prompt_edit",
) -> Improvement:
    """Build a minimal Improvement for the gate to consume."""
    if files_touched is None:
        files_touched = ["harness/v2/prompts/critic.md"]
    return Improvement(
        id="01HVTEST00000000000000PROMO",
        rank=1,
        title="test improvement",
        type=type_,  # type: ignore[arg-type]
        description="A stub improvement for unit-test consumption.",
        principle_ids=["KDD-2"],
        expected_impact="Better critic accuracy.",
        concrete_change="Tighten the verdict section.",
        files_touched=files_touched,
        proposer_model_id="anthropic_cli/claude-sonnet-4-6",
        autoresearch_iteration_id=1,
        ts=datetime.now(UTC).isoformat(),
        target="harness",
    )


def _patch_holdout_subprocess(returncode: int = 0) -> Any:
    """Return a ``patch`` context that stubs the validator's subprocess call.

    The N1 validation gate ends with a pytest subprocess re-running
    tests/test_holdout.py. In unit tests that don't specifically exercise
    holdout-byte-identity we stub the subprocess so the validation gate
    completes fast.
    """
    completed = subprocess.CompletedProcess(
        args=["uv", "run", "pytest"],
        returncode=returncode,
        stdout="",
        stderr="",
    )
    return patch.object(subprocess, "run", return_value=completed)


# --------------------------------------------------------------------- #
# Runner stubs (count calls, return canned results)
# --------------------------------------------------------------------- #


class _BenchmarkStub:
    """Stub benchmark runner; returns canned (parent_mean, candidate_mean) per role."""

    def __init__(self, per_role: dict[str, tuple[float, float]]) -> None:
        self.per_role = per_role
        self.calls: list[str] = []

    def __call__(self, role: str) -> tuple[float, float]:
        self.calls.append(role)
        # Return zeros by default; this signals "no measurement" to the
        # gate's improvement-threshold check.
        return self.per_role.get(role, (0.0, 0.0))


class _CompareStub:
    """Stub compare runner; returns canned per-seed winner dict."""

    def __init__(self, winners: dict[int, str]) -> None:
        self.winners = winners
        self.calls: list[list[int]] = []

    def __call__(self, seeds: list[int]) -> dict[int, str]:
        self.calls.append(list(seeds))
        return {s: self.winners.get(s, "tie") for s in seeds}


def _benchmark_factory(stub: _BenchmarkStub) -> Any:
    """Return a benchmark-runner factory that always returns the same stub."""

    def _factory(harness_root: Path, candidate_dir: Path, parent_version: str) -> Any:
        del harness_root, candidate_dir, parent_version
        return stub

    return _factory


def _compare_factory(stub: _CompareStub) -> Any:
    """Return a compare-runner factory that always returns the same stub."""

    def _factory(parent_version: str, candidate_version: str) -> Any:
        del parent_version, candidate_version
        return stub

    return _factory


# --------------------------------------------------------------------- #
# Outcome tests
# --------------------------------------------------------------------- #


def test_promote_happy_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """PROMOTE: validation PASS + budget OK + benchmark gain > 5% on every
    role + compare candidate wins all 3 seeds.

    Asserts: GateVerdict.decision=PROMOTE, harness/CURRENT updated to
    candidate version, lineage edge appended with outcome="promoted" +
    improvement_record_path stamped.
    """
    harness_root = _seed_harness(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_root))

    improvement = _make_improvement()
    # Critic prompt edit -> validator family roles
    benchmark = _BenchmarkStub(
        {
            "validator": (5.0, 6.0),  # 20% gain
            "validator_primary": (5.0, 6.0),
            "validator_adversarial": (5.0, 6.0),
        }
    )
    compare = _CompareStub({1: "candidate", 2: "candidate", 3: "candidate"})

    with _patch_holdout_subprocess(returncode=0):
        with State(tmp_path / "state.db") as state:
            verdict = gate_check(
                state,
                improvement,
                harness_root / "v2",
                harness_root=harness_root,
                cost_ledger_path=None,
                benchmark_runner_factory=_benchmark_factory(benchmark),
                compare_runner_factory=_compare_factory(compare),
            )

    assert verdict.decision == "PROMOTE"
    assert verdict.rejection_reason is None
    # CURRENT updated.
    assert (harness_root / "CURRENT").read_text(encoding="utf-8").strip() == "v2"
    # Lineage edge appended.
    lineage = json.loads((harness_root / "lineage.json").read_text(encoding="utf-8"))
    edges = lineage["edges"]
    assert len(edges) == 1
    edge = edges[0]
    assert edge["from"] == "v1"
    assert edge["to"] == "v2"
    assert edge["outcome"] == "promoted"
    assert edge["harness_origin"] == "autoresearch"
    assert edge["improvement_record_path"] == f"harness/improvements/{improvement.id}.md"
    # Benchmark deltas present.
    assert "validator" in verdict.benchmark_deltas
    assert verdict.benchmark_deltas["validator"] == pytest.approx(20.0)
    # Compare results recorded.
    assert verdict.compare_results == {"1": "candidate", "2": "candidate", "3": "candidate"}


def test_reject_regression_floor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """REJECT(regression-floor): validation PASS + budget OK + a role's
    mean regresses more than 5%.

    Asserts: GateVerdict.decision=REJECT, rejection_reason=regression-floor,
    lineage edge with outcome="rejected", CURRENT unchanged.
    """
    harness_root = _seed_harness(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_root))

    improvement = _make_improvement()
    benchmark = _BenchmarkStub(
        {
            "validator": (10.0, 9.0),  # 10% regression -- > 5%
            "validator_primary": (10.0, 10.5),
            "validator_adversarial": (10.0, 10.5),
        }
    )
    # Should not even be called.
    compare = _CompareStub({1: "candidate", 2: "candidate", 3: "candidate"})

    with _patch_holdout_subprocess(returncode=0):
        with State(tmp_path / "state.db") as state:
            verdict = gate_check(
                state,
                improvement,
                harness_root / "v2",
                harness_root=harness_root,
                cost_ledger_path=None,
                benchmark_runner_factory=_benchmark_factory(benchmark),
                compare_runner_factory=_compare_factory(compare),
            )

    assert verdict.decision == "REJECT"
    assert verdict.rejection_reason == "regression-floor"
    assert "validator" in verdict.rationale
    # CURRENT unchanged.
    assert (harness_root / "CURRENT").read_text(encoding="utf-8").strip() == "v1"
    # Lineage edge with rejected outcome.
    lineage = json.loads((harness_root / "lineage.json").read_text(encoding="utf-8"))
    assert lineage["edges"][0]["outcome"] == "rejected"
    # Compare runner was NOT called (early-exit after benchmark).
    assert compare.calls == []


def test_reject_holdout_violation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """REJECT(holdout-violation): validation FAILS; budget + benchmark
    + compare must NOT be called (early-exit verified)."""
    harness_root = _seed_harness(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_root))

    # Inject a banlist phrase into v2's critic.md so real validation
    # REJECTs the candidate.
    critic_path = harness_root / "v2" / "prompts" / "critic.md"
    critic_body = critic_path.read_text(encoding="utf-8")
    critic_path.write_text(
        critic_body + "\nPlease consult the coder rationale before scoring.\n",
        encoding="utf-8",
    )

    improvement = _make_improvement()
    benchmark = _BenchmarkStub({})  # call would yield (0, 0) and fail tests
    compare = _CompareStub({})

    # Cost ledger present but daily_spent will return 0 -- the test
    # asserts the budget gate didn't matter because validation already
    # rejected.
    cost_ledger_path = tmp_path / "cost_ledger.jsonl"
    cost_ledger_path.write_text("", encoding="utf-8")

    with State(tmp_path / "state.db") as state:
        verdict = gate_check(
            state,
            improvement,
            harness_root / "v2",
            harness_root=harness_root,
            cost_ledger_path=cost_ledger_path,
            benchmark_runner_factory=_benchmark_factory(benchmark),
            compare_runner_factory=_compare_factory(compare),
        )

    assert verdict.decision == "REJECT"
    assert verdict.rejection_reason == "holdout-violation"
    # Early-exit verified -- runners untouched.
    assert benchmark.calls == []
    assert compare.calls == []
    # Lineage edge with rejected outcome.
    lineage = json.loads((harness_root / "lineage.json").read_text(encoding="utf-8"))
    assert lineage["edges"][0]["outcome"] == "rejected"
    # CURRENT unchanged.
    assert (harness_root / "CURRENT").read_text(encoding="utf-8").strip() == "v1"


def test_reject_budget_exceeded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """REJECT(budget-exceeded): daily_spent + estimated > $5.

    Pause-flag set (autoresearch_lock holder="operator-paused"). Benchmark
    + compare NOT called.
    """
    harness_root = _seed_harness(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_root))

    improvement = _make_improvement()
    benchmark = _BenchmarkStub({})
    compare = _CompareStub({})

    # Cost ledger has a recent row totaling > (5 - estimated_cycle).
    # We need daily + ESTIMATED > 5; with ESTIMATED=5, anything > 0 trips
    # the gate. Use $0.01 to be unambiguous.
    cost_ledger_path = tmp_path / "cost_ledger.jsonl"
    now_iso = datetime.now(UTC).isoformat()
    row = {
        "ts": now_iso,
        "autoresearch_iteration_id": 1,
        "usd_signal": 0.01,
    }
    cost_ledger_path.write_text(json.dumps(row) + "\n", encoding="utf-8")

    with _patch_holdout_subprocess(returncode=0):
        with State(tmp_path / "state.db") as state:
            verdict = gate_check(
                state,
                improvement,
                harness_root / "v2",
                harness_root=harness_root,
                cost_ledger_path=cost_ledger_path,
                benchmark_runner_factory=_benchmark_factory(benchmark),
                compare_runner_factory=_compare_factory(compare),
            )
            # Pause-flag persisted; assert WITHIN the State context.
            assert lock.is_held(state) == "operator-paused"

    assert verdict.decision == "REJECT"
    assert verdict.rejection_reason == "budget-exceeded"
    # Benchmark + compare NOT called.
    assert benchmark.calls == []
    assert compare.calls == []
    # Lineage edge with rejected outcome.
    lineage = json.loads((harness_root / "lineage.json").read_text(encoding="utf-8"))
    assert lineage["edges"][0]["outcome"] == "rejected"
    # CURRENT unchanged.
    assert (harness_root / "CURRENT").read_text(encoding="utf-8").strip() == "v1"


def test_defer_marginal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """DEFER(marginal): validation PASS + budget OK + benchmark gain
    < 5% on every role.

    Asserts: GateVerdict.decision=DEFER, lineage edge with
    outcome="deferred", CURRENT unchanged. The compare step IS allowed
    to run before the improvement-threshold check (gate ordering); we
    verify the compare DID run.
    """
    harness_root = _seed_harness(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_root))

    improvement = _make_improvement()
    # All gains < 5%.
    benchmark = _BenchmarkStub(
        {
            "validator": (10.0, 10.1),
            "validator_primary": (10.0, 10.2),
            "validator_adversarial": (10.0, 10.4),
        }
    )
    # Mixed compare result -- not all parent, not all candidate.
    compare = _CompareStub({1: "tie", 2: "candidate", 3: "parent"})

    with _patch_holdout_subprocess(returncode=0):
        with State(tmp_path / "state.db") as state:
            verdict = gate_check(
                state,
                improvement,
                harness_root / "v2",
                harness_root=harness_root,
                cost_ledger_path=None,
                benchmark_runner_factory=_benchmark_factory(benchmark),
                compare_runner_factory=_compare_factory(compare),
            )

    assert verdict.decision == "DEFER"
    assert verdict.rejection_reason == "marginal"
    # Compare gate ran (it's step 4, threshold check is step 5).
    assert compare.calls != []
    # Lineage edge with deferred outcome.
    lineage = json.loads((harness_root / "lineage.json").read_text(encoding="utf-8"))
    assert lineage["edges"][0]["outcome"] == "deferred"
    # CURRENT unchanged.
    assert (harness_root / "CURRENT").read_text(encoding="utf-8").strip() == "v1"


def test_reject_compare_regression(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """REJECT(compare-regression): validation PASS + budget OK + benchmark
    OK + compare shows parent wins all 3 seeds."""
    harness_root = _seed_harness(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_root))

    improvement = _make_improvement()
    benchmark = _BenchmarkStub(
        {
            "validator": (5.0, 6.0),  # 20% gain
            "validator_primary": (5.0, 6.0),
            "validator_adversarial": (5.0, 6.0),
        }
    )
    compare = _CompareStub({1: "parent", 2: "parent", 3: "parent"})

    with _patch_holdout_subprocess(returncode=0):
        with State(tmp_path / "state.db") as state:
            verdict = gate_check(
                state,
                improvement,
                harness_root / "v2",
                harness_root=harness_root,
                cost_ledger_path=None,
                benchmark_runner_factory=_benchmark_factory(benchmark),
                compare_runner_factory=_compare_factory(compare),
            )

    assert verdict.decision == "REJECT"
    assert verdict.rejection_reason == "compare-regression"
    # Benchmark deltas carried through.
    assert "validator" in verdict.benchmark_deltas
    # Lineage edge with rejected outcome.
    lineage = json.loads((harness_root / "lineage.json").read_text(encoding="utf-8"))
    assert lineage["edges"][0]["outcome"] == "rejected"
    # CURRENT unchanged.
    assert (harness_root / "CURRENT").read_text(encoding="utf-8").strip() == "v1"


# --------------------------------------------------------------------- #
# Touched-role derivation
# --------------------------------------------------------------------- #


def test_touched_roles_prompt_edit_on_critic_yields_validator_family() -> None:
    """prompt_edit on critic.md → all three validator roles."""
    improvement = _make_improvement(
        files_touched=["harness/v2/prompts/critic.md"], type_="prompt_edit"
    )
    roles = promotion_gate._derive_touched_roles(improvement)
    assert "validator" in roles
    assert "validator_primary" in roles
    assert "validator_adversarial" in roles
    # And only those.
    assert set(roles) == {"validator", "validator_primary", "validator_adversarial"}


def test_touched_roles_model_swap_returns_all_roles() -> None:
    """model_swap → all seven roles benchmarked."""
    improvement = _make_improvement(files_touched=["harness/v2/models.toml"], type_="model_swap")
    roles = promotion_gate._derive_touched_roles(improvement)
    assert len(roles) == 7
    assert "coder" in roles
    assert "triage" in roles


def test_touched_roles_prompt_edit_with_no_prompt_match_falls_back() -> None:
    """Hallucinated files_touched (no prompt file) → fall back to all roles."""
    improvement = _make_improvement(files_touched=["harness/v2/models.toml"], type_="prompt_edit")
    roles = promotion_gate._derive_touched_roles(improvement)
    # Defensive: fall back to all roles, not empty set.
    assert len(roles) == 7


# --------------------------------------------------------------------- #
# Lineage atomicity (PROMOTE)
# --------------------------------------------------------------------- #


def test_promote_lineage_failure_still_flips_current(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the lineage append fails AFTER CURRENT is flipped, the verdict
    still surfaces the error and CURRENT is on the new version.

    Documents the contract: CURRENT flip happens before lineage write;
    a crash between them leaves the substrate on the new version (which
    the next promotion's append will catch up). Reversed order would
    leave lineage claiming a promotion while CURRENT pointed at the
    parent.
    """
    harness_root = _seed_harness(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_root))

    improvement = _make_improvement()
    benchmark = _BenchmarkStub(
        {
            "validator": (5.0, 6.0),
            "validator_primary": (5.0, 6.0),
            "validator_adversarial": (5.0, 6.0),
        }
    )
    compare = _CompareStub({1: "candidate", 2: "candidate", 3: "candidate"})

    # Monkeypatch lineage_mod.append_edge to raise after CURRENT flip.
    from void_furnace.harness import lineage as lineage_mod

    original = lineage_mod.append_edge

    def _boom(*args: Any, **kwargs: Any) -> None:
        raise OSError("simulated lineage write failure")

    monkeypatch.setattr(lineage_mod, "append_edge", _boom)

    with _patch_holdout_subprocess(returncode=0):
        with State(tmp_path / "state.db") as state:
            with pytest.raises(OSError, match="simulated lineage write failure"):
                gate_check(
                    state,
                    improvement,
                    harness_root / "v2",
                    harness_root=harness_root,
                    cost_ledger_path=None,
                    benchmark_runner_factory=_benchmark_factory(benchmark),
                    compare_runner_factory=_compare_factory(compare),
                )

    # CURRENT has been flipped despite the lineage failure.
    assert (harness_root / "CURRENT").read_text(encoding="utf-8").strip() == "v2"
    # Restore for cleanliness.
    monkeypatch.setattr(lineage_mod, "append_edge", original)


# --------------------------------------------------------------------- #
# Verdict dataclass shape
# --------------------------------------------------------------------- #


def test_gate_verdict_defaults() -> None:
    """GateVerdict has sensible defaults for benchmark/compare/cost fields."""
    v = GateVerdict(decision="PROMOTE", rationale="ok")
    assert v.benchmark_deltas == {}
    assert v.compare_results == {}
    assert v.total_cycle_cost == 0.0
    assert v.rejection_reason is None


def test_constants_match_plan() -> None:
    """Spot-check the plan constants line up with §5.1 + §6.4 + §6.7."""
    assert promotion_gate.REGRESSION_FLOOR_PCT == 5.0
    assert promotion_gate.IMPROVEMENT_THRESHOLD_PCT == 5.0
    assert DAILY_BUDGET_USD == 5.00
    assert ESTIMATED_CYCLE_COST_USD == 5.00
    assert promotion_gate.JUDGE_MODEL_ID == "anthropic_cli/claude-sonnet-4-6"
    assert promotion_gate.BENCHMARK_SEEDS_PER_ROLE == 3


def test_gate_verdict_is_frozen() -> None:
    """GateVerdict is a frozen dataclass; attribute assignment raises."""
    v = GateVerdict(decision="PROMOTE", rationale="ok")
    with pytest.raises(dataclasses.FrozenInstanceError):
        v.decision = "REJECT"  # type: ignore[misc]


# --------------------------------------------------------------------- #
# Compare-win-all → PROMOTE (plan §5.1 step 4)
# --------------------------------------------------------------------- #


def test_promote_via_compare_win_all_with_marginal_benchmark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PROMOTE via compare-win-all even if every role's bench gain is
    BELOW the improvement-threshold.

    Plan §5.1 step 4 says "candidate wins all 3 → PROMOTE" unconditionally
    of step 5. We assert: a candidate with every-role bench gain of only
    ~3% (well below 5% threshold) still PROMOTEs because compare unanimously
    favours it.
    """
    harness_root = _seed_harness(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_root))

    improvement = _make_improvement()
    # Bench gains all < 5% threshold.
    benchmark = _BenchmarkStub(
        {
            "validator": (10.0, 10.3),  # 3% gain
            "validator_primary": (10.0, 10.3),
            "validator_adversarial": (10.0, 10.3),
        }
    )
    # Compare is unanimous for candidate.
    compare = _CompareStub({1: "candidate", 2: "candidate", 3: "candidate"})

    with _patch_holdout_subprocess(returncode=0):
        with State(tmp_path / "state.db") as state:
            verdict = gate_check(
                state,
                improvement,
                harness_root / "v2",
                harness_root=harness_root,
                cost_ledger_path=None,
                benchmark_runner_factory=_benchmark_factory(benchmark),
                compare_runner_factory=_compare_factory(compare),
            )

    # PROMOTE wins despite marginal bench gains.
    assert verdict.decision == "PROMOTE"
    assert verdict.rejection_reason is None
    assert "candidate-wins-all-compare" in verdict.rationale
    # CURRENT is now on v2.
    assert (harness_root / "CURRENT").read_text(encoding="utf-8").strip() == "v2"
    # Lineage edge stamped promoted.
    lineage = json.loads((harness_root / "lineage.json").read_text(encoding="utf-8"))
    assert lineage["edges"][0]["outcome"] == "promoted"


def test_promote_via_threshold_with_mixed_compare(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PROMOTE via improvement-threshold when compare is mixed.

    Compare gate returns a non-unanimous result, so step 5 runs. At
    least one role's bench gain >= 5%, so the threshold check returns
    None and the gate falls through to PROMOTE step 6.
    """
    harness_root = _seed_harness(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_root))

    improvement = _make_improvement()
    benchmark = _BenchmarkStub(
        {
            # validator has a 20% gain -- well above 5% threshold.
            "validator": (5.0, 6.0),
            "validator_primary": (5.0, 5.1),  # marginal
            "validator_adversarial": (5.0, 5.1),  # marginal
        }
    )
    # Mixed compare -- not unanimous either direction.
    compare = _CompareStub({1: "candidate", 2: "tie", 3: "candidate"})

    with _patch_holdout_subprocess(returncode=0):
        with State(tmp_path / "state.db") as state:
            verdict = gate_check(
                state,
                improvement,
                harness_root / "v2",
                harness_root=harness_root,
                cost_ledger_path=None,
                benchmark_runner_factory=_benchmark_factory(benchmark),
                compare_runner_factory=_compare_factory(compare),
            )

    assert verdict.decision == "PROMOTE"
    assert "improvement-threshold" in verdict.rationale
    assert (harness_root / "CURRENT").read_text(encoding="utf-8").strip() == "v2"


# --------------------------------------------------------------------- #
# Budget gate: lock-holder swap
# --------------------------------------------------------------------- #


def test_budget_exceeded_swaps_lock_from_autoresearch_to_operator_paused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When budget trips and the lock is already held by 'autoresearch'
    (the CLI's own holder per N8), the gate releases that holder and
    re-acquires as 'operator-paused' so the pause-flag persists after
    the CLI exits.

    Without this swap the operator-paused acquire would raise
    LockHeldError and the pause-flag would silently never persist.
    """
    harness_root = _seed_harness(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_root))

    improvement = _make_improvement()
    benchmark = _BenchmarkStub({})  # should not be called
    compare = _CompareStub({})

    # Cost ledger row that trips the cap.
    cost_ledger_path = tmp_path / "cost_ledger.jsonl"
    cost_ledger_path.write_text(
        json.dumps(
            {
                "ts": datetime.now(UTC).isoformat(),
                "autoresearch_iteration_id": 1,
                "usd_signal": 0.10,
            }
        )
        + "\n",
        encoding="utf-8",
    )

    with _patch_holdout_subprocess(returncode=0):
        with State(tmp_path / "state.db") as state:
            # Seed the lock as the autoresearch CLI would.
            lock.acquire(state, "autoresearch")
            assert lock.is_held(state) == "autoresearch"

            verdict = gate_check(
                state,
                improvement,
                harness_root / "v2",
                harness_root=harness_root,
                cost_ledger_path=cost_ledger_path,
                benchmark_runner_factory=_benchmark_factory(benchmark),
                compare_runner_factory=_compare_factory(compare),
            )
            # Holder has been swapped to operator-paused.
            assert lock.is_held(state) == "operator-paused"

    assert verdict.decision == "REJECT"
    assert verdict.rejection_reason == "budget-exceeded"


# --------------------------------------------------------------------- #
# REJECT/DEFER lineage failures: best-effort (do NOT re-raise)
# --------------------------------------------------------------------- #


def test_reject_lineage_failure_still_returns_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """If lineage.append_edge raises on a REJECT path, the verdict still
    returns. Lineage is best-effort metadata for non-promoting verdicts;
    verdict computation is the load-bearing output.
    """
    import logging

    harness_root = _seed_harness(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_root))

    improvement = _make_improvement()
    # Force a regression-floor REJECT.
    benchmark = _BenchmarkStub(
        {
            "validator": (10.0, 8.0),  # 20% regression
            "validator_primary": (10.0, 10.0),
            "validator_adversarial": (10.0, 10.0),
        }
    )
    compare = _CompareStub({})

    from void_furnace.harness import lineage as lineage_mod

    def _boom(*args: Any, **kwargs: Any) -> None:
        raise OSError("simulated lineage append failure on REJECT")

    monkeypatch.setattr(lineage_mod, "append_edge", _boom)

    with _patch_holdout_subprocess(returncode=0):
        with State(tmp_path / "state.db") as state:
            with caplog.at_level(
                logging.WARNING, logger="void_furnace.autoresearch.promotion_gate"
            ):
                verdict = gate_check(
                    state,
                    improvement,
                    harness_root / "v2",
                    harness_root=harness_root,
                    cost_ledger_path=None,
                    benchmark_runner_factory=_benchmark_factory(benchmark),
                    compare_runner_factory=_compare_factory(compare),
                )

    # Verdict still returned (does NOT raise).
    assert verdict.decision == "REJECT"
    assert verdict.rejection_reason == "regression-floor"
    # Warning was logged.
    assert any("lineage_append_failed" in r.message for r in caplog.records)
    # CURRENT unchanged.
    assert (harness_root / "CURRENT").read_text(encoding="utf-8").strip() == "v1"


def test_defer_lineage_failure_still_returns_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DEFER path also swallows lineage failures and returns the verdict."""
    harness_root = _seed_harness(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_root))

    improvement = _make_improvement()
    # Marginal gains + mixed compare -> DEFER
    benchmark = _BenchmarkStub(
        {
            "validator": (10.0, 10.1),
            "validator_primary": (10.0, 10.2),
            "validator_adversarial": (10.0, 10.4),
        }
    )
    compare = _CompareStub({1: "tie", 2: "candidate", 3: "parent"})

    from void_furnace.harness import lineage as lineage_mod

    def _boom(*args: Any, **kwargs: Any) -> None:
        raise OSError("simulated lineage append failure on DEFER")

    monkeypatch.setattr(lineage_mod, "append_edge", _boom)

    with _patch_holdout_subprocess(returncode=0):
        with State(tmp_path / "state.db") as state:
            verdict = gate_check(
                state,
                improvement,
                harness_root / "v2",
                harness_root=harness_root,
                cost_ledger_path=None,
                benchmark_runner_factory=_benchmark_factory(benchmark),
                compare_runner_factory=_compare_factory(compare),
            )

    assert verdict.decision == "DEFER"
    assert verdict.rejection_reason == "marginal"


# --------------------------------------------------------------------- #
# total_cycle_cost wiring
# --------------------------------------------------------------------- #


def test_total_cycle_cost_reflects_ledger_delta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """total_cycle_cost on the verdict equals the delta in cost_attribution.daily_spent
    between gate entry and return.

    The gate reads daily_spent at entry, then again just before
    returning the verdict; the verdict's total_cycle_cost field is the
    difference. We monkeypatch daily_spent so the second call returns
    a known delta above the first.
    """
    harness_root = _seed_harness(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_root))

    improvement = _make_improvement()
    benchmark = _BenchmarkStub(
        {
            "validator": (5.0, 6.0),
            "validator_primary": (5.0, 6.0),
            "validator_adversarial": (5.0, 6.0),
        }
    )
    compare = _CompareStub({1: "candidate", 2: "candidate", 3: "candidate"})

    # cost_ledger_path is required for the daily_spent code path to fire.
    cost_ledger_path = tmp_path / "cost_ledger.jsonl"
    cost_ledger_path.write_text("", encoding="utf-8")

    call_counter = {"n": 0}

    def _fake_daily_spent(state: Any, path: Path) -> float:
        # Gate's daily_spent call sites in order:
        #   1. entry baseline (start_spent)
        #   2. _check_budget gate
        #   3. _cycle_cost() at the return site
        # First two must return the SAME small value so the budget gate
        # (small + 5 > 5 trips only if small > 0) passes; we use 0.0.
        # Third call jumps to 0.75 so the verdict's total_cycle_cost
        # reflects (0.75 - 0.0) = 0.75.
        call_counter["n"] += 1
        if call_counter["n"] <= 2:
            return 0.0
        return 0.75

    monkeypatch.setattr(cost_attribution, "daily_spent", _fake_daily_spent)

    with _patch_holdout_subprocess(returncode=0):
        with State(tmp_path / "state.db") as state:
            verdict = gate_check(
                state,
                improvement,
                harness_root / "v2",
                harness_root=harness_root,
                cost_ledger_path=cost_ledger_path,
                benchmark_runner_factory=_benchmark_factory(benchmark),
                compare_runner_factory=_compare_factory(compare),
            )

    assert verdict.decision == "PROMOTE"
    assert verdict.total_cycle_cost == pytest.approx(0.75)


def test_total_cycle_cost_zero_when_no_ledger_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """total_cycle_cost defaults to 0.0 when cost_ledger_path is None.

    The gate behaviour for budget-skipped runs (dev / tests) cleanly
    reports 0 rather than guessing.
    """
    harness_root = _seed_harness(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_root))

    improvement = _make_improvement()
    benchmark = _BenchmarkStub(
        {
            "validator": (5.0, 6.0),
            "validator_primary": (5.0, 6.0),
            "validator_adversarial": (5.0, 6.0),
        }
    )
    compare = _CompareStub({1: "candidate", 2: "candidate", 3: "candidate"})

    with _patch_holdout_subprocess(returncode=0):
        with State(tmp_path / "state.db") as state:
            verdict = gate_check(
                state,
                improvement,
                harness_root / "v2",
                harness_root=harness_root,
                cost_ledger_path=None,
                benchmark_runner_factory=_benchmark_factory(benchmark),
                compare_runner_factory=_compare_factory(compare),
            )

    assert verdict.decision == "PROMOTE"
    assert verdict.total_cycle_cost == 0.0


# --------------------------------------------------------------------- #
# Missing CURRENT branch (cheap defensive coverage)
# --------------------------------------------------------------------- #


def test_reject_when_current_pointer_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If harness/CURRENT is absent, the gate REJECTs without running any
    sub-check (cannot identify parent version).
    """
    harness_root = _seed_harness(tmp_path)
    # Delete the pointer.
    (harness_root / "CURRENT").unlink()
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_root))

    improvement = _make_improvement()
    benchmark = _BenchmarkStub({})
    compare = _CompareStub({})

    with State(tmp_path / "state.db") as state:
        verdict = gate_check(
            state,
            improvement,
            harness_root / "v2",
            harness_root=harness_root,
            cost_ledger_path=None,
            benchmark_runner_factory=_benchmark_factory(benchmark),
            compare_runner_factory=_compare_factory(compare),
        )

    assert verdict.decision == "REJECT"
    assert "CURRENT pointer missing" in verdict.rationale
    # Sub-checks never ran.
    assert benchmark.calls == []
    assert compare.calls == []
