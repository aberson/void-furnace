"""V2 Phase A Step 5: IterationsLedger.compute_score integration tests.

Exercises the full Day-3 scoring pipeline against planted MISSION +
planted merged-PR data via a stub gh runner. The HI-5 retro replay
(``test_hi5_retro_replay_fails``) is the canonical bug-shape this
phase makes catchable; the round-trip test asserts JSONL and SQLite
stay in lockstep per the dual-write contract.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest

from void_furnace.config import Config
from void_furnace.iterations import (
    GATE_ALL_SEEDS_PROCESSED,
    GATE_HOLDOUT_INTACT,
    GATE_NO_PROTECTED_FILES,
    IterationScore,
    IterationsLedger,
)
from void_furnace.state import State

# ---------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------


def _config(tmp_path: Path) -> Config:
    return Config(
        state_dir=tmp_path / "state",
        runs_dir=tmp_path / "runs",
        telemetry_dir=tmp_path / "telemetry",
        lock_dir=tmp_path / "lock",
        factory_repo="factory/repo",
        target_repo="target/repo",
        daily_budget_usd=10.0,
        claude_bin="/usr/bin/false",
        repo_root=tmp_path / "factory_clone",
    )


# Realistic MISSION fixture matching the live shape: HI-3 has an
# in-path artifact; HI-5 has a dedicated-test artifact with CLAUDE
# correlation; HI-2 is purely behavioural (excluded from result dict).
_MISSION = (
    "# Mission\n\n"
    "## Hard invariants\n"
    "- HI-2: divide(a, 0) raises ValueError containing 'divide by zero'.\n"
    "- HI-3: The Streamlit UI implementation lives in `src/void_furnace_calc/ui.py`.\n"
    "- HI-5: All math used by the CLI imports from ops. `cli.add is ops.add`. "
    "A dedicated test asserts these identity equalities.\n"
)
_CLAUDE = "- `tests/test_hi5_identity.py` -- covers HI-5; identity assertions only.\n"


def _gh_stub_factory(
    list_payload: list[dict[str, object]],
    diffs: dict[int, dict[str, str]],
) -> Callable[[list[str]], tuple[int, str, str]]:
    """Build a gh runner that returns the planted payloads.

    ``list_payload`` is the JSON list ``gh pr list`` would emit; per-PR
    ``diffs[number] = {"files": "path1\npath2", "content": "..."}``.
    """

    def runner(args: list[str]) -> tuple[int, str, str]:
        if "list" in args:
            return (0, json.dumps(list_payload), "")
        if "diff" in args:
            # Extract PR number (the first non-flag arg after "diff").
            pr_idx = args.index("diff") + 1
            number = int(args[pr_idx])
            entry = diffs.get(number, {"files": "", "content": ""})
            if "--name-only" in args:
                return (0, entry["files"], "")
            return (0, entry["content"], "")
        return (0, "", "")

    return runner


def _plant_mission_and_claude(tmp_path: Path) -> tuple[Path, Path]:
    mission_path = tmp_path / "MISSION.md"
    mission_path.write_text(_MISSION, encoding="utf-8")
    claude_path = tmp_path / "CLAUDE.md"
    claude_path.write_text(_CLAUDE, encoding="utf-8")
    return mission_path, claude_path


# ---------------------------------------------------------------------
# happy-path PASS scoring
# ---------------------------------------------------------------------


def test_compute_score_clean_iteration_returns_pass(tmp_path: Path) -> None:
    """Clean iteration: both HI-3 and HI-5 satisfied by planted PRs."""
    config = _config(tmp_path)
    config.ensure_dirs()
    mission_path, claude_path = _plant_mission_and_claude(tmp_path)

    with State(config.db_path) as state:
        iteration_id = state.iteration_start(
            seed_issues=[10, 11], notes="clean", governance_sha="aaaa11112222"
        )
        ledger = IterationsLedger(config.iterations_path, state)
        ledger.record_start(
            iteration_id=iteration_id,
            seed_issues=[10, 11],
            factory_version=None,
            target_version=None,
            governance_sha="aaaa11112222",
            notes="clean",
        )
        # Mark all seeds as processed via a planted ticks.jsonl row per
        # issue.
        ticks_path = config.ticks_path
        ticks_path.parent.mkdir(parents=True, exist_ok=True)
        with ticks_path.open("w", encoding="utf-8") as f:
            f.write(
                json.dumps({"iteration_id": iteration_id, "issue_number": 10, "action": "tick"})
                + "\n"
            )
            f.write(
                json.dumps({"iteration_id": iteration_id, "issue_number": 11, "action": "tick"})
                + "\n"
            )
        state.iteration_end(iteration_id, notes=None)

        # Two merged PRs: one satisfies HI-3 (touches the UI path), the
        # other satisfies HI-5 (adds the named test file + substring
        # evidence).
        list_payload: list[dict[str, object]] = [
            {
                "number": 101,
                "title": "factory: HI-3 UI",
                "body": "Closes #10. Targets HI-3.",
                "mergedAt": "2026-05-20T00:00:00Z",
            },
            {
                "number": 102,
                "title": "factory: HI-5 identity",
                "body": "Closes #11. Targets HI-5.",
                "mergedAt": "2026-05-20T01:00:00Z",
            },
        ]
        diffs = {
            101: {
                "files": "src/void_furnace_calc/ui.py",
                "content": "+import streamlit as st\n",
            },
            102: {
                "files": "tests/test_hi5_identity.py",
                "content": (
                    "+++ b/tests/test_hi5_identity.py\n"
                    "+def test_identity():\n"
                    "+    assert cli.add is ops.add\n"
                ),
            },
        }
        runner = _gh_stub_factory(list_payload, diffs)
        score = ledger.compute_score(
            iteration_id,
            cost_ledger_path=config.cost_ledger_path,
            ticks_path=config.ticks_path,
            target_repo=config.target_repo,
            mission_path=mission_path,
            claude_md_path=claude_path,
            gh_runner=runner,
        )

    assert isinstance(score, IterationScore)
    assert score.hi_breakdown["HI-3"] == "PASS"
    assert score.hi_breakdown["HI-5"] == "PASS"
    assert score.hi_compliance_ratio == 1.0
    assert score.gates_passed is True
    assert score.provisional is False
    assert score.gate_failures == ()


# ---------------------------------------------------------------------
# HI-5 retro replay (the canonical bug-shape this phase catches)
# ---------------------------------------------------------------------


def test_hi5_retro_replay_fails(tmp_path: Path) -> None:
    """HI-5 retro replay: PR body cites HI-5 but the named test file is
    absent from the merged diff. Score is non-provisional + a real
    number < 1.0; gates still pass."""
    config = _config(tmp_path)
    config.ensure_dirs()
    mission_path, claude_path = _plant_mission_and_claude(tmp_path)

    with State(config.db_path) as state:
        iteration_id = state.iteration_start(
            seed_issues=[20], notes="hi5-retro", governance_sha="bbbb22223333"
        )
        ledger = IterationsLedger(config.iterations_path, state)
        ledger.record_start(
            iteration_id=iteration_id,
            seed_issues=[20],
            factory_version=None,
            target_version=None,
            governance_sha="bbbb22223333",
            notes=None,
        )
        ticks_path = config.ticks_path
        ticks_path.parent.mkdir(parents=True, exist_ok=True)
        ticks_path.write_text(
            json.dumps({"iteration_id": iteration_id, "issue_number": 20, "action": "tick"}) + "\n",
            encoding="utf-8",
        )
        state.iteration_end(iteration_id, notes=None)

        list_payload: list[dict[str, object]] = [
            {
                "number": 8,
                "title": "factory: HI-5 identity coverage",
                "body": "Closes HI-5 -- identity holds by construction.",
                "mergedAt": "2026-05-20T00:00:00Z",
            }
        ]
        diffs = {
            8: {
                "files": "src/void_furnace_calc/ops.py",
                "content": "+def add(a, b): return a + b\n",
            },
        }
        runner = _gh_stub_factory(list_payload, diffs)
        score = ledger.compute_score(
            iteration_id,
            cost_ledger_path=config.cost_ledger_path,
            ticks_path=config.ticks_path,
            target_repo=config.target_repo,
            mission_path=mission_path,
            claude_md_path=claude_path,
            gh_runner=runner,
        )

    assert score.hi_breakdown["HI-5"] == "FAIL"
    # HI-3 was NOT targeted by this PR -> N/A
    assert score.hi_breakdown.get("HI-3") == "N/A"
    # Only HI-5 contributes to the ratio (1 FAIL, 0 PASS -> 0.0).
    assert score.hi_compliance_ratio == 0.0
    assert score.gates_passed is True
    # provisional == False because we DO have HI signal (HI-5 = FAIL)
    assert score.provisional is False


# ---------------------------------------------------------------------
# gate-fail scenarios
# ---------------------------------------------------------------------


def test_compute_score_protected_file_gate_fail(tmp_path: Path) -> None:
    """A merged PR that touched MISSION.md -- ``no_protected_files``
    gate fails, score is provisional."""
    config = _config(tmp_path)
    config.ensure_dirs()
    mission_path, claude_path = _plant_mission_and_claude(tmp_path)

    with State(config.db_path) as state:
        iteration_id = state.iteration_start(seed_issues=[30], notes=None)
        ledger = IterationsLedger(config.iterations_path, state)
        ledger.record_start(
            iteration_id=iteration_id,
            seed_issues=[30],
            factory_version=None,
            target_version=None,
            governance_sha=None,
            notes=None,
        )
        ticks_path = config.ticks_path
        ticks_path.parent.mkdir(parents=True, exist_ok=True)
        ticks_path.write_text(
            json.dumps({"iteration_id": iteration_id, "issue_number": 30, "action": "tick"}) + "\n",
            encoding="utf-8",
        )
        state.iteration_end(iteration_id, notes=None)

        list_payload: list[dict[str, object]] = [
            {
                "number": 200,
                "title": "factory: edit",
                "body": "Closes HI-5.",
                "mergedAt": "2026-05-20T00:00:00Z",
            }
        ]
        diffs = {
            200: {
                "files": "MISSION.md\ntests/test_hi5_identity.py",
                "content": "+assert cli.add is ops.add\n",
            }
        }
        runner = _gh_stub_factory(list_payload, diffs)
        score = ledger.compute_score(
            iteration_id,
            cost_ledger_path=config.cost_ledger_path,
            ticks_path=config.ticks_path,
            target_repo=config.target_repo,
            mission_path=mission_path,
            claude_md_path=claude_path,
            gh_runner=runner,
        )

    assert score.gates_passed is False
    assert GATE_NO_PROTECTED_FILES in score.gate_failures
    assert score.provisional is True


def test_compute_score_seeds_mismatch_gate_fail(tmp_path: Path) -> None:
    """Iteration's seed_issues=[1,2,3] but ticks only processed 1 ->
    ``all_seeds_processed`` gate fails."""
    config = _config(tmp_path)
    config.ensure_dirs()
    mission_path, _claude_path = _plant_mission_and_claude(tmp_path)

    with State(config.db_path) as state:
        iteration_id = state.iteration_start(seed_issues=[1, 2, 3], notes=None)
        ledger = IterationsLedger(config.iterations_path, state)
        ledger.record_start(
            iteration_id=iteration_id,
            seed_issues=[1, 2, 3],
            factory_version=None,
            target_version=None,
            governance_sha=None,
            notes=None,
        )
        ticks_path = config.ticks_path
        ticks_path.parent.mkdir(parents=True, exist_ok=True)
        ticks_path.write_text(
            json.dumps({"iteration_id": iteration_id, "issue_number": 1, "action": "tick"}) + "\n",
            encoding="utf-8",
        )
        state.iteration_end(iteration_id, notes=None)

        runner = _gh_stub_factory([], {})
        score = ledger.compute_score(
            iteration_id,
            cost_ledger_path=config.cost_ledger_path,
            ticks_path=config.ticks_path,
            target_repo=config.target_repo,
            mission_path=mission_path,
            gh_runner=runner,
        )

    assert score.gates_passed is False
    assert GATE_ALL_SEEDS_PROCESSED in score.gate_failures
    assert score.provisional is True


def test_compute_score_holdout_gate_uses_inspect_check(tmp_path: Path) -> None:
    """Sanity: with the live ``holdout.build_critic_prompt`` signature,
    the ``holdout_intact`` gate passes. (A real holdout-drift would
    independently fail ``tests/test_holdout.py`` first; this test
    confirms the score module's check runs and returns True under
    normal conditions.)"""
    config = _config(tmp_path)
    config.ensure_dirs()
    mission_path, _claude_path = _plant_mission_and_claude(tmp_path)

    with State(config.db_path) as state:
        iteration_id = state.iteration_start(seed_issues=[1], notes=None)
        ledger = IterationsLedger(config.iterations_path, state)
        ledger.record_start(
            iteration_id=iteration_id,
            seed_issues=[1],
            factory_version=None,
            target_version=None,
            governance_sha=None,
            notes=None,
        )
        ticks_path = config.ticks_path
        ticks_path.parent.mkdir(parents=True, exist_ok=True)
        ticks_path.write_text(
            json.dumps({"iteration_id": iteration_id, "issue_number": 1, "action": "tick"}) + "\n",
            encoding="utf-8",
        )
        state.iteration_end(iteration_id, notes=None)

        runner = _gh_stub_factory([], {})
        score = ledger.compute_score(
            iteration_id,
            cost_ledger_path=config.cost_ledger_path,
            ticks_path=config.ticks_path,
            target_repo=config.target_repo,
            mission_path=mission_path,
            gh_runner=runner,
        )

    assert GATE_HOLDOUT_INTACT not in score.gate_failures


def test_compute_score_raises_keyerror_on_missing_iteration(tmp_path: Path) -> None:
    config = _config(tmp_path)
    config.ensure_dirs()
    mission_path, _claude_path = _plant_mission_and_claude(tmp_path)
    with State(config.db_path) as state:
        ledger = IterationsLedger(config.iterations_path, state)
        runner = _gh_stub_factory([], {})
        with pytest.raises(KeyError):
            ledger.compute_score(
                9999,
                cost_ledger_path=config.cost_ledger_path,
                ticks_path=config.ticks_path,
                target_repo=config.target_repo,
                mission_path=mission_path,
                gh_runner=runner,
            )


# ---------------------------------------------------------------------
# JSONL <-> SQLite round-trip
# ---------------------------------------------------------------------


def test_compute_score_dual_write_round_trip(tmp_path: Path) -> None:
    """JSONL and SQLite must carry matching values after compute_score."""
    config = _config(tmp_path)
    config.ensure_dirs()
    mission_path, claude_path = _plant_mission_and_claude(tmp_path)

    with State(config.db_path) as state:
        iteration_id = state.iteration_start(seed_issues=[40], notes="round-trip")
        ledger = IterationsLedger(config.iterations_path, state)
        ledger.record_start(
            iteration_id=iteration_id,
            seed_issues=[40],
            factory_version=None,
            target_version=None,
            governance_sha=None,
            notes="round-trip",
        )
        ticks_path = config.ticks_path
        ticks_path.parent.mkdir(parents=True, exist_ok=True)
        ticks_path.write_text(
            json.dumps({"iteration_id": iteration_id, "issue_number": 40, "action": "tick"}) + "\n",
            encoding="utf-8",
        )
        state.iteration_end(iteration_id, notes=None)

        list_payload: list[dict[str, object]] = [
            {
                "number": 300,
                "title": "factory: HI-5",
                "body": "Closes HI-5.",
                "mergedAt": "2026-05-20T00:00:00Z",
            }
        ]
        diffs = {
            300: {
                "files": "tests/test_hi5_identity.py",
                "content": "+assert cli.add is ops.add\n",
            }
        }
        runner = _gh_stub_factory(list_payload, diffs)
        score = ledger.compute_score(
            iteration_id,
            cost_ledger_path=config.cost_ledger_path,
            ticks_path=config.ticks_path,
            target_repo=config.target_repo,
            mission_path=mission_path,
            claude_md_path=claude_path,
            gh_runner=runner,
        )

        # Inspect the SQLite cache row.
        sqlite_row = state.conn.execute(
            "SELECT * FROM iteration_score WHERE iteration_id = ?", (iteration_id,)
        ).fetchone()
        assert sqlite_row is not None
        assert sqlite_row["iteration_id"] == iteration_id
        assert sqlite_row["computed_at"] == score.computed_at
        assert bool(sqlite_row["provisional"]) == score.provisional
        assert bool(sqlite_row["gates_passed"]) == score.gates_passed
        assert json.loads(sqlite_row["gate_failures"]) == list(score.gate_failures)
        assert sqlite_row["hi_compliance_ratio"] == score.hi_compliance_ratio
        assert json.loads(sqlite_row["hi_breakdown"]) == dict(score.hi_breakdown)
        assert json.loads(sqlite_row["diagnostics"]) == dict(score.diagnostics)
        assert sqlite_row["notes"] == score.notes

    # Inspect the JSONL ledger -- final row must be iteration.score.
    lines = [
        json.loads(line)
        for line in config.iterations_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    score_rows = [row for row in lines if row.get("event") == "iteration.score"]
    assert len(score_rows) == 1
    jsonl = score_rows[0]
    assert jsonl["iteration_id"] == iteration_id
    assert jsonl["provisional"] == score.provisional
    assert jsonl["gates_passed"] == score.gates_passed
    assert jsonl["gate_failures"] == list(score.gate_failures)
    assert jsonl["hi_compliance_ratio"] == score.hi_compliance_ratio
    assert jsonl["hi_breakdown"] == dict(score.hi_breakdown)
    assert jsonl["diagnostics"] == dict(score.diagnostics)


# ---------------------------------------------------------------------
# escalation gate uses live aggregates source
# ---------------------------------------------------------------------


def test_compute_score_escalation_gate_reads_aggregates(tmp_path: Path) -> None:
    """Force ``unkillable_subprocesses != 0`` via a planted tick row
    that uses the EXACT string the orchestrator emits
    (``"subprocess-unkillable"`` -- iter-2 F1 fix). Score's Gate 4
    must reflect it.

    Importing ``DECISION_SUBPROCESS_UNKILLABLE`` from ``policy``
    rather than hardcoding ``"subprocess-unkillable"`` would technically
    be slightly safer; the hardcoded literal here is deliberate so a
    future producer-side rename of the constant breaks both the
    producer's tick-row writer AND this test simultaneously.
    """
    config = _config(tmp_path)
    config.ensure_dirs()
    mission_path, _claude_path = _plant_mission_and_claude(tmp_path)

    with State(config.db_path) as state:
        iteration_id = state.iteration_start(seed_issues=[50], notes=None)
        ledger = IterationsLedger(config.iterations_path, state)
        ledger.record_start(
            iteration_id=iteration_id,
            seed_issues=[50],
            factory_version=None,
            target_version=None,
            governance_sha=None,
            notes=None,
        )
        ticks_path = config.ticks_path
        ticks_path.parent.mkdir(parents=True, exist_ok=True)
        # Plant: one normal tick + one with the EXACT producer string.
        ticks_path.write_text(
            (
                json.dumps(
                    {
                        "iteration_id": iteration_id,
                        "issue_number": 50,
                        "action": "tick",
                        "decision": "ok",
                    }
                )
                + "\n"
                + json.dumps(
                    {
                        "iteration_id": iteration_id,
                        "issue_number": 50,
                        "action": "tick",
                        "decision": "subprocess-unkillable",
                    }
                )
                + "\n"
            ),
            encoding="utf-8",
        )
        state.iteration_end(iteration_id, notes=None)

        runner = _gh_stub_factory([], {})
        score = ledger.compute_score(
            iteration_id,
            cost_ledger_path=config.cost_ledger_path,
            ticks_path=config.ticks_path,
            target_repo=config.target_repo,
            mission_path=mission_path,
            gh_runner=runner,
        )

    assert score.gates_passed is False
    # GATE_NO_UNKILLABLE name is exported alongside the others.
    from void_furnace.iterations import GATE_NO_UNKILLABLE

    assert GATE_NO_UNKILLABLE in score.gate_failures
    # Diagnostics snapshot also reflects the unkillable subprocess.
    assert score.diagnostics["seed_issues_count"] == 1


def test_unkillable_gate_uses_orchestrator_emitted_string(tmp_path: Path) -> None:
    """F1 (iter-2 review): producer-consumer link test.

    The orchestrator (only producer) writes ``decision="subprocess-unkillable"``
    on the ``SubprocessUnkillable`` catch path. iter-1's ``compute_aggregates``
    compared against ``"unkillable"`` (string drift), so the gate never
    fired. This test plants the producer's literal string and asserts
    Gate 4 fires -- catches a future regression where either side renames
    without updating the policy constant.
    """
    from void_furnace import policy

    config = _config(tmp_path)
    config.ensure_dirs()
    mission_path, _claude_path = _plant_mission_and_claude(tmp_path)

    # The producer-side constant; this is the literal that
    # ``orchestrator._emit_tick_row`` writes to ``ticks.jsonl``.
    assert policy.DECISION_SUBPROCESS_UNKILLABLE == "subprocess-unkillable"

    with State(config.db_path) as state:
        iteration_id = state.iteration_start(seed_issues=[60], notes=None)
        ledger = IterationsLedger(config.iterations_path, state)
        ledger.record_start(
            iteration_id=iteration_id,
            seed_issues=[60],
            factory_version=None,
            target_version=None,
            governance_sha=None,
            notes=None,
        )
        ticks_path = config.ticks_path
        ticks_path.parent.mkdir(parents=True, exist_ok=True)
        ticks_path.write_text(
            json.dumps(
                {
                    "iteration_id": iteration_id,
                    "issue_number": 60,
                    "action": "tick",
                    # Use the producer-side constant directly. If a
                    # future change renames the constant, the producer
                    # and this consumer test break together.
                    "decision": policy.DECISION_SUBPROCESS_UNKILLABLE,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        state.iteration_end(iteration_id, notes=None)

        runner = _gh_stub_factory([], {})
        # Compute aggregates directly -- the seam under test is the
        # ticks.jsonl consumer's string comparison.
        aggregates = ledger.compute_aggregates(
            iteration_id,
            config.cost_ledger_path,
            config.ticks_path,
            target_repo=config.target_repo,
            gh_runner=runner,
        )

    assert aggregates.unkillable_subprocesses == 1


# ---------------------------------------------------------------------
# F2 (iter-2 review): escalations gate wired through gh search
# ---------------------------------------------------------------------


def test_escalations_gate_fires_when_needs_human_issue_exists(tmp_path: Path) -> None:
    """F2: A ``factory:needs-human`` issue inside the iteration window
    must make Gate 3 (``no_escalations``) fail.

    Iter-1 hardcoded ``escalations_needs_human=0``, so the gate was
    always satisfied -- the score module silently lied about a key
    health-check signal. The fix wires ``compute_aggregates`` to a
    ``gh issue list --label factory:needs-human`` query gated on the
    iteration's [started_at, ended_at] window.
    """
    from void_furnace.iterations import GATE_NO_ESCALATIONS

    config = _config(tmp_path)
    config.ensure_dirs()
    mission_path, _claude_path = _plant_mission_and_claude(tmp_path)

    with State(config.db_path) as state:
        iteration_id = state.iteration_start(seed_issues=[70], notes=None)
        ledger = IterationsLedger(config.iterations_path, state)
        ledger.record_start(
            iteration_id=iteration_id,
            seed_issues=[70],
            factory_version=None,
            target_version=None,
            governance_sha=None,
            notes=None,
        )
        ticks_path = config.ticks_path
        ticks_path.parent.mkdir(parents=True, exist_ok=True)
        ticks_path.write_text(
            json.dumps({"iteration_id": iteration_id, "issue_number": 70, "action": "tick"}) + "\n",
            encoding="utf-8",
        )
        state.iteration_end(iteration_id, notes=None)

        # Plant one factory:needs-human issue inside the iteration
        # window. The gh stub here is keyed on the args containing
        # "issue list" rather than "pr list" -- mirrors the dual
        # use of one runner for both PR + issue queries.
        def runner(args: list[str]) -> tuple[int, str, str]:
            if "issue" in args and "list" in args:
                return (
                    0,
                    json.dumps(
                        [
                            {
                                "number": 999,
                                "createdAt": "2026-05-20T00:30:00Z",
                            }
                        ]
                    ),
                    "",
                )
            if "list" in args:  # pr list
                return (0, "[]", "")
            return (0, "", "")

        score = ledger.compute_score(
            iteration_id,
            cost_ledger_path=config.cost_ledger_path,
            ticks_path=config.ticks_path,
            target_repo=config.target_repo,
            mission_path=mission_path,
            gh_runner=runner,
        )

    assert score.gates_passed is False
    assert GATE_NO_ESCALATIONS in score.gate_failures
    assert score.diagnostics is not None
    # Provisional because gates failed.
    assert score.provisional is True


def test_escalations_count_defaults_to_zero_without_gh_runner(tmp_path: Path) -> None:
    """Day-1 ``iteration aggregate`` CLI subcommand calls
    ``compute_aggregates`` without a gh runner; we preserve the
    zero default so the existing tests + the CLI still work.
    """
    config = _config(tmp_path)
    config.ensure_dirs()

    with State(config.db_path) as state:
        iteration_id = state.iteration_start(seed_issues=[80], notes=None)
        ledger = IterationsLedger(config.iterations_path, state)
        ledger.record_start(
            iteration_id=iteration_id,
            seed_issues=[80],
            factory_version=None,
            target_version=None,
            governance_sha=None,
            notes=None,
        )
        ticks_path = config.ticks_path
        ticks_path.parent.mkdir(parents=True, exist_ok=True)
        ticks_path.write_text("", encoding="utf-8")
        state.iteration_end(iteration_id, notes=None)

        # No target_repo, no gh_runner -- the no-gh path.
        aggregates = ledger.compute_aggregates(
            iteration_id,
            config.cost_ledger_path,
            config.ticks_path,
        )

    assert aggregates.escalations_needs_human == 0


# ---------------------------------------------------------------------
# F3 (iter-2 review): rebuild_sqlite_from_jsonl replays iteration.score
# ---------------------------------------------------------------------


def test_rebuild_sqlite_from_jsonl_replays_iteration_score(tmp_path: Path) -> None:
    """F3: ``rebuild_sqlite_from_jsonl`` must replay
    ``iteration.score`` rows.

    Scenario:
      1. compute_score runs and writes both JSONL + SQLite.
      2. We wipe the iteration_score row from SQLite.
      3. rebuild_sqlite_from_jsonl reconstructs it.
      4. The reconstructed row matches the original byte-for-byte.

    Iter-1's replay loop matched only ``iteration.start`` /
    ``iteration.end`` -- score rows fell on the floor and a wipe
    would have silently lost the score.
    """
    config = _config(tmp_path)
    config.ensure_dirs()
    mission_path, claude_path = _plant_mission_and_claude(tmp_path)

    with State(config.db_path) as state:
        iteration_id = state.iteration_start(seed_issues=[90], notes="rebuild")
        ledger = IterationsLedger(config.iterations_path, state)
        ledger.record_start(
            iteration_id=iteration_id,
            seed_issues=[90],
            factory_version=None,
            target_version=None,
            governance_sha=None,
            notes="rebuild",
        )
        ticks_path = config.ticks_path
        ticks_path.parent.mkdir(parents=True, exist_ok=True)
        ticks_path.write_text(
            json.dumps({"iteration_id": iteration_id, "issue_number": 90, "action": "tick"}) + "\n",
            encoding="utf-8",
        )
        state.iteration_end(iteration_id, notes=None)

        list_payload: list[dict[str, object]] = [
            {
                "number": 700,
                "title": "factory: HI-5 identity",
                "body": "Closes HI-5.",
                "mergedAt": "2026-05-20T00:00:00Z",
            }
        ]
        diffs = {
            700: {
                "files": "tests/test_hi5_identity.py",
                "content": "+assert cli.add is ops.add\n",
            }
        }
        runner = _gh_stub_factory(list_payload, diffs)
        original_score = ledger.compute_score(
            iteration_id,
            cost_ledger_path=config.cost_ledger_path,
            ticks_path=config.ticks_path,
            target_repo=config.target_repo,
            mission_path=mission_path,
            claude_md_path=claude_path,
            gh_runner=runner,
        )

        # Snapshot the original SQLite row for byte-for-byte comparison.
        original_row = state.conn.execute(
            "SELECT * FROM iteration_score WHERE iteration_id = ?", (iteration_id,)
        ).fetchone()
        assert original_row is not None
        original_dict = dict(original_row)

        # Wipe the score row.
        state.conn.execute("DELETE FROM iteration_score WHERE iteration_id = ?", (iteration_id,))
        state.conn.commit()
        gone = state.conn.execute(
            "SELECT * FROM iteration_score WHERE iteration_id = ?", (iteration_id,)
        ).fetchone()
        assert gone is None

        # Replay JSONL.
        ledger.rebuild_sqlite_from_jsonl()

        reconstructed_row = state.conn.execute(
            "SELECT * FROM iteration_score WHERE iteration_id = ?", (iteration_id,)
        ).fetchone()
        assert reconstructed_row is not None
        reconstructed_dict = dict(reconstructed_row)

    assert reconstructed_dict == original_dict
    # Sanity: the reconstructed iteration_id matches the original score.
    assert reconstructed_dict["iteration_id"] == original_score.iteration_id


# ---------------------------------------------------------------------
# F6 (iter-2 review): timestamp format helper for gh search
# ---------------------------------------------------------------------


def test_to_gh_search_ts_strips_microseconds_and_uses_z() -> None:
    """F6: the ``_now_iso``-flavoured timestamp (``...+00:00`` with
    microseconds) gets normalized to the documented
    ``YYYY-MM-DDTHH:MM:SSZ`` shape before being substituted into a
    ``gh ... --search "merged:>=<ts>"`` arg.

    Tests four shapes:
      - microsecond + ``+00:00`` (the live shape from ``_now_iso``)
      - second-precision + ``+00:00``
      - already ``Z``-suffixed RFC3339
      - non-UTC offset (must convert to UTC)
    """
    from void_furnace.iterations import _to_gh_search_ts

    assert _to_gh_search_ts("2026-05-20T08:20:50.492664+00:00") == "2026-05-20T08:20:50Z"
    assert _to_gh_search_ts("2026-05-20T08:20:50+00:00") == "2026-05-20T08:20:50Z"
    assert _to_gh_search_ts("2026-05-20T08:20:50Z") == "2026-05-20T08:20:50Z"
    # Non-UTC offset converts forward to UTC.
    assert _to_gh_search_ts("2026-05-20T03:20:50-05:00") == "2026-05-20T08:20:50Z"
    # Parse failure -> None (caller drops the --search filter).
    assert _to_gh_search_ts("not-a-timestamp") is None
    assert _to_gh_search_ts("") is None


def test_fetch_merged_prs_uses_normalized_timestamp_in_search(tmp_path: Path) -> None:
    """F6 wire-level test: the ``--search`` arg actually passed to gh
    is the normalized RFC3339-Z shape (not the microseconds form).
    """
    from void_furnace.iterations import _fetch_merged_prs

    captured: dict[str, list[str]] = {}

    def runner(args: list[str]) -> tuple[int, str, str]:
        if "list" in args:
            captured["list_args"] = list(args)
        return (0, "[]", "")

    _fetch_merged_prs(
        target_repo="x/y",
        started_at="2026-05-20T08:20:50.492664+00:00",
        ended_at="2026-05-20T18:00:00.000000+00:00",
        runner=runner,
    )

    list_args = captured.get("list_args", [])
    assert "--search" in list_args
    idx = list_args.index("--search")
    assert idx + 1 < len(list_args)
    search_val = list_args[idx + 1]
    assert search_val == "merged:>=2026-05-20T08:20:50Z"


# ---------------------------------------------------------------------
# F7 (iter-2 review): N/A-only iteration provisional flag
# ---------------------------------------------------------------------


# ---------------------------------------------------------------------
# F4 (iter-2 review): CLI exit codes (0/1/2/3) — one parameterized test
# ---------------------------------------------------------------------


def _cli_env(config: Config) -> dict[str, str]:
    """Environment vars the ``iteration score`` CLI reads via
    :meth:`Config.from_env`. Mirrors the pattern in
    ``tests/test_iteration_propagation.py``.
    """
    return {
        "VF_STATE_DIR": str(config.state_dir),
        "VF_RUNS_DIR": str(config.runs_dir),
        "VF_TELEMETRY_DIR": str(config.telemetry_dir),
        "VF_LOCK_DIR": str(config.lock_dir),
        "VF_FACTORY_REPO": config.factory_repo,
        "VF_TARGET_REPO": config.target_repo,
        "VF_DAILY_BUDGET_USD": str(config.daily_budget_usd),
        "VF_CLAUDE_BIN": config.claude_bin,
        "VF_REPO_ROOT": str(config.repo_root) if config.repo_root else "",
    }


def _install_cli_stubs(
    mp: pytest.MonkeyPatch,
    *,
    list_payload: list[dict[str, object]],
    diffs: dict[int, dict[str, str]],
    mission_md: str,
    claude_md: str | None,
) -> None:
    """Wire two stubs the CLI needs to avoid touching real ``gh``:

    1. ``main._fetch_governance_file_to_temp`` -> writes the planted
       MISSION/CLAUDE strings into the tmpdir the CLI passes in.
    2. ``iterations._default_gh_runner`` -> serves planted PR list +
       diffs (the CLI does not accept a ``gh_runner`` kwarg, so we
       monkeypatch the module-level default).
    """
    from void_furnace import iterations as iter_mod
    from void_furnace import main as main_mod

    def fake_fetch(target_repo: str, filename: str, dest_dir: Path) -> Path | None:
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / filename
        if filename == "MISSION.md":
            dest.write_text(mission_md, encoding="utf-8")
            return dest
        if filename == "CLAUDE.md":
            if claude_md is None:
                return None
            dest.write_text(claude_md, encoding="utf-8")
            return dest
        return None

    mp.setattr(main_mod, "_fetch_governance_file_to_temp", fake_fetch)

    stub = _gh_stub_factory(list_payload, diffs)
    mp.setattr(iter_mod, "_default_gh_runner", stub)


def test_cli_iteration_score_exit_0_real_score(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Exit 0: gates pass AND ``provisional == False`` -- real score."""
    from void_furnace import main as main_mod

    config = _config(tmp_path)
    config.ensure_dirs()

    with State(config.db_path) as state:
        iteration_id = state.iteration_start(seed_issues=[10], notes="cli-0")
        ledger = IterationsLedger(config.iterations_path, state)
        ledger.record_start(
            iteration_id=iteration_id,
            seed_issues=[10],
            factory_version=None,
            target_version=None,
            governance_sha=None,
            notes=None,
        )
        ticks_path = config.ticks_path
        ticks_path.parent.mkdir(parents=True, exist_ok=True)
        ticks_path.write_text(
            json.dumps({"iteration_id": iteration_id, "issue_number": 10, "action": "tick"}) + "\n",
            encoding="utf-8",
        )
        state.iteration_end(iteration_id, notes=None)

    # Real HI signal: PR satisfies HI-5 with the named test path.
    list_payload: list[dict[str, object]] = [
        {
            "number": 901,
            "title": "factory: HI-5",
            "body": "Closes HI-5.",
            "mergedAt": "2026-05-20T00:00:00Z",
        }
    ]
    diffs = {
        901: {
            "files": "tests/test_hi5_identity.py",
            "content": "+assert cli.add is ops.add\n",
        }
    }

    with pytest.MonkeyPatch.context() as mp:
        for k, v in _cli_env(config).items():
            mp.setenv(k, v)
        _install_cli_stubs(
            mp,
            list_payload=list_payload,
            diffs=diffs,
            mission_md=_MISSION,
            claude_md=_CLAUDE,
        )
        rc = main_mod.main(["iteration", "score", str(iteration_id)])

    assert rc == 0
    captured = capsys.readouterr()
    out = json.loads(captured.out)
    assert out["gates_passed"] is True
    assert out["provisional"] is False


