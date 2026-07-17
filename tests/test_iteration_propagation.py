"""V2 Phase A Step 1: iteration_id propagation integration test.

Verifies the end-to-end producer-consumer chain documented in
[documentation/plans/v2-phase-A-scoring.md](../documentation/plans/v2-phase-A-scoring.md)
§7 Step 1 "Done when":

  - Open one iteration via ``State.iteration_start`` (no CLI subprocess
    — direct API call avoids gh/git dependencies).
  - Fire one ``orchestrator.tick()`` with a workflow stub that uses
    the REAL ``CostLedger`` + REAL ``run_dir`` (no mocks on the
    writers under test — KDD-13 integration through the production
    caller).
  - Assert ``iteration_id`` lands on all three telemetry surfaces:
      (a) ``cost_ledger.jsonl`` row
      (b) ``ticks.jsonl`` row
      (c) ``runs/<run_id>/meta.json``

The orchestrator's own ``_dispatch_workflow`` is monkeypatched with a
thin shim that exercises ``run_dir.init`` + ``cost_ledger.record`` --
mirroring the production triage/coder/validator pattern -- so the
test asserts the SEAM between tick() and those writers rather than
re-testing any single workflow's full body.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from void_furnace import orchestrator
from void_furnace import run_dir as run_dir_module
from void_furnace.config import Config
from void_furnace.cost import CostLedger
from void_furnace.orchestrator import Action, tick
from void_furnace.state import State


def _config(tmp_path: Path) -> Config:
    """Local helper mirroring tests/test_orchestrator.py::_config."""
    return Config(
        state_dir=tmp_path / "state",
        runs_dir=tmp_path / "runs",
        telemetry_dir=tmp_path / "telemetry",
        lock_dir=tmp_path / "lock",
        factory_repo="factory/repo",
        target_repo="target/repo",
        daily_budget_usd=10.0,
        claude_bin="/usr/bin/false",
    )


class _FakeGh:
    """Minimal gh stub: returns a single triaging issue so the
    orchestrator picks the `triage` action and dispatch fires."""

    def __init__(self, issue_number: int) -> None:
        self._issue_number = issue_number
        self.label_ops: list[tuple[str, str, int, str]] = []
        self.comments: list[tuple[str, int, str]] = []

    def list_issues_by_label(self, repo: str, label: str) -> list[dict[str, Any]]:
        if label == "factory:triaging":
            return [{"number": self._issue_number, "labels": []}]
        return []

    def get_pr_for_issue(self, repo: str, issue_number: int) -> dict[str, Any] | None:
        return None

    def add_label(self, repo: str, issue_number: int, label: str) -> None:
        self.label_ops.append(("add", repo, issue_number, label))

    def remove_label(self, repo: str, issue_number: int, label: str) -> None:
        self.label_ops.append(("remove", repo, issue_number, label))

    def comment(self, repo: str, issue_number: int, body: str) -> None:
        self.comments.append((repo, issue_number, body))

    def get_issue(self, repo: str, number: int) -> dict[str, Any]:
        return {"number": number, "labels": []}

    def _gh_json(self, args: list[str]) -> Any:
        return None


def test_iteration_id_propagates_through_one_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One mocked tick on an open iteration -> iteration_id appears in
    cost_ledger.jsonl, ticks.jsonl, and runs/<run_id>/meta.json.

    Mocks ONLY ``_dispatch_workflow`` (the boundary at which the real
    workflows would shell out to claude). The cost_ledger + run_dir
    writers under test are real -- KDD-13 integration through the
    production caller.
    """
    config = _config(tmp_path)
    config.ensure_dirs()

    issue_number = 91

    # 1. Open an iteration. This is what `void_furnace iteration start`
    #    does; we bypass the CLI to keep the test free of gh deps.
    with State(config.db_path) as state:
        iteration_id = state.iteration_start(
            seed_issues=[issue_number, 92], notes="phase-A-step-1-test"
        )

    # 2. Replace the dispatch with a shim that calls the REAL writers
    #    the way production triage/coder/validator do. iteration_id
    #    comes in as a kwarg from the orchestrator -- we pipe it
    #    straight through to BOTH writers under test.
    def _real_writers_dispatch(
        action: Action,
        cfg: Config,
        state: State,
        gh: Any,
        cost_ledger: CostLedger,
        run_id: str,
        iteration_id: int | None = None,
    ) -> None:
        assert action.issue_number is not None
        run_dir_module.init(
            runs_dir=cfg.runs_dir,
            run_id=run_id,
            issue_number=action.issue_number,
            role=action.kind,
            iteration_id=iteration_id,
        )
        cost_ledger.record(
            role=action.kind,
            run_id=run_id,
            usage={"input_tokens": 5, "output_tokens": 7, "cache_read_tokens": 0},
            iteration_id=iteration_id,
        )

    monkeypatch.setattr(orchestrator, "_dispatch_workflow", _real_writers_dispatch)

    gh = _FakeGh(issue_number=issue_number)
    rc = tick(config, gh=gh)
    assert rc == 0

    # 3a. cost_ledger.jsonl row carries iteration_id.
    ledger_rows = [
        json.loads(line)
        for line in config.cost_ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert ledger_rows, "cost ledger should have at least one row"
    cost_iters = [r.get("iteration_id") for r in ledger_rows]
    assert iteration_id in cost_iters, (
        f"expected iteration_id={iteration_id} in cost_ledger; got rows={ledger_rows}"
    )

    # 3b. ticks.jsonl row carries iteration_id.
    tick_rows = [
        json.loads(line)
        for line in config.ticks_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert tick_rows, "ticks.jsonl should have at least one row"
    # The decisive row is the dispatched one; "dispatched" is what
    # the orchestrator writes on the success path.
    dispatched = [r for r in tick_rows if r.get("decision") == "dispatched"]
    assert dispatched, f"expected a dispatched tick row; got {tick_rows}"
    assert dispatched[-1].get("iteration_id") == iteration_id

    # 3c. runs/<run_id>/meta.json carries iteration_id.
    run_ids_seen = [r.get("run_id") for r in ledger_rows if isinstance(r.get("run_id"), str)]
    assert run_ids_seen, "expected at least one run_id on a ledger row"
    run_id = run_ids_seen[-1]
    meta = json.loads((config.runs_dir / run_id / "meta.json").read_text(encoding="utf-8"))
    assert meta["iteration_id"] == iteration_id


def test_iteration_id_absent_when_no_open_iteration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Steady-state: no iteration open -> iteration_id is OMITTED from
    cost rows + ticks rows (consumer convention) and meta.json's
    iteration_id field is None.

    This is the V1 backward-compat path: pre-Phase-A telemetry rows
    have no `iteration_id` field; the orchestrator + writers must
    silently match that shape when no iteration is open.
    """
    config = _config(tmp_path)
    config.ensure_dirs()

    issue_number = 87

    def _real_writers_dispatch(
        action: Action,
        cfg: Config,
        state: State,
        gh: Any,
        cost_ledger: CostLedger,
        run_id: str,
        iteration_id: int | None = None,
    ) -> None:
        assert action.issue_number is not None
        run_dir_module.init(
            runs_dir=cfg.runs_dir,
            run_id=run_id,
            issue_number=action.issue_number,
            role=action.kind,
            iteration_id=iteration_id,
        )
        cost_ledger.record(
            role=action.kind,
            run_id=run_id,
            usage={"input_tokens": 1, "output_tokens": 2, "cache_read_tokens": 0},
            iteration_id=iteration_id,
        )

    monkeypatch.setattr(orchestrator, "_dispatch_workflow", _real_writers_dispatch)

    gh = _FakeGh(issue_number=issue_number)
    rc = tick(config, gh=gh)
    assert rc == 0

    # cost_ledger row: iteration_id field absent.
    ledger_rows = [
        json.loads(line)
        for line in config.cost_ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert ledger_rows
    assert all("iteration_id" not in r for r in ledger_rows), (
        f"expected iteration_id absent; got {ledger_rows}"
    )

    # ticks row: iteration_id field absent.
    tick_rows = [
        json.loads(line)
        for line in config.ticks_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert tick_rows
    assert all("iteration_id" not in r for r in tick_rows), (
        f"expected iteration_id absent on ticks; got {tick_rows}"
    )

    # meta.json: iteration_id is None (key present, value None).
    run_ids_seen = [r.get("run_id") for r in ledger_rows if isinstance(r.get("run_id"), str)]
    assert run_ids_seen
    run_id = run_ids_seen[-1]
    meta = json.loads((config.runs_dir / run_id / "meta.json").read_text(encoding="utf-8"))
    assert meta["iteration_id"] is None


def test_iteration_current_returns_most_recent_open(tmp_path: Path) -> None:
    """`State.iteration_current()` returns the open iteration (highest
    iteration_id with ended_at IS NULL), or None when no open iteration.
    """
    db = tmp_path / "state.db"
    with State(db) as s:
        assert s.iteration_current() is None
        i1 = s.iteration_start([1, 2], notes=None)
        cur = s.iteration_current()
        assert cur is not None
        assert cur["iteration_id"] == i1
        assert cur["seed_issues"] == [1, 2]
        assert cur["ended_at"] is None

        # Start a second iteration; current() returns the newer one.
        i2 = s.iteration_start([3], notes="second")
        cur = s.iteration_current()
        assert cur is not None
        assert cur["iteration_id"] == i2

        # End i2 -> current() falls back to i1.
        s.iteration_end(i2, notes=None)
        cur = s.iteration_current()
        assert cur is not None
        assert cur["iteration_id"] == i1

        # End i1 -> None again.
        s.iteration_end(i1, notes=None)
        assert s.iteration_current() is None


def test_iteration_aggregate_cli_computes_day1_aggregates(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`void_furnace iteration aggregate <id>` reads existing telemetry
    and prints the Day-1 aggregates JSON shape on stdout. Exit 0 on
    success."""
    from void_furnace import main as main_module

    config = _config(tmp_path)
    config.ensure_dirs()

    with State(config.db_path) as state:
        iteration_id = state.iteration_start(seed_issues=[10, 11], notes=None)

    # Plant 2 cost-ledger rows + 2 tick rows tagged with iteration_id,
    # plus one row tagged with a DIFFERENT iteration_id that must be
    # filtered out.
    ledger = CostLedger(config.cost_ledger_path, config.runs_dir, config.daily_budget_usd)
    ledger.record(
        "triage",
        "rA",
        {"input_tokens": 100, "output_tokens": 50, "cache_read_tokens": 10},
        iteration_id=iteration_id,
    )
    ledger.record(
        "coder",
        "rB",
        {"input_tokens": 200, "output_tokens": 80, "cache_read_tokens": 20},
        iteration_id=iteration_id,
    )
    ledger.record(
        "triage",
        "rC",
        {"input_tokens": 999, "output_tokens": 999, "cache_read_tokens": 999},
        iteration_id=iteration_id + 1,  # different iteration -> filtered out
    )

    # Plant tick rows manually (the orchestrator helper is private).
    config.ticks_path.parent.mkdir(parents=True, exist_ok=True)
    tick_rows = [
        {
            "ts": "2026-05-19T00:00:00+00:00",
            "action": "triage",
            "decision": "dispatched",
            "duration_ms": 50,
            "issue_number": 10,
            "run_id": "rA",
            "iteration_id": iteration_id,
        },
        {
            "ts": "2026-05-19T00:01:00+00:00",
            "action": "noop",
            "decision": "no-eligible-issues",
            "duration_ms": 5,
            "iteration_id": iteration_id,
        },
        {
            "ts": "2026-05-19T00:02:00+00:00",
            "action": "triage",
            "decision": "dispatched",
            "duration_ms": 50,
            "issue_number": 999,
            "iteration_id": iteration_id + 1,  # different iter -> filtered
        },
    ]
    with config.ticks_path.open("w", encoding="utf-8") as f:
        for r in tick_rows:
            f.write(json.dumps(r) + "\n")

    monkeypatch_env = {
        "VF_STATE_DIR": str(config.state_dir),
        "VF_RUNS_DIR": str(config.runs_dir),
        "VF_TELEMETRY_DIR": str(config.telemetry_dir),
        "VF_LOCK_DIR": str(config.lock_dir),
        "VF_FACTORY_REPO": config.factory_repo,
        "VF_TARGET_REPO": config.target_repo,
        "VF_DAILY_BUDGET_USD": str(config.daily_budget_usd),
        "VF_CLAUDE_BIN": config.claude_bin,
    }
    with pytest.MonkeyPatch.context() as mp:
        for k, v in monkeypatch_env.items():
            mp.setenv(k, v)
        rc = main_module.main(["iteration", "aggregate", str(iteration_id)])

    assert rc == 0
    captured = capsys.readouterr()
    out = json.loads(captured.out)
    assert out["iteration_id"] == iteration_id
    # Two ledger rows belong to this iteration; the third is filtered.
    assert out["runs_triage"] == 1
    assert out["runs_coder"] == 1
    assert out["total_input_tokens"] == 300  # 100 + 200
    assert out["total_output_tokens"] == 130  # 50 + 80
    assert out["total_cache_read_tokens"] == 30  # 10 + 20
    # Two tick rows in window: one dispatched + one noop.
    assert out["tick_count"] == 2
    assert out["noop_tick_count"] == 1
    # One distinct issue_number in the in-window tick rows.
    assert out["issues_processed"] == 1
    # Day-1 placeholder fields.
    assert out["prs_merged"] == 0
    assert out["prs_opened"] == 0
    assert out["escalations_needs_human"] == 0


def test_iteration_aggregate_sources_coder_retries_from_fix_attempts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """F1 regression: ``coder_fix_retries_consumed`` MUST be sourced
    from the ``fix_attempts`` table (where the coder workflow writes
    via ``state.increment_fix_attempts``), NOT from ``role_attempts``
    (which is written only by triage + validator). The old iter-1
    implementation iterated ``role_attempts WHERE role == 'coder'``
    and consequently always reported ``0`` because no such row exists.

    Also pins ``role_attempt_dlq_hits`` semantics: distinct
    ``(issue_number, role)`` pairs whose count has reached the
    recovery-sweep DLQ threshold (>= 2). One row at count=2 -> 1 hit;
    one row at count=1 -> 0 hits.
    """
    from void_furnace import main as main_module

    config = _config(tmp_path)
    config.ensure_dirs()

    with State(config.db_path) as state:
        iteration_id = state.iteration_start(seed_issues=[10], notes=None)
        # Two coder fix_attempts rows: issue 10 (count=3), issue 11
        # (count=1). Total = 4.
        state.increment_fix_attempts(10, last_pr_number=None)
        state.increment_fix_attempts(10, last_pr_number=None)
        state.increment_fix_attempts(10, last_pr_number=None)
        state.increment_fix_attempts(11, last_pr_number=None)
        # Two role_attempts rows: (10, triage) count=2 (DLQ-eligible),
        # (11, validator) count=1 (NOT DLQ). Expect dlq_hits == 1.
        state.increment_role_attempts(10, "triage")
        state.increment_role_attempts(10, "triage")
        state.increment_role_attempts(11, "validator")
        # Bonus row to verify role!='coder' role_attempts rows do NOT
        # leak into coder_fix_retries_consumed (the iter-1 bug shape).
        state.increment_role_attempts(99, "triage")
        state.increment_role_attempts(99, "triage")

    monkeypatch_env = {
        "VF_STATE_DIR": str(config.state_dir),
        "VF_RUNS_DIR": str(config.runs_dir),
        "VF_TELEMETRY_DIR": str(config.telemetry_dir),
        "VF_LOCK_DIR": str(config.lock_dir),
        "VF_FACTORY_REPO": config.factory_repo,
        "VF_TARGET_REPO": config.target_repo,
        "VF_DAILY_BUDGET_USD": str(config.daily_budget_usd),
        "VF_CLAUDE_BIN": config.claude_bin,
    }
    with pytest.MonkeyPatch.context() as mp:
        for k, v in monkeypatch_env.items():
            mp.setenv(k, v)
        rc = main_module.main(["iteration", "aggregate", str(iteration_id)])

    assert rc == 0
    captured = capsys.readouterr()
    out = json.loads(captured.out)
    # F1 fix: sourced from fix_attempts -> 3 (issue 10) + 1 (issue 11) = 4.
    assert out["coder_fix_retries_consumed"] == 4, (
        f"expected fix_attempts sum=4; got {out['coder_fix_retries_consumed']}. "
        "If this is 0 the old role_attempts-based implementation regressed."
    )
    # role_attempt_dlq_hits: (10, triage) count=2 + (99, triage) count=2
    # are both DLQ-eligible -> 2. (11, validator) count=1 -> NOT DLQ.
    assert out["role_attempt_dlq_hits"] == 2


def test_iteration_aggregate_ignores_pre_phase_a_rows(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Real-substrate backward-compat: ``cost_ledger.jsonl`` and
    ``ticks.jsonl`` already contain rows from V1 / Phase 1.x that have
    NO ``iteration_id`` field at all. ``_compute_day1_aggregates`` MUST
    silently skip those rows (NOT crash on KeyError, NOT count them as
    iteration=0 or some other accidental value).
    """
    from void_furnace import main as main_module

    config = _config(tmp_path)
    config.ensure_dirs()

    with State(config.db_path) as state:
        iteration_id = state.iteration_start(seed_issues=[10], notes=None)

    # Plant THREE rows:
    #   1. tagged with `iteration_id` (in-window)
    #   2. tagged with a different iteration_id (filtered)
    #   3. NO iteration_id field at all (pre-Phase-A; must be skipped
    #      without crashing)
    ledger = CostLedger(config.cost_ledger_path, config.runs_dir, config.daily_budget_usd)
    ledger.record(
        "triage",
        "rIn",
        {"input_tokens": 100, "output_tokens": 50, "cache_read_tokens": 10},
        iteration_id=iteration_id,
    )
    ledger.record(
        "triage",
        "rOther",
        {"input_tokens": 999, "output_tokens": 999, "cache_read_tokens": 999},
        iteration_id=iteration_id + 1,
    )
    # Pre-Phase-A: omitting `iteration_id` -- cost.py drops the key.
    ledger.record(
        "coder",
        "rLegacy",
        {"input_tokens": 555, "output_tokens": 333, "cache_read_tokens": 111},
    )

    # Sanity: confirm the legacy row really has no iteration_id field.
    legacy_rows = [
        json.loads(line)
        for line in config.cost_ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert any("iteration_id" not in r and r.get("run_id") == "rLegacy" for r in legacy_rows), (
        "fixture must include a pre-Phase-A row with no iteration_id"
    )

    # Same for ticks: in-window + other-iter + pre-Phase-A.
    config.ticks_path.parent.mkdir(parents=True, exist_ok=True)
    tick_rows = [
        {
            "ts": "2026-05-19T00:00:00+00:00",
            "action": "triage",
            "decision": "dispatched",
            "duration_ms": 50,
            "issue_number": 10,
            "run_id": "rIn",
            "iteration_id": iteration_id,
        },
        {
            "ts": "2026-05-19T00:01:00+00:00",
            "action": "triage",
            "decision": "dispatched",
            "duration_ms": 50,
            "issue_number": 999,
            "iteration_id": iteration_id + 1,
        },
        # Pre-Phase-A row: NO iteration_id key.
        {
            "ts": "2026-05-19T00:02:00+00:00",
            "action": "coder",
            "decision": "dispatched",
            "duration_ms": 50,
            "issue_number": 555,
            "run_id": "rLegacy",
        },
    ]
    with config.ticks_path.open("w", encoding="utf-8") as f:
        for r in tick_rows:
            f.write(json.dumps(r) + "\n")

    monkeypatch_env = {
        "VF_STATE_DIR": str(config.state_dir),
        "VF_RUNS_DIR": str(config.runs_dir),
        "VF_TELEMETRY_DIR": str(config.telemetry_dir),
        "VF_LOCK_DIR": str(config.lock_dir),
        "VF_FACTORY_REPO": config.factory_repo,
        "VF_TARGET_REPO": config.target_repo,
        "VF_DAILY_BUDGET_USD": str(config.daily_budget_usd),
        "VF_CLAUDE_BIN": config.claude_bin,
    }
    with pytest.MonkeyPatch.context() as mp:
        for k, v in monkeypatch_env.items():
            mp.setenv(k, v)
        rc = main_module.main(["iteration", "aggregate", str(iteration_id)])

    assert rc == 0, "must not crash on pre-Phase-A rows missing iteration_id"
    captured = capsys.readouterr()
    out = json.loads(captured.out)

    # Only the in-window row should count -- legacy row's 555/333/111
    # tokens MUST NOT bleed in; other-iter row's 999s MUST NOT either.
    assert out["iteration_id"] == iteration_id
    assert out["runs_triage"] == 1
    assert out["runs_coder"] == 0
    assert out["total_input_tokens"] == 100
    assert out["total_output_tokens"] == 50
    assert out["total_cache_read_tokens"] == 10
    # One tick row in-window: dispatched. The legacy + other-iter rows
    # must be skipped, NOT crash on missing key.
    assert out["tick_count"] == 1
    assert out["noop_tick_count"] == 0
    assert out["issues_processed"] == 1


def test_iteration_aggregate_cli_missing_id_returns_nonzero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Aggregate on a non-existent iteration_id -> exit code 2 + stderr
    message; no JSON on stdout."""
    from void_furnace import main as main_module

    config = _config(tmp_path)
    config.ensure_dirs()
    # Initialize state.db with no iterations.
    with State(config.db_path):
        pass

    monkeypatch_env = {
        "VF_STATE_DIR": str(config.state_dir),
        "VF_RUNS_DIR": str(config.runs_dir),
        "VF_TELEMETRY_DIR": str(config.telemetry_dir),
        "VF_LOCK_DIR": str(config.lock_dir),
        "VF_FACTORY_REPO": config.factory_repo,
        "VF_TARGET_REPO": config.target_repo,
        "VF_DAILY_BUDGET_USD": str(config.daily_budget_usd),
        "VF_CLAUDE_BIN": config.claude_bin,
    }
    with pytest.MonkeyPatch.context() as mp:
        for k, v in monkeypatch_env.items():
            mp.setenv(k, v)
        rc = main_module.main(["iteration", "aggregate", "9999"])

    assert rc == 2
    captured = capsys.readouterr()
    assert "not found" in captured.err


def test_iteration_current_cli_prints_open_iteration(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`iteration current` prints {iteration_id, started_at,
    seed_issues} JSON when an open iteration exists; exit 0."""
    from void_furnace import main as main_module

    config = _config(tmp_path)
    config.ensure_dirs()
    with State(config.db_path) as state:
        iteration_id = state.iteration_start(seed_issues=[44, 55], notes="open")

    monkeypatch_env = {
        "VF_STATE_DIR": str(config.state_dir),
        "VF_RUNS_DIR": str(config.runs_dir),
        "VF_TELEMETRY_DIR": str(config.telemetry_dir),
        "VF_LOCK_DIR": str(config.lock_dir),
        "VF_FACTORY_REPO": config.factory_repo,
        "VF_TARGET_REPO": config.target_repo,
        "VF_DAILY_BUDGET_USD": str(config.daily_budget_usd),
        "VF_CLAUDE_BIN": config.claude_bin,
    }
    with pytest.MonkeyPatch.context() as mp:
        for k, v in monkeypatch_env.items():
            mp.setenv(k, v)
        rc = main_module.main(["iteration", "current"])

    assert rc == 0
    captured = capsys.readouterr()
    out = json.loads(captured.out)
    assert out["iteration_id"] == iteration_id
    assert out["seed_issues"] == [44, 55]
    assert isinstance(out["started_at"], str)


def test_iteration_current_cli_prints_null_when_none(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`iteration current` prints `null` + exit 1 when no open iteration."""
    from void_furnace import main as main_module

    config = _config(tmp_path)
    config.ensure_dirs()
    with State(config.db_path):
        pass

    monkeypatch_env = {
        "VF_STATE_DIR": str(config.state_dir),
        "VF_RUNS_DIR": str(config.runs_dir),
        "VF_TELEMETRY_DIR": str(config.telemetry_dir),
        "VF_LOCK_DIR": str(config.lock_dir),
        "VF_FACTORY_REPO": config.factory_repo,
        "VF_TARGET_REPO": config.target_repo,
        "VF_DAILY_BUDGET_USD": str(config.daily_budget_usd),
        "VF_CLAUDE_BIN": config.claude_bin,
    }
    with pytest.MonkeyPatch.context() as mp:
        for k, v in monkeypatch_env.items():
            mp.setenv(k, v)
        rc = main_module.main(["iteration", "current"])

    assert rc == 1
    captured = capsys.readouterr()
    assert captured.out.strip() == "null"
