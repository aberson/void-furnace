"""Tests for void_furnace.autoresearch.cli (Phase N Step N8).

Each of the nine subcommands has a happy path + at least one error path
covered here. The proposer + gate are stubbed at the module-level
DI seam attributes (``cli._proposer_propose`` /
``cli._gate_check``) so tests never touch the real Sonnet 4.6 / M7 /
M10 paths.

Test fixture conventions:
  * ``tmp_path`` underpins ``VF_STATE_DIR`` / ``VF_TELEMETRY_DIR`` /
    ``VF_RUNS_DIR`` / ``VF_LOCK_DIR`` / ``VF_HARNESS_DIR`` -- the CLI
    builds its own ``Config`` via ``Config.from_env()`` and the fixture
    points every directory at tmp_path so the test never touches the
    developer's substrate state.
  * ``_seed_harness`` writes a minimal ``harness/v1`` + ``harness/v2``
    layout with CURRENT -> v1 + an empty lineage.json so the
    candidate-dir derivation + lineage append paths have valid inputs.
  * ``_write_improvement`` lands a real Improvement markdown record so
    the show / list / approve / reject paths can read + parse it back.
"""

from __future__ import annotations

import argparse
import io
import json
from contextlib import redirect_stdout
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from void_furnace.autoresearch import cli as ar_cli
from void_furnace.autoresearch import lock as _lock
from void_furnace.autoresearch.improvement import Improvement
from void_furnace.autoresearch.promotion_gate import GateVerdict
from void_furnace.autoresearch.proposer import ProposerError
from void_furnace.harness import lineage as _lineage
from void_furnace.main import build_parser
from void_furnace.state import State

# --------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------- #


