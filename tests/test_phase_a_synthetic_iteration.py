"""V2 Phase A Step 6: synthetic verification of the composed scoring pipeline.

This test exercises the full Day-1 (propagation) + Day-2 (compute_aggregates)
+ Day-3 (analyze_iteration + compute_score) pipeline against TWO planted
iterations on real-on-disk state.db + telemetry JSONLs, with only the
``gh`` runner stubbed (the external boundary).

Iteration A is the "known good" case: six PRs, six HIs, every named artifact
present + substring-evidence verified. Score must be non-provisional with
``hi_compliance_ratio == 1.0`` and zero gate failures.

Iteration B is the "known bad" case -- the HI-5 retro replay generalized to
six HIs. Five PRs cleanly satisfy their HIs; the sixth (HI-5) PR cites HI-5
in its body but adds an unrelated file. Score must be non-provisional with
``hi_compliance_ratio == pytest.approx(5/6)`` and ``hi_breakdown["HI-5"] ==
"FAIL"``.

The round-trip test snapshots the iteration_score SQLite row produced by
compute_score, deletes it, calls ``rebuild_sqlite_from_jsonl``, and asserts
the reconstructed row equals the snapshot byte-for-byte -- catching any
future regression where the JSONL replay loses the score event.

Plan §7 Step 6. Spec: ``documentation/plans/v2-phase-a.md``.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest

from void_furnace.config import Config
from void_furnace.iterations import IterationScore, IterationsLedger
from void_furnace.state import State

# ---------------------------------------------------------------------
# Fixtures: deterministic MISSION + CLAUDE plant for six HIs
# ---------------------------------------------------------------------

# Six HIs each with a "dedicated test" requirement. The parser's
# `_DEDICATED_OR_REGRESSION_TEST_RE` matches the phrase; the actual path is
# resolved via CLAUDE.md correlation (`_correlate_claude_path`). Without the
# CLAUDE.md lines below the analyzer would DROP these artifacts (the
# false-negative-preferable-to-false-positive trade-off documented in
# mission_artifacts.py).
_MISSION = (
    "# Mission\n\n"
    "## Hard invariants\n"
    "- HI-1: Module exposes an add operation. A dedicated test asserts "
    "`ops.add(1, 2) == 3`.\n"
    "- HI-2: Module exposes a subtract operation. A dedicated test asserts "
    "`ops.subtract(5, 2) == 3`.\n"
    "- HI-3: Module exposes a multiply operation. A dedicated test asserts "
    "`ops.multiply(3, 4) == 12`.\n"
    "- HI-4: Module exposes a divide operation. A dedicated test asserts "
    "`ops.divide(10, 2) == 5`.\n"
    "- HI-5: All math used by the CLI imports from ops. "
    "`cli.add is ops.add`. A dedicated test asserts these identity equalities.\n"
    "- HI-6: Module exposes a power operation. A dedicated test asserts "
    "`ops.power(2, 3) == 8`.\n"
)

_CLAUDE = (
    "# Coding instructions\n\n"
    "- `tests/test_hi1_addition.py` -- covers HI-1; addition only.\n"
    "- `tests/test_hi2_subtraction.py` -- covers HI-2; subtraction only.\n"
    "- `tests/test_hi3_multiplication.py` -- covers HI-3; multiplication only.\n"
    "- `tests/test_hi4_division.py` -- covers HI-4; division only.\n"
    "- `tests/test_hi5_identity.py` -- covers HI-5; identity assertions only.\n"
    "- `tests/test_hi6_power.py` -- covers HI-6; power only.\n"
)

# Per-HI plant data: (PR number, named-test path, substring-evidence content).
# The substring-evidence string MUST contain one of the backtick tokens from
# the HI's MISSION bullet so `_artifact_substring_evidence` returns True.
# E.g. HI-1's bullet has `ops.add(1, 2) == 3` and `ops.add`; the diff content
# below includes "ops.add" verbatim.
_HI_PLANT: dict[str, tuple[int, str, str]] = {
    "HI-1": (
        101,
        "tests/test_hi1_addition.py",
        "+def test_addition():\n+    assert ops.add(1, 2) == 3\n",
    ),
    "HI-2": (
        102,
        "tests/test_hi2_subtraction.py",
        "+def test_subtraction():\n+    assert ops.subtract(5, 2) == 3\n",
    ),
    "HI-3": (
        103,
        "tests/test_hi3_multiplication.py",
        "+def test_multiplication():\n+    assert ops.multiply(3, 4) == 12\n",
    ),
    "HI-4": (
        104,
        "tests/test_hi4_division.py",
        "+def test_division():\n+    assert ops.divide(10, 2) == 5\n",
    ),
    "HI-5": (
        105,
        "tests/test_hi5_identity.py",
        "+def test_identity():\n+    assert cli.add is ops.add\n",
    ),
    "HI-6": (
        106,
        "tests/test_hi6_power.py",
        "+def test_power():\n+    assert ops.power(2, 3) == 8\n",
    ),
}

_SEED_ISSUES = [1, 2, 3, 4, 5, 6]


# ---------------------------------------------------------------------
# Helpers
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


def _plant_mission(tmp_path: Path) -> tuple[Path, Path]:
    """Plant MISSION.md + CLAUDE.md and return their paths."""
    mission_path = tmp_path / "MISSION.md"
    mission_path.write_text(_MISSION, encoding="utf-8")
    claude_path = tmp_path / "CLAUDE.md"
    claude_path.write_text(_CLAUDE, encoding="utf-8")
    return mission_path, claude_path


def _make_pr(hi_label: str, *, ok: bool) -> tuple[dict[str, object], dict[str, str]]:
    """Build a planted PR list entry + its diff entry for ``hi_label``.

    When ``ok=True`` the PR's diff_files contains the named test path AND
    the diff_content carries the substring evidence (the analyzer's PASS
    branch). When ``ok=False`` the PR cites the HI label in its body but
    its diff adds an unrelated file with no substring evidence -- the
    HI-5 retro replay shape.
    """
    pr_num, named_path, evidence_content = _HI_PLANT[hi_label]
    body = f"Closes #{pr_num}. Targets {hi_label}."
    if ok:
        list_entry: dict[str, object] = {
            "number": pr_num,
            "title": f"factory: {hi_label}",
            "body": body,
            "mergedAt": "2026-05-20T00:00:00Z",
        }
        diff_entry = {"files": named_path, "content": evidence_content}
    else:
        # Bad PR: cites HI-5 in body but adds an unrelated, irrelevant file.
        list_entry = {
            "number": pr_num,
            "title": f"factory: {hi_label} (misnamed)",
            "body": body,
            "mergedAt": "2026-05-20T00:00:00Z",
        }
        diff_entry = {
            "files": "src/void_furnace_calc/unrelated_module.py",
            "content": "+# nothing to see here\n+def helper(): return None\n",
        }
    return list_entry, diff_entry


def _gh_stub_factory(
    list_payload: list[dict[str, object]],
    diffs: dict[int, dict[str, str]],
) -> Callable[[list[str]], tuple[int, str, str]]:
    """Build a gh runner stub. Mirrors ``tests/test_iteration_score.py``."""

    def runner(args: list[str]) -> tuple[int, str, str]:
        if "issue" in args and "list" in args:
            # No factory:needs-human issues -- Gate 3 must pass.
            return (0, "[]", "")
        if "list" in args:
            return (0, json.dumps(list_payload), "")
        if "diff" in args:
            pr_idx = args.index("diff") + 1
            number = int(args[pr_idx])
            entry = diffs.get(number, {"files": "", "content": ""})
            if "--name-only" in args:
                return (0, entry["files"], "")
            return (0, entry["content"], "")
        return (0, "", "")

    return runner


def _plant_telemetry(
    config: Config,
    iteration_id: int,
    *,
    seed_issues: list[int],
) -> None:
    """Plant cost_ledger.jsonl + ticks.jsonl rows for ``iteration_id``.

    - ticks.jsonl: one ``action=tick`` row per seed issue so
      ``issues_processed == len(seed_issues)`` -> Gate 5 passes.
    - cost_ledger.jsonl: one zero-cost row per role per seed (purely so
      ``runs_*`` diagnostics surface a non-zero number; not required for
      gate evaluation but mirrors a real iteration's telemetry shape).
    No ``decision="subprocess-unkillable"`` -> Gate 4 passes.
    """
    ticks_path = config.ticks_path
    ticks_path.parent.mkdir(parents=True, exist_ok=True)
    with ticks_path.open("w", encoding="utf-8") as f:
        for issue_number in seed_issues:
            f.write(
                json.dumps(
                    {
                        "iteration_id": iteration_id,
                        "issue_number": issue_number,
                        "action": "tick",
                        "decision": "ok",
                    }
                )
                + "\n"
            )

    cost_path = config.cost_ledger_path
    cost_path.parent.mkdir(parents=True, exist_ok=True)
    with cost_path.open("w", encoding="utf-8") as f:
        for issue_number in seed_issues:
            for role in ("triage", "coder", "validator"):
                f.write(
                    json.dumps(
                        {
                            "iteration_id": iteration_id,
                            "issue_number": issue_number,
                            "role": role,
                            "usd_signal": 0.0,
                            "input_tokens": 0,
                            "output_tokens": 0,
                            "cache_read_tokens": 0,
                        }
                    )
                    + "\n"
                )


# ---------------------------------------------------------------------
# Iteration A: all six HIs cleanly satisfied -> ratio 1.0, gates pass
# ---------------------------------------------------------------------


def test_iteration_A_all_six_his_pass(tmp_path: Path) -> None:
    """Synthetic Iteration A: six PRs each fully satisfy their HI.

    Asserts the composed Day-1+Day-2+Day-3 pipeline produces the
    expected non-provisional all-PASS score, exercising the full
    happy-path for HI compliance scoring at the iteration level.
    """
    config = _config(tmp_path)
    config.ensure_dirs()
    mission_path, claude_path = _plant_mission(tmp_path)

    with State(config.db_path) as state:
        iteration_id = state.iteration_start(
            seed_issues=_SEED_ISSUES,
            notes="iter-A",
            governance_sha="aaaa11112222",
        )
        ledger = IterationsLedger(config.iterations_path, state)
        ledger.record_start(
            iteration_id=iteration_id,
            seed_issues=_SEED_ISSUES,
            factory_version=None,
            target_version=None,
            governance_sha="aaaa11112222",
            notes="iter-A",
        )
        _plant_telemetry(config, iteration_id, seed_issues=_SEED_ISSUES)
        state.iteration_end(iteration_id, notes=None)

        # Six PRs, all OK.
        list_payload: list[dict[str, object]] = []
        diffs: dict[int, dict[str, str]] = {}
        for hi_label in ("HI-1", "HI-2", "HI-3", "HI-4", "HI-5", "HI-6"):
            list_entry, diff_entry = _make_pr(hi_label, ok=True)
            list_payload.append(list_entry)
            diffs[int(list_entry["number"])] = diff_entry  # type: ignore[arg-type]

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
    # Every HI present + substring-evidence verified -> PASS.
    for hi_label in ("HI-1", "HI-2", "HI-3", "HI-4", "HI-5", "HI-6"):
        assert score.hi_breakdown.get(hi_label) == "PASS", (
            f"{hi_label} expected PASS, got {score.hi_breakdown.get(hi_label)!r}"
        )
    assert score.hi_compliance_ratio == 1.0
    assert score.gates_passed is True
    assert len(score.gate_failures) == 0
    assert score.provisional is False
    # Diagnostics sanity: aggregates flowed through.
    assert score.diagnostics["seed_issues_count"] == 6
    assert score.diagnostics["issues_processed"] == 6


# ---------------------------------------------------------------------
# Iteration B: HI-5 retro replay -- five PASS, one FAIL
# ---------------------------------------------------------------------


def test_iteration_B_hi5_retro_replay(tmp_path: Path) -> None:
    """Synthetic Iteration B: PR-105 cites HI-5 but adds an unrelated file.

    This is the canonical bug-shape from the I3 §1.2 / 2026-05-13 retro:
    a PR that targets HI-5 in its body but never adds the named test file
    the MISSION requires. The other five HIs are cleanly satisfied so
    we get the expected 5/6 ratio with HI-5 = FAIL and the rest PASS.
    """
    config = _config(tmp_path)
    config.ensure_dirs()
    mission_path, claude_path = _plant_mission(tmp_path)

    with State(config.db_path) as state:
        iteration_id = state.iteration_start(
            seed_issues=_SEED_ISSUES,
            notes="iter-B",
            governance_sha="bbbb22223333",
        )
        ledger = IterationsLedger(config.iterations_path, state)
        ledger.record_start(
            iteration_id=iteration_id,
            seed_issues=_SEED_ISSUES,
            factory_version=None,
            target_version=None,
            governance_sha="bbbb22223333",
            notes="iter-B",
        )
        _plant_telemetry(config, iteration_id, seed_issues=_SEED_ISSUES)
        state.iteration_end(iteration_id, notes=None)

        # HI-5 is the malformed PR; the rest are OK.
        list_payload: list[dict[str, object]] = []
        diffs: dict[int, dict[str, str]] = {}
        for hi_label in ("HI-1", "HI-2", "HI-3", "HI-4", "HI-5", "HI-6"):
            ok = hi_label != "HI-5"
            list_entry, diff_entry = _make_pr(hi_label, ok=ok)
            list_payload.append(list_entry)
            diffs[int(list_entry["number"])] = diff_entry  # type: ignore[arg-type]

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

    # HI-5 PR cites HI-5 (targeted) but the named test isn't present -> FAIL.
    assert score.hi_breakdown["HI-5"] == "FAIL"
    # The other five HIs each have their own OK PR -> PASS.
    for hi_label in ("HI-1", "HI-2", "HI-3", "HI-4", "HI-6"):
        assert score.hi_breakdown.get(hi_label) == "PASS", (
            f"{hi_label} expected PASS, got {score.hi_breakdown.get(hi_label)!r}"
        )
    # 5 PASS, 1 FAIL -> 5/6.
    assert score.hi_compliance_ratio == pytest.approx(5 / 6)
    # Gates still all green -- this is the "HI signal disagrees with
    # gate signal" case I3 §3 calls out.
    assert score.gates_passed is True
    assert len(score.gate_failures) == 0
    # Has HI signal (FAIL counts) -> not provisional.
    assert score.provisional is False


# ---------------------------------------------------------------------
# JSONL -> SQLite round-trip: drop iteration_score row + rebuild
# ---------------------------------------------------------------------


def test_jsonl_to_sqlite_roundtrip(tmp_path: Path) -> None:
    """Iteration A's score is dropped from SQLite and rebuilt from JSONL.

    The reconstructed row must equal the original byte-for-byte. This
    catches the F3 (iter-2 review) regression class where the replay
    loop ignores ``iteration.score`` events and a wipe silently loses
    the score.
    """
    config = _config(tmp_path)
    config.ensure_dirs()
    mission_path, claude_path = _plant_mission(tmp_path)

    with State(config.db_path) as state:
        iteration_id = state.iteration_start(
            seed_issues=_SEED_ISSUES,
            notes="iter-A-roundtrip",
            governance_sha="cccc33334444",
        )
        ledger = IterationsLedger(config.iterations_path, state)
        ledger.record_start(
            iteration_id=iteration_id,
            seed_issues=_SEED_ISSUES,
            factory_version=None,
            target_version=None,
            governance_sha="cccc33334444",
            notes="iter-A-roundtrip",
        )
        _plant_telemetry(config, iteration_id, seed_issues=_SEED_ISSUES)
        state.iteration_end(iteration_id, notes=None)

        list_payload: list[dict[str, object]] = []
        diffs: dict[int, dict[str, str]] = {}
        for hi_label in ("HI-1", "HI-2", "HI-3", "HI-4", "HI-5", "HI-6"):
            list_entry, diff_entry = _make_pr(hi_label, ok=True)
            list_payload.append(list_entry)
            diffs[int(list_entry["number"])] = diff_entry  # type: ignore[arg-type]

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

        # Snapshot the original SQLite row as a plain dict.
        original_row = state.conn.execute(
            "SELECT * FROM iteration_score WHERE iteration_id = ?",
            (iteration_id,),
        ).fetchone()
        assert original_row is not None
        original_dict = dict(original_row)

        # Sanity: the JSONL ledger carries exactly one iteration.score row.
        ledger_rows = [
            json.loads(line)
            for line in config.iterations_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        score_events = [r for r in ledger_rows if r.get("event") == "iteration.score"]
        assert len(score_events) == 1
        assert score_events[0]["iteration_id"] == iteration_id

        # DELETE the SQLite row.
        state.conn.execute(
            "DELETE FROM iteration_score WHERE iteration_id = ?",
            (iteration_id,),
        )
        state.conn.commit()
        gone = state.conn.execute(
            "SELECT * FROM iteration_score WHERE iteration_id = ?",
            (iteration_id,),
        ).fetchone()
        assert gone is None

        # Replay the JSONL -> SQLite.
        ledger.rebuild_sqlite_from_jsonl()

        reconstructed_row = state.conn.execute(
            "SELECT * FROM iteration_score WHERE iteration_id = ?",
            (iteration_id,),
        ).fetchone()
        assert reconstructed_row is not None
        reconstructed_dict = dict(reconstructed_row)

    # Byte-for-byte equality across every column the SQLite schema carries.
    assert reconstructed_dict == original_dict
    # Sanity: the iteration_id still matches what compute_score returned.
    assert reconstructed_dict["iteration_id"] == score.iteration_id
