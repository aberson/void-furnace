"""CLI smoke tests for void_furnace.main.

`tick`, `status`, and the `iteration` subcommands are tested end-to-end via
`subprocess.run([sys.executable, "-m", "void_furnace", ...])` to also exercise
`__main__` wiring. `doctor`'s claude/gh probes are mocked by pointing the
relevant env vars / PATH at stub binaries.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

import pytest

from void_furnace import github as github_module
from void_furnace import main as main_module


def _env(tmp_path: Path) -> dict[str, str]:
    """Build a process env with VF_* pointed into tmp_path."""
    env = dict(os.environ)
    env.update(
        {
            "VF_STATE_DIR": str(tmp_path / "state"),
            "VF_RUNS_DIR": str(tmp_path / "runs"),
            "VF_TELEMETRY_DIR": str(tmp_path / "telemetry"),
            "VF_LOCK_DIR": str(tmp_path / "lock"),
            "VF_FACTORY_REPO": "factory/repo",
            "VF_TARGET_REPO": "target/repo",
            "VF_DAILY_BUDGET_USD": "10.0",
            # Phase 1.8 R6: disable auto-retro for CLI-subprocess tests so
            # the iteration-end lifecycle test doesn't try to invoke a
            # real ``ollama`` binary on the operator dev-box (which can
            # hang past pytest's 30s subprocess timeout if a model fetch
            # kicks in). Coverage of the retro auto-fire wiring lives in
            # tests/test_retro.py via in-process stubs.
            "VOID_FURNACE_RETRO_AUTO": "0",
        }
    )
    # Disable any system-level Anthropic config to avoid leakage.
    env.pop("ANTHROPIC_API_KEY", None)
    env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
    return env


def _run_cli(
    args: list[str], env: dict[str, str], cwd: str | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: PLW1510 — caller asserts returncode
        [sys.executable, "-m", "void_furnace", *args],
        capture_output=True,
        text=True,
        shell=False,
        env=env,
        cwd=cwd,
        timeout=30,
    )


# ---------------------------------------------------------------------
# tick (in-process, with monkeypatched github)
# ---------------------------------------------------------------------


def test_tick_in_process_no_eligible_issues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`tick` exits 0 with a noop tick row when no issues match any label."""

    def _empty_list(_repo: str, _label: str) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(github_module, "list_issues_by_label", _empty_list)

    def _empty_json(_args: list[str], cwd: Any = None) -> Any:
        return []

    monkeypatch.setattr(github_module, "_gh_json", _empty_json)

    for k, v in _env(tmp_path).items():
        monkeypatch.setenv(k, v)
    rc = main_module.main(["tick"])
    assert rc == 0
    ticks_path = tmp_path / "telemetry" / "ticks.jsonl"
    rows = [
        json.loads(line)
        for line in ticks_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert rows[-1]["action"] == "noop"


# ---------------------------------------------------------------------
# status
# ---------------------------------------------------------------------


def test_status_prints_expected_shape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(github_module, "list_issues_by_label", lambda repo, label: [])
    for k, v in _env(tmp_path).items():
        monkeypatch.setenv(k, v)
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = main_module.main(["status"])
    assert rc == 0
    out = json.loads(buf.getvalue())
    assert "issues_by_label" in out
    assert "last_ticks" in out
    assert "today_usd_signal" in out
    assert "daily_budget_usd" in out
    assert out["daily_budget_usd"] == 10.0


# ---------------------------------------------------------------------
# doctor — point claude_bin and PATH at stub scripts
# ---------------------------------------------------------------------


def _mk_stub(path: Path, exit_code: int, body: str = "") -> Path:
    """Create a tiny python stub script and return its path."""
    path.write_text(
        f"#!{sys.executable}\nimport sys\nsys.stdout.write({body!r})\nsys.exit({exit_code})\n",
        encoding="utf-8",
    )
    if os.name != "nt":
        os.chmod(path, 0o755)
    return path


def test_doctor_all_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """All four checks pass -> exit 0."""
    # Replace subprocess.run inside main_module so we don't actually invoke
    # claude or gh.
    real_run = subprocess.run

    def _fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        first = args[0]
        if "claude" in first.lower() or first.endswith("/false"):
            return subprocess.CompletedProcess(args, 0, "", "")
        if first == "gh":
            return subprocess.CompletedProcess(args, 0, "Logged in", "")
        return real_run(args, **kwargs)

    monkeypatch.setattr(main_module.subprocess, "run", _fake_run)
    for k, v in _env(tmp_path).items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("VF_CLAUDE_BIN", "/usr/bin/claude-stub")

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = main_module.main(["doctor"])
    assert rc == 0
    lines = [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]
    statuses = {line["check"]: line["status"] for line in lines}
    assert statuses["claude"] == "ok"
    assert statuses["gh"] == "ok"
    assert statuses["sqlite"] == "ok"
    assert statuses["disk"] == "ok"


def test_doctor_fails_on_claude_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real_run = subprocess.run

    def _fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        first = args[0]
        if "claude" in first.lower():
            return subprocess.CompletedProcess(args, 1, "", "auth failed")
        if first == "gh":
            return subprocess.CompletedProcess(args, 0, "ok", "")
        return real_run(args, **kwargs)

    monkeypatch.setattr(main_module.subprocess, "run", _fake_run)
    for k, v in _env(tmp_path).items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("VF_CLAUDE_BIN", "/usr/bin/claude-stub")
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = main_module.main(["doctor"])
    assert rc == 1
    lines = [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]
    statuses = {line["check"]: line["status"] for line in lines}
    assert statuses["claude"] == "fail"


# ---------------------------------------------------------------------
# iteration subcommands — subprocess to also test __main__ wiring
# ---------------------------------------------------------------------


def test_iteration_lifecycle_via_subprocess(tmp_path: Path) -> None:
    env = _env(tmp_path)
    # start
    r = _run_cli(["iteration", "start", "1", "2", "3", "--notes", "first"], env)
    assert r.returncode == 0, r.stderr
    started = json.loads(r.stdout.strip().splitlines()[-1])
    iteration_id = started["iteration_id"]
    assert isinstance(iteration_id, int)

    # list
    r = _run_cli(["iteration", "list"], env)
    assert r.returncode == 0, r.stderr
    rows = json.loads(r.stdout)
    assert any(row["iteration_id"] == iteration_id for row in rows)
    row = next(r for r in rows if r["iteration_id"] == iteration_id)
    assert row["seed_issues"] == [1, 2, 3]
    assert row["ended_at"] is None

    # end
    r = _run_cli(["iteration", "end", str(iteration_id), "--notes", "done"], env)
    assert r.returncode == 0, r.stderr
    ended = json.loads(r.stdout.strip().splitlines()[-1])
    assert ended["status"] == "ended"

    # list again
    r = _run_cli(["iteration", "list"], env)
    rows = json.loads(r.stdout)
    row = next(r for r in rows if r["iteration_id"] == iteration_id)
    assert row["ended_at"] is not None
    assert row["notes"] == "done"


# ---------------------------------------------------------------------
# Phase M-late ML1 (#124): cmd_iteration_start stamps harness fields
# ---------------------------------------------------------------------


def test_cmd_iteration_start_stamps_harness_fields_on_jsonl_row(
    tmp_path: Path,
) -> None:
    """ML1 integration: ``cmd_iteration_start`` -> ``ledger.record_start``
    must result in an ``iteration.start`` JSONL row carrying both
    ``harness_version_id`` and ``harness_origin``.

    Per ``.claude/rules/code-quality.md`` § "New components require an
    integration test through the production caller": unit-testing
    record_start's signature is necessary but not sufficient -- we
    have to exercise the actual CLI entry point and assert the kwargs
    reach the ledger end-to-end. Otherwise a future refactor that
    drops ``ledger.record_start(..., harness_version_id=...)`` from
    the call site would silently regress the field's presence with
    every unit test still passing.

    We point ``VF_HARNESS_DIR`` at an empty dir so ``harness.current()``
    returns the fallback snapshot; the test asserts the literal
    ``"fallback"`` propagates through both fields, which is also the
    §6 "fallback case is intentional" contract.
    """
    env = _env(tmp_path)
    # Empty harness dir -> CURRENT is missing -> fallback snapshot
    # version="fallback", manifest["harness_origin"]="fallback".
    empty_harness = tmp_path / "harness_empty"
    empty_harness.mkdir()
    env["VF_HARNESS_DIR"] = str(empty_harness)

    r = _run_cli(["iteration", "start", "42", "--notes", "ml1-integration"], env)
    assert r.returncode == 0, r.stderr
    started = json.loads(r.stdout.strip().splitlines()[-1])
    iteration_id = started["iteration_id"]

    # Read the JSONL ledger; newest iteration.start row must carry both
    # ML1 fields. The production fallback path stamps "fallback" on
    # both -- that IS the substrate-misconfig audit signal per §6.
    iterations_jsonl = tmp_path / "telemetry" / "iterations.jsonl"
    assert iterations_jsonl.is_file(), (
        f"iterations.jsonl not written at {iterations_jsonl} -- "
        "cmd_iteration_start may not have reached record_start"
    )
    rows = [
        json.loads(line)
        for line in iterations_jsonl.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    start_rows = [row for row in rows if row.get("event") == "iteration.start"]
    assert start_rows, "no iteration.start row in iterations.jsonl"
    newest = next(row for row in reversed(start_rows) if row["iteration_id"] == iteration_id)

    # The integration contract: both fields are PRESENT on the JSONL
    # row, regardless of value. The literal "fallback" verifies that
    # cmd_iteration_start reads from harness_snapshot.manifest (not a
    # hardcoded "manual") and that the dict-fallback default is the
    # second-line-of-defense ONLY for non-fallback snapshots whose
    # manifests happen to omit the field.
    assert "harness_version_id" in newest
    assert "harness_origin" in newest
    assert newest["harness_version_id"] == "fallback"
    assert newest["harness_origin"] == "fallback"


def test_cmd_iteration_report_list_and_write(tmp_path: Path) -> None:
    """``iteration report`` --list prints summary; bare form writes a .md file."""
    env = _env(tmp_path)

    # Start an iteration so there is something to report on.
    r = _run_cli(["iteration", "start", "10", "20"], env)
    assert r.returncode == 0, r.stderr
    started = json.loads(r.stdout.strip().splitlines()[-1])
    iteration_id = started["iteration_id"]

    # --list: should print the table and exit 0.
    r = _run_cli(["iteration", "report", "--list"], env)
    assert r.returncode == 0, r.stderr
    assert "Iterations" in r.stdout
    # Table has one row for the started iteration; issues column shows count=2.
    assert str(iteration_id) in r.stdout
    assert "| 2 |" in r.stdout  # n_issues column as a table cell

    # Bare form (no --id): picks the most-recent iteration and writes a file.
    # gh calls will fail (no credentials) — assemble degrades gracefully.
    # Pass cwd=tmp_path so the .md file lands under tmp_path (auto-cleaned).
    r = _run_cli(["iteration", "report"], env, cwd=str(tmp_path))
    assert r.returncode == 0, r.stderr
    out_file = Path(r.stdout.strip())
    assert out_file.suffix == ".md"
    assert out_file.exists()
    content = out_file.read_text(encoding="utf-8")
    assert "Iteration Report" in content

    # --id <N>: explicit iteration id; output goes to tmp_path.
    r = _run_cli(["iteration", "report", "--id", str(iteration_id)], env, cwd=str(tmp_path))
    assert r.returncode == 0, r.stderr
    out_file2 = Path(r.stdout.strip())
    assert out_file2.suffix == ".md"
    assert out_file2.exists()