def _env_for(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point Config + harness loader at tmp_path; return the harness root."""
    harness_root = tmp_path / "harness"
    harness_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_root))
    monkeypatch.setenv("VF_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("VF_TELEMETRY_DIR", str(tmp_path / "telemetry"))
    monkeypatch.setenv("VF_RUNS_DIR", str(tmp_path / "runs"))
    monkeypatch.setenv("VF_LOCK_DIR", str(tmp_path / "lock"))
    return harness_root


def _seed_harness(harness_root: Path) -> None:
    """Create harness/v1 + harness/v2 (empty dirs sufficient for the CLI's checks)
    + CURRENT -> v1 + empty lineage.json.

    The cli tests don't go all the way into the gate's validation
    subprocess, so the v1/v2 contents are not exercised -- just the
    presence of the directory + CURRENT pointer.
    """
    (harness_root / "v1").mkdir(parents=True, exist_ok=True)
    (harness_root / "v2").mkdir(parents=True, exist_ok=True)
    (harness_root / "CURRENT").write_text("v1\n", encoding="utf-8")
    (harness_root / "lineage.json").write_text(
        json.dumps(
            {
                "nodes": [
                    {"version": "v1", "origin": "manual"},
                    {"version": "v2", "origin": "autoresearch"},
                ],
                "edges": [],
            },
            indent=2,
        ),
        encoding="utf-8",
    )


def _make_improvement(*, id_: str = "01HVTEST00000000000000CLI0") -> Improvement:
    """Minimal Improvement for CLI fixtures."""
    return Improvement(
        id=id_,
        rank=1,
        title="test cli improvement",
        type="prompt_edit",
        description="testing description",
        principle_ids=["KDD-2"],
        expected_impact="testing impact",
        concrete_change="testing change",
        files_touched=["harness/v2/prompts/critic.md"],
        proposer_model_id="anthropic_cli/claude-sonnet-4-6",
        autoresearch_iteration_id=1,
        ts=datetime.now(UTC).isoformat(),
    )


def _write_improvement(harness_root: Path, improvement: Improvement) -> Path:
    return improvement.write_to(harness_root)


def _ns(**kwargs: Any) -> argparse.Namespace:
    """Build an argparse.Namespace from kwargs (test-only helper)."""
    return argparse.Namespace(**kwargs)


# --------------------------------------------------------------------- #
# Test 1 -- each subcommand has --help that runs cleanly
# --------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "subcmd",
    [
        "propose",
        "gate-check",
        "list",
        "show",
        "approve",
        "reject",
        "pause",
        "resume",
        "status",
    ],
)
def test_subcommand_help_runs_cleanly(subcmd: str) -> None:
    """``void_furnace autoresearch <subcmd> --help`` exits 0 (SystemExit code)."""
    parser = build_parser()
    # argparse --help calls sys.exit(0); catch it.
    with pytest.raises(SystemExit) as excinfo:
        parser.parse_args(["autoresearch", subcmd, "--help"])
    assert excinfo.value.code == 0


# --------------------------------------------------------------------- #
# Test 2 -- propose happy path (stubbed proposer)
# --------------------------------------------------------------------- #


def test_propose_happy_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness_root = _env_for(tmp_path, monkeypatch)
    _seed_harness(harness_root)

    improvement = _make_improvement()

    captured: dict[str, Any] = {}

    def _stub_propose(state: State, **kwargs: Any) -> Improvement:
        captured["called"] = True
        captured["kwargs"] = kwargs
        # Make sure the lock is held + iteration row is open during call.
        captured["lock_holder"] = _lock.is_held(state)
        row = state.conn.execute(
            "SELECT id, status, ended_at FROM autoresearch_iteration WHERE id = ?",
            (kwargs["autoresearch_iteration_id"],),
        ).fetchone()
        captured["iter_row"] = dict(row) if row is not None else None
        # Write the improvement record so the CLI's stdout reference is real.
        improvement.write_to(harness_root)
        return improvement

    monkeypatch.setattr(ar_cli, "_proposer_propose", _stub_propose)

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = ar_cli.cmd_propose(_ns(reason="testing"))
    assert rc == 0
    out = json.loads(buf.getvalue())
    assert out["improvement_id"] == improvement.id
    assert out["title"] == improvement.title
    assert out["autoresearch_iteration_id"] == captured["kwargs"]["autoresearch_iteration_id"]
    assert "improvements" in out["record_path"]

    # The stub captured the holder while the cycle was open.
    assert captured["called"] is True
    assert captured["lock_holder"] == "autoresearch"
    assert captured["iter_row"] is not None
    assert captured["iter_row"]["status"] == "active"
    assert captured["iter_row"]["ended_at"] is None
    assert captured["kwargs"]["operator_trigger_reason"] == "testing"


# --------------------------------------------------------------------- #
# Test 3 -- propose handles ProposerError gracefully
# --------------------------------------------------------------------- #


def test_propose_handles_proposer_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    harness_root = _env_for(tmp_path, monkeypatch)
    _seed_harness(harness_root)

    def _stub_propose(state: State, **kwargs: Any) -> Improvement:
        raise ProposerError("malformed LLM response (stub)")

    monkeypatch.setattr(ar_cli, "_proposer_propose", _stub_propose)

    rc = ar_cli.cmd_propose(_ns(reason="testing"))
    assert rc == 1
    captured = capsys.readouterr()
    assert "proposer failed" in captured.err
    assert "malformed LLM response" in captured.err


# --------------------------------------------------------------------- #
# Test 4 -- propose acquires + releases lock + autoresearch_iteration
# --------------------------------------------------------------------- #


def test_propose_acquires_and_releases_lock_and_iteration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After propose returns, lock is released + iteration is ended."""
    harness_root = _env_for(tmp_path, monkeypatch)
    _seed_harness(harness_root)

    improvement = _make_improvement()
    iteration_ids: list[int] = []

    def _stub_propose(state: State, **kwargs: Any) -> Improvement:
        iteration_ids.append(kwargs["autoresearch_iteration_id"])
        improvement.write_to(harness_root)
        return improvement

    monkeypatch.setattr(ar_cli, "_proposer_propose", _stub_propose)

    rc = ar_cli.cmd_propose(_ns(reason="lifecycle"))
    assert rc == 0

    # Re-open state.db and verify the cycle was sealed.
    from void_furnace.config import Config

    config = Config.from_env()
    with State(config.db_path) as state:
        assert _lock.is_held(state) is None
        row = state.conn.execute(
            "SELECT status, ended_at FROM autoresearch_iteration WHERE id = ?",
            (iteration_ids[0],),
        ).fetchone()
        assert row is not None
        assert row["status"] == "completed"
        assert row["ended_at"] is not None


# --------------------------------------------------------------------- #
# Test 4b -- propose with a stale lock surfaces LockHeldError cleanly
# --------------------------------------------------------------------- #


def test_propose_with_stale_lock_errors_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    harness_root = _env_for(tmp_path, monkeypatch)
    _seed_harness(harness_root)

    from void_furnace.config import Config

    config = Config.from_env()
    config.ensure_dirs()
    with State(config.db_path) as state:
        _lock.acquire(state, "operator-paused")

    rc = ar_cli.cmd_propose(_ns(reason="should-fail"))
    assert rc == 1
    captured = capsys.readouterr()
    assert "operator-paused" in captured.err


# --------------------------------------------------------------------- #
# Test 5 -- gate-check happy path
# --------------------------------------------------------------------- #


def test_gate_check_happy_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness_root = _env_for(tmp_path, monkeypatch)
    _seed_harness(harness_root)
    improvement = _make_improvement()
    _write_improvement(harness_root, improvement)

    captured: dict[str, Any] = {}

    def _stub_gate(
        state: State,
        imp: Improvement,
        candidate_dir: Path,
        **kwargs: Any,
    ) -> GateVerdict:
        captured["candidate_dir"] = candidate_dir
        captured["improvement_id"] = imp.id
        return GateVerdict(
            decision="PROMOTE",
            rationale="stubbed pass",
            benchmark_deltas={"validator": 10.0},
            compare_results={"1": "candidate"},
            total_cycle_cost=0.42,
            rejection_reason=None,
        )

    monkeypatch.setattr(ar_cli, "_gate_check", _stub_gate)

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = ar_cli.cmd_gate_check(_ns(improvement_id=improvement.id))
    assert rc == 0
    payload = json.loads(buf.getvalue())
    assert payload["decision"] == "PROMOTE"
    assert payload["rationale"] == "stubbed pass"
    assert payload["benchmark_deltas"] == {"validator": 10.0}
    assert payload["compare_results"] == {"1": "candidate"}
    assert captured["candidate_dir"].name == "v2"
    assert captured["improvement_id"] == improvement.id


# --------------------------------------------------------------------- #
# Test 6 -- gate-check on non-existent id
# --------------------------------------------------------------------- #


def test_gate_check_unknown_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    harness_root = _env_for(tmp_path, monkeypatch)
    _seed_harness(harness_root)

    rc = ar_cli.cmd_gate_check(_ns(improvement_id="01HVMISSING"))
    assert rc == 2
    captured = capsys.readouterr()
    assert "improvement record not found" in captured.err


# --------------------------------------------------------------------- #
# Test 7 -- list with N improvements + empty
# --------------------------------------------------------------------- #


def test_list_prints_deferred_proposals(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness_root = _env_for(tmp_path, monkeypatch)
    _seed_harness(harness_root)
    # Three deferred-style proposals: two with no lineage edge (pending),
    # one with outcome="deferred". All should appear.
    imps = [_make_improvement(id_=f"01HVLIST00000000000000{i:04d}") for i in range(3)]
    for i, imp in enumerate(imps):
        _write_improvement(harness_root, imp)
        if i == 0:
            # Add a "deferred" lineage edge for the first one.
            _lineage.append_edge(
                from_v="v1",
                to_v="v2",
                harness_origin="autoresearch",
                improvement_title=imp.title,
                outcome="deferred",
                path=harness_root / "lineage.json",
                improvement_record_path=f"harness/improvements/{imp.id}.md",
                rationale="stub deferred",
            )

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = ar_cli.cmd_list(_ns(limit=50))
    assert rc == 0
    output = buf.getvalue()
    for imp in imps:
        assert imp.id[:12] in output
    # The "deferred" entry shows its outcome; the no-edge entries show "pending".
    assert "deferred" in output
    assert "pending" in output


def test_list_prints_no_proposals_when_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness_root = _env_for(tmp_path, monkeypatch)
    _seed_harness(harness_root)
    # No improvements/ dir contents.

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = ar_cli.cmd_list(_ns(limit=50))
    assert rc == 0
    assert "no proposals" in buf.getvalue()


# --------------------------------------------------------------------- #
# Test 8 -- show happy path
# --------------------------------------------------------------------- #


def test_show_happy_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness_root = _env_for(tmp_path, monkeypatch)
    _seed_harness(harness_root)
    improvement = _make_improvement()
    _write_improvement(harness_root, improvement)
    # Append a rejected lineage edge so the show output exposes it.
    _lineage.append_edge(
        from_v="v1",
        to_v="v2",
        harness_origin="autoresearch",
        improvement_title=improvement.title,
        outcome="rejected",
        path=harness_root / "lineage.json",
        improvement_record_path=f"harness/improvements/{improvement.id}.md",
        rationale="stub reason",
    )

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = ar_cli.cmd_show(_ns(improvement_id=improvement.id))
    assert rc == 0
    payload = json.loads(buf.getvalue())
    assert payload["improvement"]["id"] == improvement.id
    assert payload["improvement"]["title"] == improvement.title
    assert payload["lineage_edge"] is not None
    assert payload["lineage_edge"]["outcome"] == "rejected"
    assert payload["lineage_edge"]["rationale"] == "stub reason"


# --------------------------------------------------------------------- #
# Test 9 -- show on unknown id
# --------------------------------------------------------------------- #


def test_show_unknown_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    harness_root = _env_for(tmp_path, monkeypatch)
    _seed_harness(harness_root)
    rc = ar_cli.cmd_show(_ns(improvement_id="01HVNOSUCH"))
    assert rc == 2
    captured = capsys.readouterr()
    assert "improvement record not found" in captured.err


# --------------------------------------------------------------------- #
# Test 10 -- approve happy path
# --------------------------------------------------------------------- #


def test_approve_happy_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """approve invokes gate_check with the improvement-threshold lowered."""
    harness_root = _env_for(tmp_path, monkeypatch)
    _seed_harness(harness_root)
    improvement = _make_improvement()
    _write_improvement(harness_root, improvement)

    from void_furnace.autoresearch import promotion_gate as _pg

    seen_threshold: list[float] = []

    def _stub_gate(
        state: State,
        imp: Improvement,
        candidate_dir: Path,
        **kwargs: Any,
    ) -> GateVerdict:
        # Snapshot the threshold so we can prove approve lowered it.
        seen_threshold.append(_pg.IMPROVEMENT_THRESHOLD_PCT)
        return GateVerdict(
            decision="PROMOTE",
            rationale="approved via operator override",
            benchmark_deltas={"validator": 1.0},
            compare_results={},
            total_cycle_cost=0.0,
            rejection_reason=None,
        )

    monkeypatch.setattr(ar_cli, "_gate_check", _stub_gate)

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = ar_cli.cmd_approve(_ns(improvement_id=improvement.id, reason="looks good"))
    assert rc == 0
    out = buf.getvalue()
    assert "operator-approve invoked with reason: looks good" in out
    payload_text = out.split("\n", 1)[1]
    payload = json.loads(payload_text)
    assert payload["decision"] == "PROMOTE"
    # The threshold inside the gate call was lowered to -inf.
    assert seen_threshold == [float("-inf")]
    # And after the call it was restored.
    assert _pg.IMPROVEMENT_THRESHOLD_PCT == 5.0


# --------------------------------------------------------------------- #
# Test 11 -- reject writes a lineage edge with reason
# --------------------------------------------------------------------- #


def test_reject_writes_lineage_edge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness_root = _env_for(tmp_path, monkeypatch)
    _seed_harness(harness_root)
    improvement = _make_improvement()
    _write_improvement(harness_root, improvement)

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = ar_cli.cmd_reject(_ns(improvement_id=improvement.id, reason="violates KDD-2 holdout"))
    assert rc == 0
    payload = json.loads(buf.getvalue())
    assert payload["outcome"] == "rejected"
    assert payload["candidate_version"] == "v2"
    assert payload["parent_version"] == "v1"

    # The lineage edge landed with the rationale.
    data = _lineage.read(harness_root / "lineage.json")
    edges = data["edges"]
    assert any(
        e.get("outcome") == "rejected" and "violates KDD-2 holdout" in str(e.get("rationale", ""))
        for e in edges
    )


def test_reject_requires_non_empty_reason(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    harness_root = _env_for(tmp_path, monkeypatch)
    _seed_harness(harness_root)
    improvement = _make_improvement()
    _write_improvement(harness_root, improvement)

    rc = ar_cli.cmd_reject(_ns(improvement_id=improvement.id, reason="   "))
    assert rc == 2
    captured = capsys.readouterr()
    assert "reason is required" in captured.err


# --------------------------------------------------------------------- #
# Test 12 -- pause acquires operator-paused holder
# --------------------------------------------------------------------- #


def test_pause_acquires_operator_paused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _env_for(tmp_path, monkeypatch)
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = ar_cli.cmd_pause(_ns())
    assert rc == 0
    payload = json.loads(buf.getvalue())
    assert payload["state"] == "paused"
    assert payload["holder"] == "operator-paused"
    assert payload["noop"] is False

    from void_furnace.config import Config

    config = Config.from_env()
    with State(config.db_path) as state:
        assert _lock.is_held(state) == "operator-paused"


# --------------------------------------------------------------------- #
# Test 13 -- pause swaps holder when autoresearch holds the lock
# --------------------------------------------------------------------- #


def test_pause_swaps_holder_when_autoresearch_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _env_for(tmp_path, monkeypatch)

    from void_furnace.config import Config

    config = Config.from_env()
    config.ensure_dirs()
    with State(config.db_path) as state:
        _lock.acquire(state, "autoresearch")
        assert _lock.is_held(state) == "autoresearch"

    rc = ar_cli.cmd_pause(_ns())
    assert rc == 0
    with State(config.db_path) as state:
        assert _lock.is_held(state) == "operator-paused"


# --------------------------------------------------------------------- #
# Test 14 -- pause when already paused is idempotent no-op
# --------------------------------------------------------------------- #


def test_pause_is_idempotent_when_already_paused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _env_for(tmp_path, monkeypatch)

    rc1 = ar_cli.cmd_pause(_ns())
    assert rc1 == 0

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc2 = ar_cli.cmd_pause(_ns())
    assert rc2 == 0
    payload = json.loads(buf.getvalue())
    assert payload["noop"] is True
    assert payload["holder"] == "operator-paused"


# --------------------------------------------------------------------- #
# Test 15 -- resume happy path
# --------------------------------------------------------------------- #


def test_resume_clears_paused_holder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _env_for(tmp_path, monkeypatch)

    # Establish a paused state.
    ar_cli.cmd_pause(_ns())

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = ar_cli.cmd_resume(_ns())
    assert rc == 0
    payload = json.loads(buf.getvalue())
    assert payload["state"] == "resumed"
    assert payload["holder"] is None
    assert payload["noop"] is False

    from void_furnace.config import Config

    config = Config.from_env()
    with State(config.db_path) as state:
        assert _lock.is_held(state) is None


# --------------------------------------------------------------------- #
# Test 16 -- resume when not paused is a no-op
# --------------------------------------------------------------------- #


def test_resume_when_not_paused_noop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _env_for(tmp_path, monkeypatch)

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = ar_cli.cmd_resume(_ns())
    assert rc == 0
    payload = json.loads(buf.getvalue())
    assert payload["state"] == "not-paused"
    assert payload["noop"] is True


def test_resume_when_held_by_other_holder_noop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _env_for(tmp_path, monkeypatch)

    from void_furnace.config import Config

    config = Config.from_env()
    config.ensure_dirs()
    with State(config.db_path) as state:
        _lock.acquire(state, "autoresearch")

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = ar_cli.cmd_resume(_ns())
    assert rc == 0
    payload = json.loads(buf.getvalue())
    assert payload["state"] == "held-by-other"
    assert payload["holder"] == "autoresearch"
    assert payload["noop"] is True


# --------------------------------------------------------------------- #
# Test 17 -- status across pause / proposals / budget states
# --------------------------------------------------------------------- #


def test_status_reports_unpaused_empty_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fresh substrate: no pause, no proposals, zero spent."""
    _env_for(tmp_path, monkeypatch)

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = ar_cli.cmd_status(_ns())
    assert rc == 0
    payload = json.loads(buf.getvalue())
    assert payload["pause"]["active"] is False
    assert payload["pause"]["holder"] is None
    assert payload["budget"]["daily_spent_usd"] == 0.0
    assert payload["budget"]["daily_cap_usd"] == 5.0
    assert payload["deferred_queue_count"] == 0
    assert payload["recent_proposals"] == []


def test_status_reflects_paused_state_with_proposals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Paused + 2 proposals (one deferred, one pending)."""
    harness_root = _env_for(tmp_path, monkeypatch)
    _seed_harness(harness_root)

    # Two proposals.
    imps = [_make_improvement(id_=f"01HVSTATUS000000000{i:04d}") for i in range(2)]
    for i, imp in enumerate(imps):
        _write_improvement(harness_root, imp)
        if i == 0:
            _lineage.append_edge(
                from_v="v1",
                to_v="v2",
                harness_origin="autoresearch",
                improvement_title=imp.title,
                outcome="deferred",
                path=harness_root / "lineage.json",
                improvement_record_path=f"harness/improvements/{imp.id}.md",
                rationale="stub",
            )

    # Pause.
    ar_cli.cmd_pause(_ns())

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = ar_cli.cmd_status(_ns())
    assert rc == 0
    payload = json.loads(buf.getvalue())
    assert payload["pause"]["active"] is True
    assert payload["pause"]["holder"] == "operator-paused"
    # Both proposals counted as "deferred queue" (one explicit, one pending).
    assert payload["deferred_queue_count"] == 2
    assert len(payload["recent_proposals"]) == 2
    titles = {p["title"] for p in payload["recent_proposals"]}
    assert titles == {imp.title for imp in imps}
