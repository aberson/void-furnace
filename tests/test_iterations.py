"""V2 Phase A Step 2: IterationsLedger + CLI integration tests.

Mirrors the I4 §3.1 schema + plan-doc §5 API. Uses REAL CostLedger +
REAL State (no mocks on writers under test, per
``code-quality.md`` § New components require an integration test
through the production caller).
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from void_furnace.config import Config
from void_furnace.cost import CostLedger
from void_furnace.iterations import IterationAggregates, IterationsLedger
from void_furnace.state import State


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


def _env(config: Config) -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        {
            "VF_STATE_DIR": str(config.state_dir),
            "VF_RUNS_DIR": str(config.runs_dir),
            "VF_TELEMETRY_DIR": str(config.telemetry_dir),
            "VF_LOCK_DIR": str(config.lock_dir),
            "VF_FACTORY_REPO": config.factory_repo,
            "VF_TARGET_REPO": config.target_repo,
            "VF_DAILY_BUDGET_USD": str(config.daily_budget_usd),
            "VF_CLAUDE_BIN": config.claude_bin,
            "VF_REPO_ROOT": str(config.repo_root),
        }
    )
    env.pop("ANTHROPIC_API_KEY", None)
    env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
    return env


# ----------------------------------------------------------------------
# IterationsLedger unit-ish tests (real State, real JSONL)
# ----------------------------------------------------------------------


def test_record_start_writes_jsonl_and_seeds_aggregates(tmp_path: Path) -> None:
    config = _config(tmp_path)
    config.ensure_dirs()
    with State(config.db_path) as state:
        iteration_id = state.iteration_start(
            seed_issues=[10, 11],
            notes="t1",
            factory_version="ffff",
            target_version="tttt",
            governance_sha="0123456789ab",
        )
        ledger = IterationsLedger(config.iterations_path, state)
        row = ledger.record_start(
            iteration_id=iteration_id,
            seed_issues=[10, 11],
            factory_version="ffff",
            target_version="tttt",
            governance_sha="0123456789ab",
            notes="t1",
        )

        # JSONL row shape per I4 §3.1.
        assert row["event"] == "iteration.start"
        assert row["iteration_id"] == iteration_id
        assert row["seed_issues"] == [10, 11]
        assert row["factory_version"] == "ffff"
        assert row["target_version"] == "tttt"
        assert row["governance_sha"] == "0123456789ab"
        assert row["notes"] == "t1"

        # JSONL on disk matches the returned row.
        lines = [
            json.loads(line)
            for line in config.iterations_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert len(lines) == 1
        assert lines[0]["event"] == "iteration.start"
        assert lines[0]["iteration_id"] == iteration_id

        # Aggregates seed row exists with zeros.
        agg_row = state.conn.execute(
            "SELECT * FROM iteration_aggregates WHERE iteration_id = ?",
            (iteration_id,),
        ).fetchone()
        assert agg_row is not None
        assert agg_row["issues_processed"] == 0
        assert agg_row["total_usd_signal"] == 0.0
        assert agg_row["computed_at"] == row["ts"]


def test_record_end_writes_jsonl_and_upserts_aggregates(tmp_path: Path) -> None:
    config = _config(tmp_path)
    config.ensure_dirs()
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
        # Seal the iteration row so record_end can read ended_at from
        # state (F1 in iter-2 review: I4 §3.1 mandates the field on
        # iteration.end JSONL rows).
        state.iteration_end(iteration_id, notes=None)
        persisted_ended_at = state.iteration_get(iteration_id)["ended_at"]  # type: ignore[index]
        assert isinstance(persisted_ended_at, str)
        aggregates = IterationAggregates(
            iteration_id=iteration_id,
            computed_at="2026-05-19T00:00:00+00:00",  # will be re-stamped
            issues_processed=2,
            total_usd_signal=1.25,
            total_input_tokens=500,
            total_output_tokens=300,
            runs_triage=2,
            runs_coder=1,
            wall_clock_s=42.5,
            tick_count=3,
            noop_tick_count=1,
        )
        row = ledger.record_end(iteration_id, aggregates, notes="done")

        assert row["event"] == "iteration.end"
        assert row["iteration_id"] == iteration_id
        # F1: ended_at on the JSONL row matches the SQLite value.
        assert row["ended_at"] == persisted_ended_at
        assert row["aggregates"]["total_usd_signal"] == 1.25
        assert row["aggregates"]["runs_triage"] == 2

        # JSONL now has 2 rows (start + end).
        lines = [
            json.loads(line)
            for line in config.iterations_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        events = [obj["event"] for obj in lines]
        assert events == ["iteration.start", "iteration.end"]
        # On-disk end row also carries ended_at.
        end_disk_row = next(obj for obj in lines if obj["event"] == "iteration.end")
        assert end_disk_row["ended_at"] == persisted_ended_at

        # SQLite aggregates row reflects end-state, not seed.
        agg_row = state.conn.execute(
            "SELECT * FROM iteration_aggregates WHERE iteration_id = ?",
            (iteration_id,),
        ).fetchone()
        assert agg_row["issues_processed"] == 2
        assert agg_row["total_usd_signal"] == 1.25
        assert agg_row["runs_triage"] == 2
        assert agg_row["wall_clock_s"] == 42.5
        assert agg_row["tick_count"] == 3


def test_record_end_rejects_iteration_id_mismatch(tmp_path: Path) -> None:
    """Producer-consumer drift guard."""
    config = _config(tmp_path)
    config.ensure_dirs()
    with State(config.db_path) as state:
        iteration_id = state.iteration_start(seed_issues=[1], notes=None)
        ledger = IterationsLedger(config.iterations_path, state)
        bad = IterationAggregates(iteration_id=999, computed_at="2026-05-19T00:00:00+00:00")
        with pytest.raises(ValueError, match="does not match"):
            ledger.record_end(iteration_id, bad, notes=None)


def test_record_end_requires_sealed_iteration_when_ended_at_omitted(
    tmp_path: Path,
) -> None:
    """F1 (iter-2 review): record_end called without explicit ended_at
    must fail loudly when the underlying iteration row is still open
    (ended_at IS NULL). Forces the caller to either:

      (a) call ``State.iteration_end(...)`` first so the row is
          sealed, OR
      (b) pass ``ended_at`` explicitly.

    Either path guarantees the JSONL row carries the field that I4
    §3.1 requires.
    """
    config = _config(tmp_path)
    config.ensure_dirs()
    with State(config.db_path) as state:
        iteration_id = state.iteration_start(seed_issues=[1], notes=None)
        ledger = IterationsLedger(config.iterations_path, state)
        aggregates = IterationAggregates(
            iteration_id=iteration_id,
            computed_at="2026-05-19T00:00:00+00:00",
        )
        with pytest.raises(ValueError, match="ended_at is not set"):
            ledger.record_end(iteration_id, aggregates, notes=None)

        # Passing ended_at explicitly works even on an open row -- the
        # operator has decided the timestamp themselves.
        row = ledger.record_end(
            iteration_id,
            aggregates,
            notes=None,
            ended_at="2026-05-19T12:00:00+00:00",
        )
        assert row["ended_at"] == "2026-05-19T12:00:00+00:00"


def test_record_end_sources_ended_at_from_state_when_omitted(
    tmp_path: Path,
) -> None:
    """F1 (iter-2 review): if caller doesn't pass ``ended_at`` BUT the
    row is sealed, record_end reads ended_at from state.iteration_get
    and the JSONL value matches the SQLite value byte-for-byte."""
    config = _config(tmp_path)
    config.ensure_dirs()
    with State(config.db_path) as state:
        iteration_id = state.iteration_start(seed_issues=[1], notes=None)
        state.iteration_end(iteration_id, notes=None)
        persisted = state.iteration_get(iteration_id)
        assert persisted is not None
        sqlite_ended_at = persisted["ended_at"]
        assert isinstance(sqlite_ended_at, str)
        ledger = IterationsLedger(config.iterations_path, state)
        aggregates = IterationAggregates(
            iteration_id=iteration_id,
            computed_at="2026-05-19T00:00:00+00:00",
        )
        row = ledger.record_end(iteration_id, aggregates, notes=None)
        assert row["ended_at"] == sqlite_ended_at


def test_compute_aggregates_reads_real_telemetry(tmp_path: Path) -> None:
    """Real CostLedger + planted ticks + real fix_attempts -> computed
    aggregates match what `_compute_day1_aggregates` would produce."""
    config = _config(tmp_path)
    config.ensure_dirs()
    with State(config.db_path) as state:
        iteration_id = state.iteration_start(seed_issues=[10], notes=None)
        cl = CostLedger(config.cost_ledger_path, config.runs_dir, config.daily_budget_usd)
        cl.record(
            "triage",
            "rA",
            {"input_tokens": 100, "output_tokens": 50, "cache_read_tokens": 10},
            iteration_id=iteration_id,
        )
        cl.record(
            "coder",
            "rB",
            {"input_tokens": 200, "output_tokens": 80, "cache_read_tokens": 20},
            iteration_id=iteration_id,
        )
        cl.record(
            "validator",
            "rC",
            {"input_tokens": 50, "output_tokens": 30, "cache_read_tokens": 5},
            iteration_id=iteration_id + 1,  # filtered out
        )

        tick_rows = [
            {
                "ts": "2026-05-19T00:00:00+00:00",
                "action": "triage",
                "decision": "dispatched",
                "duration_ms": 50,
                "issue_number": 10,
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
                "action": "coder",
                # Use the EXACT string the orchestrator emits via
                # ``policy.DECISION_SUBPROCESS_UNKILLABLE`` (the fix for
                # F1 in iter-2 review). Iter-1 had producer-consumer
                # drift; hardcoded literal here so a future producer
                # rename trips this test too.
                "decision": "subprocess-unkillable",
                "duration_ms": 90,
                "issue_number": 11,
                "iteration_id": iteration_id,
            },
        ]
        with config.ticks_path.open("w", encoding="utf-8") as f:
            for r in tick_rows:
                f.write(json.dumps(r) + "\n")

        # fix_attempts + role_attempts for the SQLite-sourced fields.
        state.increment_fix_attempts(10, last_pr_number=None)
        state.increment_fix_attempts(10, last_pr_number=None)
        state.increment_role_attempts(10, "triage")
        state.increment_role_attempts(10, "triage")  # DLQ-eligible
        state.increment_role_attempts(11, "validator")  # NOT DLQ

        ledger = IterationsLedger(config.iterations_path, state)
        agg = ledger.compute_aggregates(iteration_id, config.cost_ledger_path, config.ticks_path)

        assert agg.iteration_id == iteration_id
        assert agg.runs_triage == 1
        assert agg.runs_coder == 1
        assert agg.runs_validator == 0  # filtered out (different iter)
        # Phase M Step M4: split-critic counters stay 0 in v0 mode where
        # all validator rows are tagged with the legacy ``validator``
        # role name (the cost-ledger row above for ``validator`` is
        # filtered to a different iteration, so all three counters
        # land at 0 here).
        assert agg.runs_validator_primary == 0
        assert agg.runs_validator_adversarial == 0
        assert agg.total_input_tokens == 300
        assert agg.total_output_tokens == 130
        assert agg.total_cache_read_tokens == 30
        assert agg.tick_count == 3
        assert agg.noop_tick_count == 1
        assert agg.unkillable_subprocesses == 1
        assert agg.issues_processed == 2  # issues 10 + 11 seen in tick rows
        assert agg.coder_fix_retries_consumed == 2
        assert agg.role_attempt_dlq_hits == 1


def test_compute_aggregates_split_critic_per_slot_counters(tmp_path: Path) -> None:
    """Phase M Step M4: when cost rows carry the new ``validator_primary``
    / ``validator_adversarial`` tags, the per-slot counters populate
    independently. Legacy ``runs_validator`` stays at 0 because no row
    is tagged with the unified ``validator`` role under dual-critic
    mode.
    """
    config = _config(tmp_path)
    config.ensure_dirs()
    with State(config.db_path) as state:
        iteration_id = state.iteration_start(seed_issues=[10], notes=None)
        cl = CostLedger(config.cost_ledger_path, config.runs_dir, config.daily_budget_usd)
        cl.record(
            "validator_primary",
            "rPRI",
            {"input_tokens": 100, "output_tokens": 50, "cache_read_tokens": 10},
            iteration_id=iteration_id,
            provider="anthropic_cli",
            model_id="claude-sonnet-4-6",
        )
        cl.record(
            "validator_adversarial",
            "rADV",
            {"input_tokens": 200, "output_tokens": 80, "cache_read_tokens": 20},
            iteration_id=iteration_id,
            provider="deepseek",
            model_id="deepseek-chat",
        )
        # A second primary call (same iteration) -- two PRs validated.
        cl.record(
            "validator_primary",
            "rPRI2",
            {"input_tokens": 50, "output_tokens": 30, "cache_read_tokens": 5},
            iteration_id=iteration_id,
        )

        ledger = IterationsLedger(config.iterations_path, state)
        agg = ledger.compute_aggregates(iteration_id, config.cost_ledger_path, config.ticks_path)

        # Legacy unified counter stays at 0 in dual-critic mode.
        assert agg.runs_validator == 0
        # Per-slot counters reflect the rows tagged with their role.
        assert agg.runs_validator_primary == 2
        assert agg.runs_validator_adversarial == 1


def test_compute_aggregates_preserves_legacy_validator_under_v0_mode(
    tmp_path: Path,
) -> None:
    """Backward-compat: cost rows tagged ``validator`` (single-critic /
    v0 mode) still populate ``runs_validator``; the split-critic
    counters stay at 0. This is the safety net for substrate runs that
    flip back to single-critic via ``VF_OVERRIDE_VALIDATOR_MODE=single``
    or pre-Phase-M historical telemetry replays.
    """
    config = _config(tmp_path)
    config.ensure_dirs()
    with State(config.db_path) as state:
        iteration_id = state.iteration_start(seed_issues=[10], notes=None)
        cl = CostLedger(config.cost_ledger_path, config.runs_dir, config.daily_budget_usd)
        cl.record(
            "validator",
            "rVAL",
            {"input_tokens": 100, "output_tokens": 50, "cache_read_tokens": 10},
            iteration_id=iteration_id,
        )
        ledger = IterationsLedger(config.iterations_path, state)
        agg = ledger.compute_aggregates(iteration_id, config.cost_ledger_path, config.ticks_path)
        assert agg.runs_validator == 1
        assert agg.runs_validator_primary == 0
        assert agg.runs_validator_adversarial == 0


def test_compute_aggregates_missing_iteration_raises(tmp_path: Path) -> None:
    config = _config(tmp_path)
    config.ensure_dirs()
    with State(config.db_path) as state:
        ledger = IterationsLedger(config.iterations_path, state)
        with pytest.raises(KeyError):
            ledger.compute_aggregates(9999, config.cost_ledger_path, config.ticks_path)


def test_rebuild_sqlite_from_jsonl_idempotent(tmp_path: Path) -> None:
    """Two replays on the same JSONL -> byte-identical SQLite state."""
    config = _config(tmp_path)
    config.ensure_dirs()
    with State(config.db_path) as state:
        iter_id_1 = state.iteration_start(seed_issues=[1], notes=None)
        iter_id_2 = state.iteration_start(seed_issues=[2], notes=None)
        ledger = IterationsLedger(config.iterations_path, state)
        # Plant start + end for iter 1; start only for iter 2.
        ledger.record_start(
            iteration_id=iter_id_1,
            seed_issues=[1],
            factory_version="a",
            target_version="b",
            governance_sha="c",
            notes=None,
        )
        # Seal iter 1 so record_end can source ended_at from state.
        state.iteration_end(iter_id_1, notes=None)
        ledger.record_end(
            iter_id_1,
            IterationAggregates(
                iteration_id=iter_id_1,
                computed_at="2026-05-19T00:00:00+00:00",
                total_usd_signal=2.5,
                runs_triage=1,
            ),
            notes="end-1",
        )
        ledger.record_start(
            iteration_id=iter_id_2,
            seed_issues=[2],
            factory_version="a",
            target_version="b",
            governance_sha="c",
            notes=None,
        )

        # Capture SQLite state after the natural writes.
        def _snapshot() -> list[tuple[Any, ...]]:
            cur = state.conn.execute(
                "SELECT iteration_id, issues_processed, total_usd_signal, "
                "runs_triage, runs_coder, runs_validator FROM iteration_aggregates "
                "ORDER BY iteration_id ASC"
            )
            return [tuple(r) for r in cur.fetchall()]

        snap_before = _snapshot()

        # Wipe the aggregates table; rebuild from JSONL.
        state.conn.execute("DELETE FROM iteration_aggregates")
        count = ledger.rebuild_sqlite_from_jsonl()
        assert count == 2
        snap_after = _snapshot()
        # iter 1 should have the end-row values; iter 2 should be seed zeros.
        assert snap_after[0][2] == 2.5  # iter_1 total_usd_signal
        assert snap_after[0][3] == 1  # iter_1 runs_triage
        assert snap_after[1][2] == 0.0  # iter_2 seed
        # Bytes equal to the natural-write snapshot.
        assert snap_before == snap_after

        # Second rebuild: still byte-identical (idempotency).
        count2 = ledger.rebuild_sqlite_from_jsonl()
        assert count2 == 2
        assert _snapshot() == snap_after


def test_rebuild_tolerates_corrupted_lines(tmp_path: Path) -> None:
    """Partial / non-JSON lines must not crash rebuild.

    Also exercises F4 (iter-2 review): a hand-corrupted end-row with
    ``"total_usd_signal": true`` must rebuild as 0.0, NOT 1.0. The
    float-field coercion must use the bool-rejecting guard so the
    ``isinstance(True, int | float)`` quirk doesn't silently turn
    junk JSON into a non-zero metric.
    """
    config = _config(tmp_path)
    config.ensure_dirs()
    with State(config.db_path) as state:
        iter_id = state.iteration_start(seed_issues=[1], notes=None)
        ledger = IterationsLedger(config.iterations_path, state)
        ledger.record_start(
            iteration_id=iter_id,
            seed_issues=[1],
            factory_version=None,
            target_version=None,
            governance_sha=None,
            notes=None,
        )
        # Plant a fresh second iteration_id whose only on-disk record
        # is a corrupted end-row with bool-valued float fields. The
        # rebuild must materialize a row for it (proves it parsed)
        # AND the float fields must be 0.0 (proves bool was rejected
        # rather than silently coerced to 1.0).
        bool_corrupt_id = 9000
        corrupt_end = {
            "event": "iteration.end",
            "ts": "2026-05-19T00:00:00+00:00",
            "iteration_id": bool_corrupt_id,
            "ended_at": "2026-05-19T00:00:01+00:00",
            "aggregates": {
                "iteration_id": bool_corrupt_id,
                "computed_at": "2026-05-19T00:00:00+00:00",
                "total_usd_signal": True,  # bool-as-float: F4
                "wall_clock_s": True,  # bool-as-float: F4
                "runs_triage": 3,
            },
            "notes": None,
        }
        # The seed-row foreign-key target must exist in `iteration`
        # for the aggregates UPSERT to succeed (FK constraint).
        state.conn.execute(
            "INSERT INTO iteration (iteration_id, started_at, seed_issues, notes) "
            "VALUES (?, ?, ?, ?)",
            (
                bool_corrupt_id,
                "2026-05-19T00:00:00+00:00",
                json.dumps([99]),
                None,
            ),
        )
        # Append garbage that the JSONL parser must skip.
        with config.iterations_path.open("a", encoding="utf-8") as f:
            f.write("not-json\n")
            f.write('{"event":"iteration.start","iteration_id":true}\n')  # bad type
            f.write('{"event":"iteration.start"\n')  # truncated
            f.write(json.dumps(corrupt_end) + "\n")  # F4 plant
        # Wipe + rebuild should not crash; should materialize 2 rows
        # (iter_id seed + bool_corrupt_id end-with-zeros).
        state.conn.execute("DELETE FROM iteration_aggregates")
        count = ledger.rebuild_sqlite_from_jsonl()
        assert count == 2

        # F4 regression: bool fields must become 0.0, not 1.0.
        corrupt_row = state.conn.execute(
            "SELECT total_usd_signal, wall_clock_s, runs_triage "
            "FROM iteration_aggregates WHERE iteration_id = ?",
            (bool_corrupt_id,),
        ).fetchone()
        assert corrupt_row is not None
        assert corrupt_row["total_usd_signal"] == 0.0
        assert corrupt_row["wall_clock_s"] == 0.0
        # Non-bool int field still parsed normally.
        assert corrupt_row["runs_triage"] == 3


# ----------------------------------------------------------------------
# CLI: `iteration start` captures versions; gh-failure path NULLs.
# ----------------------------------------------------------------------


def _make_governance_payload() -> tuple[bytes, str, str]:
    """Return (concat-bytes, expected-12-hex-sha, gh-stub-content-b64).

    The CLI fetches MISSION / FACTORY_RULES / CLAUDE in that order;
    each is base64-encoded as `gh api --jq .content` returns it. The
    expected sha is `sha256(concat)[:12]`.
    """
    import hashlib

    mission = b"MISSION content\n"
    rules = b"FACTORY_RULES content\n"
    claude = b"CLAUDE content\n"
    concat = mission + rules + claude
    expected = hashlib.sha256(concat).hexdigest()[:12]
    # gh inserts newlines in base64 output; mirror that to exercise
    # the whitespace-strip path.
    b64 = "\n".join(base64.b64encode(b).decode("ascii") for b in (mission, rules, claude))
    return concat, expected, b64


def test_iteration_start_cli_captures_versions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`iteration start` invokes git + gh, persists factory/target
    versions + governance_sha to the iteration row + the
    iteration.start JSONL."""
    from void_furnace import main as main_module

    config = _config(tmp_path)
    config.ensure_dirs()
    config.repo_root.mkdir(parents=True, exist_ok=True)
    # Initialize a real git repo so `git rev-parse HEAD` returns a SHA.
    subprocess.run(  # noqa: PLW1510
        ["git", "init", "--quiet"], cwd=config.repo_root, check=True
    )
    subprocess.run(  # noqa: PLW1510
        ["git", "config", "user.email", "test@example.com"],
        cwd=config.repo_root,
        check=True,
    )
    subprocess.run(  # noqa: PLW1510
        ["git", "config", "user.name", "test"],
        cwd=config.repo_root,
        check=True,
    )
    (config.repo_root / "f.txt").write_text("hi", encoding="utf-8")
    subprocess.run(  # noqa: PLW1510
        ["git", "add", "f.txt"], cwd=config.repo_root, check=True
    )
    subprocess.run(  # noqa: PLW1510
        ["git", "commit", "-q", "-m", "init"], cwd=config.repo_root, check=True
    )
    real_sha = subprocess.check_output(
        ["git", "-C", str(config.repo_root), "rev-parse", "HEAD"], text=True
    ).strip()

    _concat, expected_sha, gh_b64 = _make_governance_payload()
    canned_target_sha = "deadbeefcafef00d"

    real_run = subprocess.run

    def _fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        # Pass git calls through.
        if args and args[0] == "git":
            return real_run(args, **kwargs)
        # Stub gh.
        if args and args[0] == "gh" and args[1] == "api":
            url = args[2]
            if url.endswith("/commits/HEAD"):
                return subprocess.CompletedProcess(args, 0, canned_target_sha + "\n", "")
            if "/contents/" in url:
                # Pick the right slice of the gh_b64 multi-part payload.
                _concat_bytes, _exp, _ = _make_governance_payload()
                # b64 was joined by "\n" per file; split + select by filename.
                parts = gh_b64.split("\n")
                if url.endswith("/contents/MISSION.md"):
                    return subprocess.CompletedProcess(args, 0, parts[0] + "\n", "")
                if url.endswith("/contents/FACTORY_RULES.md"):
                    return subprocess.CompletedProcess(args, 0, parts[1] + "\n", "")
                if url.endswith("/contents/CLAUDE.md"):
                    return subprocess.CompletedProcess(args, 0, parts[2] + "\n", "")
            return subprocess.CompletedProcess(args, 1, "", "unhandled gh stub")
        return real_run(args, **kwargs)

    monkeypatch.setattr(main_module.subprocess, "run", _fake_run)
    for k, v in _env(config).items():
        monkeypatch.setenv(k, v)

    rc = main_module.main(["iteration", "start", "10", "11"])
    assert rc == 0

    # Persisted SQLite row carries all 3 versions.
    with State(config.db_path) as state:
        row = state.conn.execute(
            "SELECT factory_version, target_version, governance_sha FROM iteration"
        ).fetchone()
    assert row["factory_version"] == real_sha
    assert row["target_version"] == canned_target_sha
    assert row["governance_sha"] == expected_sha

    # iterations.jsonl iteration.start row mirrors the SQLite row.
    lines = [
        json.loads(line)
        for line in config.iterations_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(lines) == 1
    assert lines[0]["event"] == "iteration.start"
    assert lines[0]["factory_version"] == real_sha
    assert lines[0]["target_version"] == canned_target_sha
    assert lines[0]["governance_sha"] == expected_sha
    assert lines[0]["seed_issues"] == [10, 11]


def test_iteration_start_cli_gh_failure_persists_null(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`gh api` failing for target_version + governance_sha -> NULLs +
    WARNING; iteration creation continues with exit 0.

    factory_version still succeeds because the local git stub repo
    exists.
    """
    from void_furnace import main as main_module

    config = _config(tmp_path)
    config.ensure_dirs()
    config.repo_root.mkdir(parents=True, exist_ok=True)
    subprocess.run(  # noqa: PLW1510
        ["git", "init", "--quiet"], cwd=config.repo_root, check=True
    )
    subprocess.run(  # noqa: PLW1510
        ["git", "config", "user.email", "test@example.com"],
        cwd=config.repo_root,
        check=True,
    )
    subprocess.run(  # noqa: PLW1510
        ["git", "config", "user.name", "test"],
        cwd=config.repo_root,
        check=True,
    )
    (config.repo_root / "f.txt").write_text("hi", encoding="utf-8")
    subprocess.run(  # noqa: PLW1510
        ["git", "add", "f.txt"], cwd=config.repo_root, check=True
    )
    subprocess.run(  # noqa: PLW1510
        ["git", "commit", "-q", "-m", "init"], cwd=config.repo_root, check=True
    )

    real_run = subprocess.run

    def _fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args and args[0] == "git":
            return real_run(args, **kwargs)
        if args and args[0] == "gh":
            # All gh calls fail with auth error.
            return subprocess.CompletedProcess(args, 4, "", "gh: authentication required")
        return real_run(args, **kwargs)

    monkeypatch.setattr(main_module.subprocess, "run", _fake_run)
    for k, v in _env(config).items():
        monkeypatch.setenv(k, v)

    with caplog.at_level("WARNING"):
        rc = main_module.main(["iteration", "start", "22"])
    assert rc == 0

    # Target + governance NULL; factory present.
    with State(config.db_path) as state:
        row = state.conn.execute(
            "SELECT factory_version, target_version, governance_sha FROM iteration"
        ).fetchone()
    assert row["factory_version"] is not None  # git succeeded
    assert row["target_version"] is None
    assert row["governance_sha"] is None

    # WARNING fired at least once per failed surface.
    assert any("iteration_start.target_version.fail" in r.message for r in caplog.records)
    assert any("iteration_start.governance_sha.fail" in r.message for r in caplog.records)


def test_iteration_end_cli_writes_end_event_and_aggregates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`iteration end` computes aggregates + writes iteration.end JSONL
    + UPSERTs the aggregates row with the final values."""
    from void_furnace import main as main_module

    config = _config(tmp_path)
    config.ensure_dirs()

    # Open an iteration directly (skip the gh-stubbed start path).
    with State(config.db_path) as state:
        iteration_id = state.iteration_start(seed_issues=[42], notes=None)
        # Plant some cost rows so aggregates have non-zero values.
        cl = CostLedger(config.cost_ledger_path, config.runs_dir, config.daily_budget_usd)
        cl.record(
            "triage",
            "rX",
            {"input_tokens": 10, "output_tokens": 5, "cache_read_tokens": 0},
            iteration_id=iteration_id,
        )

    for k, v in _env(config).items():
        monkeypatch.setenv(k, v)

    rc = main_module.main(["iteration", "end", str(iteration_id), "--notes", "closing"])
    assert rc == 0

    # iterations.jsonl has the end event with non-zero aggregates.
    lines = [
        json.loads(line)
        for line in config.iterations_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    # iteration_end CLI does NOT mint a start event (that was a State
    # direct-call). Only the end event is on disk.
    assert any(line["event"] == "iteration.end" for line in lines)
    end_row = next(line for line in lines if line["event"] == "iteration.end")
    assert end_row["iteration_id"] == iteration_id
    assert end_row["aggregates"]["runs_triage"] == 1
    assert end_row["aggregates"]["total_input_tokens"] == 10
    assert end_row["notes"] == "closing"

    # SQLite aggregates row matches the JSONL aggregates + the
    # iteration row's ended_at is mirrored on the JSONL row (F1).
    with State(config.db_path) as state:
        agg = state.conn.execute(
            "SELECT runs_triage, total_input_tokens FROM iteration_aggregates "
            "WHERE iteration_id = ?",
            (iteration_id,),
        ).fetchone()
        iter_row = state.iteration_get(iteration_id)
    assert agg["runs_triage"] == 1
    assert agg["total_input_tokens"] == 10
    assert iter_row is not None
    assert end_row["ended_at"] == iter_row["ended_at"]
    assert isinstance(end_row["ended_at"], str) and end_row["ended_at"]


def test_full_cycle_start_then_end_via_in_process_writers(tmp_path: Path) -> None:
    """Full producer-consumer cycle without the CLI subprocess: open
    iteration -> plant telemetry -> record_end -> assert SQLite rows
    match JSONL end-event aggregates."""
    config = _config(tmp_path)
    config.ensure_dirs()
    with State(config.db_path) as state:
        iteration_id = state.iteration_start(
            seed_issues=[7], notes="cycle", factory_version="ff", target_version="tt"
        )
        ledger = IterationsLedger(config.iterations_path, state)
        ledger.record_start(
            iteration_id=iteration_id,
            seed_issues=[7],
            factory_version="ff",
            target_version="tt",
            governance_sha=None,
            notes="cycle",
        )
        # Plant 2 cost rows.
        cl = CostLedger(config.cost_ledger_path, config.runs_dir, config.daily_budget_usd)
        cl.record(
            "triage",
            "rA",
            {"input_tokens": 100, "output_tokens": 50, "cache_read_tokens": 0},
            iteration_id=iteration_id,
        )
        cl.record(
            "coder",
            "rB",
            {"input_tokens": 200, "output_tokens": 80, "cache_read_tokens": 0},
            iteration_id=iteration_id,
        )
        # Plant 1 tick row.
        with config.ticks_path.open("w", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "ts": "2026-05-19T00:00:00+00:00",
                        "action": "triage",
                        "decision": "dispatched",
                        "duration_ms": 50,
                        "issue_number": 7,
                        "iteration_id": iteration_id,
                    }
                )
                + "\n"
            )
        # End the SQLite-side iteration (sets ended_at for wall_clock_s).
        state.iteration_end(iteration_id, notes=None)
        # Compute + persist via record_end.
        aggregates = ledger.compute_aggregates(
            iteration_id, config.cost_ledger_path, config.ticks_path
        )
        ledger.record_end(iteration_id, aggregates, notes="ended")

        # JSONL end-row aggregates match SQLite aggregates row.
        lines = [
            json.loads(line)
            for line in config.iterations_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        end_row = [obj for obj in lines if obj["event"] == "iteration.end"][-1]
        agg_row = state.conn.execute(
            "SELECT runs_triage, runs_coder, total_input_tokens, total_output_tokens, "
            "issues_processed, tick_count FROM iteration_aggregates "
            "WHERE iteration_id = ?",
            (iteration_id,),
        ).fetchone()
        assert end_row["aggregates"]["runs_triage"] == agg_row["runs_triage"]
        assert end_row["aggregates"]["runs_coder"] == agg_row["runs_coder"]
        assert end_row["aggregates"]["total_input_tokens"] == agg_row["total_input_tokens"]
        assert end_row["aggregates"]["total_output_tokens"] == agg_row["total_output_tokens"]
        assert end_row["aggregates"]["tick_count"] == agg_row["tick_count"]
        assert end_row["aggregates"]["issues_processed"] == agg_row["issues_processed"]


# ----------------------------------------------------------------------
# Phase M-late ML1 (#124): harness_version_id + harness_origin stamping
# ----------------------------------------------------------------------


def test_record_start_stamps_harness_attribution_fields(tmp_path: Path) -> None:
    """ML1: ``record_start(harness_version_id=, harness_origin=)`` persists
    both fields on the JSONL row.

    The SQLite UPSERT path is exercised indirectly: the seed aggregates
    row gets written + the iteration_aggregates table accepts the
    write without schema drift (the harness fields live on the JSONL
    row only -- there is no SQLite column for ``harness_origin``).
    Per plan §3 (Out): backfill of pre-existing rows is out of scope;
    forward writes always populate.
    """
    config = _config(tmp_path)
    config.ensure_dirs()
    with State(config.db_path) as state:
        iteration_id = state.iteration_start(
            seed_issues=[42],
            notes="ml1-roundtrip",
            harness_version_id="v1",
        )
        ledger = IterationsLedger(config.iterations_path, state)
        row = ledger.record_start(
            iteration_id=iteration_id,
            seed_issues=[42],
            factory_version="ff",
            target_version="tt",
            governance_sha="gg",
            notes="ml1-roundtrip",
            harness_version_id="v1",
            harness_origin="manual",
        )

        # Returned row carries both fields.
        assert row["harness_version_id"] == "v1"
        assert row["harness_origin"] == "manual"

        # JSONL on disk carries both fields verbatim.
        lines = [
            json.loads(line)
            for line in config.iterations_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert len(lines) == 1
        assert lines[0]["harness_version_id"] == "v1"
        assert lines[0]["harness_origin"] == "manual"

        # SQLite seed row still written -- the harness fields live on
        # the JSONL row only; no schema drift, no producer-consumer mismatch.
        agg_row = state.conn.execute(
            "SELECT iteration_id FROM iteration_aggregates WHERE iteration_id = ?",
            (iteration_id,),
        ).fetchone()
        assert agg_row is not None


def test_record_start_default_omits_no_field(tmp_path: Path) -> None:
    """ML1: when caller omits harness kwargs, the JSONL row carries the
    fields as ``null`` (matches ``Optional[str]`` semantics; pre-#124
    consumers tolerate the keys via ``.get()``)."""
    config = _config(tmp_path)
    config.ensure_dirs()
    with State(config.db_path) as state:
        iteration_id = state.iteration_start(seed_issues=[1], notes=None)
        ledger = IterationsLedger(config.iterations_path, state)
        row = ledger.record_start(
            iteration_id=iteration_id,
            seed_issues=[1],
            factory_version=None,
            target_version=None,
            governance_sha=None,
            notes=None,
        )
        assert row["harness_version_id"] is None
        assert row["harness_origin"] is None

        lines = [
            json.loads(line)
            for line in config.iterations_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        # `.get()` mirrors how rebuild_sqlite_from_jsonl reads back the row.
        assert lines[0].get("harness_version_id") is None
        assert lines[0].get("harness_origin") is None


def test_rebuild_tolerates_pre_124_rows_without_harness_fields(tmp_path: Path) -> None:
    """ML1: a hand-planted pre-#124 ``iteration.start`` row (no
    ``harness_version_id`` / ``harness_origin`` keys at all) replays
    cleanly through ``rebuild_sqlite_from_jsonl``.

    Per §6 D3: no backfill of historical rows; readers tolerate absence
    via ``.get(...)``. This test makes the contract explicit.
    """
    config = _config(tmp_path)
    config.ensure_dirs()
    with State(config.db_path) as state:
        # Plant a SQLite iteration row so the JSONL replay has an id to UPSERT.
        iter_id = state.iteration_start(seed_issues=[99], notes=None)

        # Hand-write a pre-#124-shape iteration.start row -- NO harness keys.
        pre_124_row = {
            "event": "iteration.start",
            "ts": "2026-01-01T00:00:00Z",
            "iteration_id": iter_id,
            "seed_issues": [99],
            "factory_version": "old",
            "target_version": "old-t",
            "governance_sha": "old-g",
            "notes": "pre-ML1",
        }
        with config.iterations_path.open("w", encoding="utf-8") as f:
            f.write(json.dumps(pre_124_row) + "\n")

        ledger = IterationsLedger(config.iterations_path, state)
        # Wipe + rebuild; must not crash on the missing harness keys.
        state.conn.execute("DELETE FROM iteration_aggregates")
        count = ledger.rebuild_sqlite_from_jsonl()
        assert count == 1

        agg_row = state.conn.execute(
            "SELECT iteration_id FROM iteration_aggregates WHERE iteration_id = ?",
            (iter_id,),
        ).fetchone()
        assert agg_row is not None
        assert agg_row["iteration_id"] == iter_id


def test_record_start_fallback_snapshot_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ML1 §6 fallback case: when ``harness/CURRENT`` is missing the
    caller resolves ``harness_module.current()`` to ``_fallback_snapshot()``
    whose ``version="fallback"`` + ``manifest["harness_origin"]="fallback"``.
    The plan calls this out as INTENDED behavior (not a defect): the
    fallback ledger row makes the fallback-state iteration greppable
    post-hoc.

    This test simulates that path by pointing the harness root at an
    empty directory (no ``CURRENT`` pointer) and asserting the values
    that propagate through ``current()`` are what the ledger writes.
    """
    from void_furnace import harness as harness_module

    # Point harness_root() at an empty tmp dir so CURRENT is missing.
    # The loader's resolution order is VF_HARNESS_DIR > VF_REPO_ROOT/harness >
    # /home/factory/void_furnace/harness; the first env var is the explicit
    # tmp_path override per harness.loader.harness_root() docstring.
    empty_harness_root = tmp_path / "harness_root_empty"
    empty_harness_root.mkdir()
    monkeypatch.setenv("VF_HARNESS_DIR", str(empty_harness_root))

    snapshot = harness_module.current()
    assert snapshot.version == "fallback"
    assert snapshot.manifest.get("harness_origin") == "fallback"

    # Plumb the fallback values through record_start exactly like
    # cmd_iteration_start does.
    config = _config(tmp_path)
    config.ensure_dirs()
    with State(config.db_path) as state:
        iteration_id = state.iteration_start(
            seed_issues=[7], notes=None, harness_version_id=snapshot.version
        )
        ledger = IterationsLedger(config.iterations_path, state)
        row = ledger.record_start(
            iteration_id=iteration_id,
            seed_issues=[7],
            factory_version=None,
            target_version=None,
            governance_sha=None,
            notes=None,
            harness_version_id=snapshot.version,
            harness_origin=snapshot.manifest.get("harness_origin", "manual"),
        )

        # Both stamped values are the literal "fallback" string -- this
        # is the substrate-misconfiguration audit signal.
        assert row["harness_version_id"] == "fallback"
        assert row["harness_origin"] == "fallback"

        lines = [
            json.loads(line)
            for line in config.iterations_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert lines[-1]["harness_version_id"] == "fallback"
        assert lines[-1]["harness_origin"] == "fallback"


# Used to make the "running this file directly" path work for quick repros.
if __name__ == "__main__":  # pragma: no cover
    sys.exit(pytest.main([__file__, "-q"]))