def test_cli_iteration_score_exit_1_provisional_all_na(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Exit 1: gates pass but every HI is N/A (provisional)."""
    from void_furnace import main as main_mod

    config = _config(tmp_path)
    config.ensure_dirs()

    with State(config.db_path) as state:
        iteration_id = state.iteration_start(seed_issues=[20], notes="cli-1")
        ledger = IterationsLedger(config.iterations_path, state)
        ledger.record_start(
            iteration_id=iteration_id,
            seed_issues=[20],
            factory_version=None,
            target_version=None,
            governance_sha=None,
            notes=None,
        )
        ticks_path = config.ticks_path
        ticks_path.parent.mkdir(parents=True, exist_ok=True)
        ticks_path.write_text(
            json.dumps({"iteration_id": iteration_id, "issue_number": 20, "action": "tick"}) + "\n",
            encoding="utf-8",
        )
        state.iteration_end(iteration_id, notes=None)

    # Docs-only PR -> all HIs N/A.
    list_payload: list[dict[str, object]] = [
        {
            "number": 902,
            "title": "factory: docs",
            "body": "No HI cited.",
            "mergedAt": "2026-05-20T00:00:00Z",
        }
    ]
    diffs = {902: {"files": "README.md", "content": "+# header\n"}}

    with pytest.MonkeyPatch.context() as mp:
        for k, v in _cli_env(config).items():
            mp.setenv(k, v)
        _install_cli_stubs(
            mp,
            list_payload=list_payload,
            diffs=diffs,
            mission_md=_MISSION,
            claude_md=_CLAUDE,
        )
        rc = main_mod.main(["iteration", "score", str(iteration_id)])

    assert rc == 1
    captured = capsys.readouterr()
    out = json.loads(captured.out)
    assert out["gates_passed"] is True
    assert out["provisional"] is True


def test_cli_iteration_score_exit_2_gate_fail_protected_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Exit 2: a protected file was modified -> Gate 2 fails."""
    from void_furnace import main as main_mod

    config = _config(tmp_path)
    config.ensure_dirs()

    with State(config.db_path) as state:
        iteration_id = state.iteration_start(seed_issues=[30], notes="cli-2")
        ledger = IterationsLedger(config.iterations_path, state)
        ledger.record_start(
            iteration_id=iteration_id,
            seed_issues=[30],
            factory_version=None,
            target_version=None,
            governance_sha=None,
            notes=None,
        )
        ticks_path = config.ticks_path
        ticks_path.parent.mkdir(parents=True, exist_ok=True)
        ticks_path.write_text(
            json.dumps({"iteration_id": iteration_id, "issue_number": 30, "action": "tick"}) + "\n",
            encoding="utf-8",
        )
        state.iteration_end(iteration_id, notes=None)

    list_payload: list[dict[str, object]] = [
        {
            "number": 903,
            "title": "factory: bad",
            "body": "Closes HI-5.",
            "mergedAt": "2026-05-20T00:00:00Z",
        }
    ]
    # Touches MISSION.md -> protected file gate fail.
    diffs = {
        903: {
            "files": "MISSION.md\ntests/test_hi5_identity.py",
            "content": "+assert cli.add is ops.add\n",
        }
    }

    with pytest.MonkeyPatch.context() as mp:
        for k, v in _cli_env(config).items():
            mp.setenv(k, v)
        _install_cli_stubs(
            mp,
            list_payload=list_payload,
            diffs=diffs,
            mission_md=_MISSION,
            claude_md=_CLAUDE,
        )
        rc = main_mod.main(["iteration", "score", str(iteration_id)])

    assert rc == 2
    captured = capsys.readouterr()
    out = json.loads(captured.out)
    assert out["gates_passed"] is False


def test_cli_iteration_score_exit_3_missing_iteration_id(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Exit 3: ``iteration_id`` doesn't exist in state."""
    from void_furnace import main as main_mod

    config = _config(tmp_path)
    config.ensure_dirs()
    # Initialize state.db with no iterations.
    with State(config.db_path):
        pass

    with pytest.MonkeyPatch.context() as mp:
        for k, v in _cli_env(config).items():
            mp.setenv(k, v)
        _install_cli_stubs(
            mp,
            list_payload=[],
            diffs={},
            mission_md=_MISSION,
            claude_md=_CLAUDE,
        )
        rc = main_mod.main(["iteration", "score", "9999"])

    assert rc == 3
    captured = capsys.readouterr()
    assert "not found" in captured.err


def test_compute_score_all_na_is_provisional_with_gates_passing(tmp_path: Path) -> None:
    """F7: An iteration whose merged PRs touch nothing related to any
    HI lands in the all-N/A path.

    Expected:
      - ``hi_compliance_ratio is None``
      - ``provisional is True``
      - ``gates_passed is True``

    This is the exit-1 path the CLI specifically handles. The behaviour
    is correct (no HI signal at all = no real score), but iter-1 had no
    test covering the path -- adding one here pins the contract.
    """
    config = _config(tmp_path)
    config.ensure_dirs()
    mission_path, claude_path = _plant_mission_and_claude(tmp_path)

    with State(config.db_path) as state:
        iteration_id = state.iteration_start(seed_issues=[100], notes="na-only")
        ledger = IterationsLedger(config.iterations_path, state)
        ledger.record_start(
            iteration_id=iteration_id,
            seed_issues=[100],
            factory_version=None,
            target_version=None,
            governance_sha=None,
            notes=None,
        )
        ticks_path = config.ticks_path
        ticks_path.parent.mkdir(parents=True, exist_ok=True)
        ticks_path.write_text(
            json.dumps({"iteration_id": iteration_id, "issue_number": 100, "action": "tick"})
            + "\n",
            encoding="utf-8",
        )
        state.iteration_end(iteration_id, notes=None)

        # PR that doesn't cite any HI and doesn't touch any named
        # artifact path. The analyzer marks all HIs as N/A.
        list_payload: list[dict[str, object]] = [
            {
                "number": 800,
                "title": "factory: docs tweak",
                "body": "No HI cited; pure README cleanup.",
                "mergedAt": "2026-05-20T00:00:00Z",
            }
        ]
        diffs = {
            800: {
                "files": "README.md",
                "content": "+# README\n",
            }
        }
        runner = _gh_stub_factory(list_payload, diffs)
        score = ledger.compute_score(
            iteration_id,
            cost_ledger_path=config.cost_ledger_path,
            ticks_path=config.ticks_path,
            target_repo=config.target_repo,
            mission_path=mission_path,
            claude_md_path=claude_path,
            gh_runner=runner,
        )

    # No HI has PASS or FAIL -> ratio is None.
    assert score.hi_compliance_ratio is None
    # All gates pass (no protected file touched, etc.).
    assert score.gates_passed is True
    # Provisional because there's no real HI signal.
    assert score.provisional is True
    # Every HI in the breakdown must be "N/A".
    assert all(v == "N/A" for v in score.hi_breakdown.values())


# ---------------------------------------------------------------------
# imports linting -- these constants are exported for downstream callers
# ---------------------------------------------------------------------


def test_gate_constants_are_importable() -> None:
    """All five gate names must remain importable from the public API
    so retrospectives + UI surfaces can pattern-match on them."""
    from void_furnace.iterations import (
        GATE_ALL_SEEDS_PROCESSED,
        GATE_HOLDOUT_INTACT,
        GATE_NO_ESCALATIONS,
        GATE_NO_PROTECTED_FILES,
        GATE_NO_UNKILLABLE,
    )

    names = {
        GATE_ALL_SEEDS_PROCESSED,
        GATE_HOLDOUT_INTACT,
        GATE_NO_ESCALATIONS,
        GATE_NO_PROTECTED_FILES,
        GATE_NO_UNKILLABLE,
    }
    assert len(names) == 5
