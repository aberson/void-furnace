"""V2 Phase A Step 4: end-to-end smoke gate.

One synthetic iteration drives one full ``orchestrator.tick()`` cycle
end-to-end, exercising the REAL ``State``, ``CostLedger``,
``IterationsLedger``, and ``run_dir`` writers. Only the boundary the
production code shells out across -- the ``claude`` subprocess and the
``gh`` CLI -- is stubbed; the producer-consumer wiring under test is
unmocked.

Goal: prove the pipeline completes one real cycle without crashing and
that ``iteration_id`` flows through every telemetry surface
(``cost_ledger.jsonl``, ``ticks.jsonl``, ``runs/<id>/meta.json``,
``iterations.jsonl``) in a single integrated run -- a strict superset
of Step 1's three-surface check that also covers Step 2's iterations
ledger + Step 2's aggregate computer.

Pass/fail of any business logic is out of scope: the smoke checks
PRESENCE of the iteration_id on every writer + STRUCTURE of the
computed aggregates dataclass, not specific values (which Step 5's
analyzer will care about).

Per plan.md §7 Step 4 "DONE CRITERIA":
  - No mocks on cost.py / state.py / iterations.py wiring.
  - All telemetry on REAL files in ``tmp_path``.
  - <60s wall-clock.
  - 477 → 478 (+1) pytest pass count; ruff / format / mypy unchanged.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from void_furnace import orchestrator
from void_furnace import run_dir as run_dir_module
from void_furnace.config import Config
from void_furnace.cost import CostLedger
from void_furnace.iterations import IterationAggregates, IterationsLedger
from void_furnace.orchestrator import Action, tick
from void_furnace.state import State


def _config(tmp_path: Path) -> Config:
    """Local Config with every path rooted under ``tmp_path``.

    Mirrors ``tests/test_iteration_propagation.py::_config`` byte-for-byte
    so the smoke test exercises the same Config-construction path the
    Step 1 regression test pins.
    """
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
    """Minimal gh stub returning one triaging issue.

    Stubbing ``gh`` is explicitly permitted by the Step 4 brief --
    it's the production boundary at which void_furnace shells out to
    the ``gh`` CLI. Same shape as
    ``tests/test_iteration_propagation.py::_FakeGh``; one issue under
    ``factory:triaging`` is the minimum to drive ``_pick_next_action``
    to the ``triage`` branch and fire ``_dispatch_workflow``.
    """

    def __init__(self, issue_number: int) -> None:
        self._issue_number = issue_number

    def list_issues_by_label(self, repo: str, label: str) -> list[dict[str, Any]]:
        if label == "factory:triaging":
            return [{"number": self._issue_number, "labels": []}]
        return []

    def get_pr_for_issue(self, repo: str, issue_number: int) -> dict[str, Any] | None:
        return None

    def add_label(self, repo: str, issue_number: int, label: str) -> None:
        return None

    def remove_label(self, repo: str, issue_number: int, label: str) -> None:
        return None

    def comment(self, repo: str, issue_number: int, body: str) -> None:
        return None

    def get_issue(self, repo: str, number: int) -> dict[str, Any]:
        return {"number": number, "labels": []}

    def _gh_json(self, args: list[str]) -> Any:
        # Returning None routes the orchestrator's auto-merge / fix-pr /
        # validate priority checks down their "nothing here" branch so
        # the picker falls through to the triage action.
        return None


def test_phase_a_one_full_cycle_smoke(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """One real cycle: iteration_start -> record_start -> tick ->
    compute_aggregates. All four telemetry surfaces carry the iteration_id.

    Stubs ONLY the production boundaries:
      - ``orchestrator._dispatch_workflow`` (where production would
        spawn a ``claude`` subprocess) is replaced by a shim that
        invokes the REAL ``CostLedger.record`` + REAL ``run_dir.init``
        the same way ``workflows.triage.run`` does.
      - ``gh`` is a fake module returning one triaging issue (the
        production CLI we'd otherwise shell out to).

    Everything else -- ``State.iteration_start``, ``State.iteration_current``,
    ``IterationsLedger.record_start``, ``CostLedger.record``,
    ``run_dir.init``, ``IterationsLedger.compute_aggregates`` --
    runs as production code against real files in ``tmp_path``.
    """
    started_wall = time.monotonic()

    config = _config(tmp_path)
    config.ensure_dirs()

    issue_number = 91

    # ---------------------------------------------------------------
    # 1. Open an iteration via REAL State + REAL IterationsLedger.
    # ---------------------------------------------------------------
    # This mirrors what `main.cmd_iteration_start` does end-to-end
    # MINUS the `_capture_factory_version` / `_capture_target_version`
    # / `_capture_governance_sha` helpers (which shell out to git + gh
    # and are unrelated to the producer-consumer wiring under test).
    # The four optional kwargs are left as None, which the plan says
    # is acceptable for Step 4 -- they're factory/target versioning,
    # not part of the pipeline being smoked.
    with State(config.db_path) as state:
        iteration_id = state.iteration_start(
            seed_issues=[issue_number, 92],
            notes="phase-a-step-4-smoke",
        )
        # The CLI's `cmd_iteration_start` calls record_start *inside*
        # the same State context manager -- see main.py:374-382. We
        # replicate that pattern here so the iterations.jsonl
        # `iteration.start` row + the seed `iteration_aggregates`
        # SQLite row both materialize the same way production does.
        # Without this explicit call, iteration.start would never land
        # in iterations.jsonl (state.iteration_start writes ONLY to
        # SQLite; it does NOT auto-call record_start).
        ledger = IterationsLedger(config.iterations_path, state)
        ledger.record_start(
            iteration_id=iteration_id,
            seed_issues=[issue_number, 92],
            factory_version=None,
            target_version=None,
            governance_sha=None,
            notes="phase-a-step-4-smoke",
        )

    # ---------------------------------------------------------------
    # 2. Stub `_dispatch_workflow` with a shim that calls REAL writers.
    # ---------------------------------------------------------------
    # The shim is the analog of `workflows.triage.run` minus the
    # claude subprocess -- it does what every production workflow does
    # at the points where iteration_id is supposed to flow:
    #   (a) run_dir.init() with iteration_id kwarg
    #   (b) cost_ledger.record() with iteration_id kwarg
    # Production triage/coder/validator all follow this same shape
    # (the orchestrator threads iteration_id through to them as a
    # kwarg; they re-emit it to both writers). The smoke is asserting
    # that THIS shape produces iteration_id on disk -- not that any
    # specific business logic ran.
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
            usage={"input_tokens": 10, "output_tokens": 5, "cache_read_tokens": 0},
            iteration_id=iteration_id,
        )

    monkeypatch.setattr(orchestrator, "_dispatch_workflow", _real_writers_dispatch)

    # ---------------------------------------------------------------
    # 3. Fire one full tick. Returns 0 on the success path.
    # ---------------------------------------------------------------
    gh = _FakeGh(issue_number=issue_number)
    rc = tick(config, gh=gh)
    assert rc == 0, f"tick should exit 0 on the success path; got {rc}"

    # ---------------------------------------------------------------
    # 4. Assert iteration_id propagated to all FOUR telemetry surfaces.
    # ---------------------------------------------------------------

    # 4a. cost_ledger.jsonl
    ledger_rows = [
        json.loads(line)
        for line in config.cost_ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert ledger_rows, "cost_ledger.jsonl should have at least one row"
    cost_iters = [r.get("iteration_id") for r in ledger_rows]
    assert iteration_id in cost_iters, (
        f"expected iteration_id={iteration_id} in cost ledger; got rows={ledger_rows}"
    )

    # 4b. ticks.jsonl -- check the decisive 'dispatched' row.
    tick_rows = [
        json.loads(line)
        for line in config.ticks_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert tick_rows, "ticks.jsonl should have at least one row"
    dispatched = [r for r in tick_rows if r.get("decision") == "dispatched"]
    assert dispatched, f"expected a dispatched tick row; got {tick_rows}"
    assert dispatched[-1].get("iteration_id") == iteration_id, (
        f"expected iteration_id={iteration_id} on the dispatched tick row; got {dispatched[-1]}"
    )

    # 4c. runs/<run_id>/meta.json
    run_ids_seen = [r.get("run_id") for r in ledger_rows if isinstance(r.get("run_id"), str)]
    assert run_ids_seen, "expected at least one run_id on a ledger row"
    run_id_str = run_ids_seen[-1]
    meta = json.loads((config.runs_dir / run_id_str / "meta.json").read_text(encoding="utf-8"))
    assert meta["iteration_id"] == iteration_id, (
        f"expected meta.iteration_id={iteration_id}; got {meta}"
    )

    # 4d. iterations.jsonl -- iteration.start row from record_start.
    iter_rows = [
        json.loads(line)
        for line in config.iterations_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    start_rows = [
        r
        for r in iter_rows
        if r.get("event") == "iteration.start" and r.get("iteration_id") == iteration_id
    ]
    assert start_rows, (
        f"expected one iteration.start row for iteration_id={iteration_id} in "
        f"iterations.jsonl; got {iter_rows}"
    )
    # Sanity-check the start row carries the seed_issues we minted.
    assert start_rows[-1].get("seed_issues") == [issue_number, 92]

    # ---------------------------------------------------------------
    # 5. compute_aggregates returns a populated IterationAggregates.
    # ---------------------------------------------------------------
    # Structure check -- specific values are out of scope per the
    # Step 4 brief. The point is that the producer-consumer chain
    # surfaces a dataclass with the right shape; Step 5's analyzer
    # cares about specific values.
    with State(config.db_path) as state2:
        ledger2 = IterationsLedger(config.iterations_path, state2)
        aggregates = ledger2.compute_aggregates(
            iteration_id=iteration_id,
            cost_ledger_path=config.cost_ledger_path,
            ticks_path=config.ticks_path,
        )
    assert isinstance(aggregates, IterationAggregates)
    assert aggregates.iteration_id == iteration_id
    # The shim recorded 10 input + 5 output for one 'triage' run, so
    # the aggregate must reflect those (>0 each), with runs_triage == 1.
    # This is a structure check -- exact-value assertions live in
    # tests/test_iterations_ledger.py.
    assert aggregates.runs_triage == 1, (
        f"expected runs_triage=1 (one shimmed triage dispatch); got {aggregates}"
    )
    assert aggregates.total_input_tokens == 10
    assert aggregates.total_output_tokens == 5
    assert aggregates.tick_count >= 1

    # ---------------------------------------------------------------
    # 6. Wall-clock budget: brief specifies <60s.
    # ---------------------------------------------------------------
    elapsed = time.monotonic() - started_wall
    assert elapsed < 60.0, f"Phase A smoke must complete in <60s; took {elapsed:.2f}s"
