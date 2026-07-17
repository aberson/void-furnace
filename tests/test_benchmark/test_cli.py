"""Tests for void_furnace.benchmark.cli (end-to-end with stub clients)."""

from __future__ import annotations

import argparse
import io
import json
from collections.abc import Callable
from pathlib import Path

import pytest
import yaml

from tests.test_benchmark.conftest import StubClient
from void_furnace.benchmark import cli as benchmark_cli
from void_furnace.benchmark.runner import INVOKE_TIMEOUT_S
from void_furnace.models.protocol import ModelClient, RoleAssignment
from void_furnace.run_dir import RunDir
from void_furnace.types import RoleResult


@pytest.fixture
def fixture_suite_path(tmp_path: Path) -> Path:
    """Write a 2-entry YAML suite to a temp file and return its path."""
    suite = [
        {
            "id": "triage-e2e-001",
            "source": "test",
            "prompt_substitutions": {"issue_body": "first"},
            "expected_outcome": "ACCEPT",
            "judge_rubric": "Score 10 if it looks reasonable.",
        },
        {
            "id": "triage-e2e-002",
            "source": "test",
            "prompt_substitutions": {"issue_body": "second"},
            "expected_outcome": "REJECT",
            "judge_rubric": "Score 10 if reasonable, 0 otherwise.",
        },
    ]
    p = tmp_path / "suite.yaml"
    p.write_text(yaml.safe_dump(suite), encoding="utf-8")
    return p


def _build_args(suite_path: Path, output_dir: Path) -> argparse.Namespace:
    return argparse.Namespace(
        role="triage",
        models=["anthropic_cli/claude-sonnet-4-6"],
        judges=["anthropic_cli/claude-sonnet-4-6"],
        suite=str(suite_path),
        output_dir=str(output_dir),
    )


def test_run_from_args_writes_report_and_jsonl(
    fixture_suite_path: Path,
    tmp_path: Path,
    stub_model_factory: Callable[[str], ModelClient],
    stub_judge_factory: Callable[[str], ModelClient],
) -> None:
    out_dir = tmp_path / "out"
    args = _build_args(fixture_suite_path, out_dir)
    buf = io.StringIO()
    rc = benchmark_cli.run_from_args(
        args,
        model_client_factory=stub_model_factory,
        judge_client_factory=stub_judge_factory,
        stdout=buf,
    )
    assert rc == 0
    assert (out_dir / "report.md").is_file()
    assert (out_dir / "scores.jsonl").is_file()
    summary = buf.getvalue()
    assert "benchmark complete" in summary
    assert "2 prompts" in summary
    assert "1 models" in summary
    assert "2 calls" in summary


def test_scores_jsonl_is_valid_per_line(
    fixture_suite_path: Path,
    tmp_path: Path,
    stub_model_factory: Callable[[str], ModelClient],
    stub_judge_factory: Callable[[str], ModelClient],
) -> None:
    out_dir = tmp_path / "out"
    args = _build_args(fixture_suite_path, out_dir)
    benchmark_cli.run_from_args(
        args,
        model_client_factory=stub_model_factory,
        judge_client_factory=stub_judge_factory,
        stdout=io.StringIO(),
    )
    raw = (out_dir / "scores.jsonl").read_text(encoding="utf-8")
    lines = [line for line in raw.split("\n") if line.strip()]
    # 1 header + 2 rows (1 model x 2 prompts).
    assert len(lines) == 3
    for line in lines:
        json.loads(line)


def test_run_from_args_missing_suite_returns_2(
    tmp_path: Path,
    stub_model_factory: Callable[[str], ModelClient],
    stub_judge_factory: Callable[[str], ModelClient],
    capsys: pytest.CaptureFixture[str],
) -> None:
    args = argparse.Namespace(
        role="triage",
        models=["anthropic_cli/claude-sonnet-4-6"],
        judges=["anthropic_cli/claude-sonnet-4-6"],
        suite=str(tmp_path / "missing.yaml"),
        output_dir=str(tmp_path / "out"),
    )
    rc = benchmark_cli.run_from_args(
        args,
        model_client_factory=stub_model_factory,
        judge_client_factory=stub_judge_factory,
    )
    assert rc == 2
    err = capsys.readouterr().err
    assert "does not exist" in err


def test_run_from_args_invalid_suite_entry_returns_2(
    tmp_path: Path,
    stub_model_factory: Callable[[str], ModelClient],
    stub_judge_factory: Callable[[str], ModelClient],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Entry missing required ``id`` field → CLI exit 2 + stderr message."""
    bad = tmp_path / "bad.yaml"
    bad.write_text(
        yaml.safe_dump([{"source": "x", "judge_rubric": "score"}]),
        encoding="utf-8",
    )
    args = _build_args(bad, tmp_path / "out")
    rc = benchmark_cli.run_from_args(
        args,
        model_client_factory=stub_model_factory,
        judge_client_factory=stub_judge_factory,
    )
    assert rc == 2
    assert "missing required 'id'" in capsys.readouterr().err


def test_run_from_args_invalid_role_returns_2(
    fixture_suite_path: Path,
    tmp_path: Path,
    stub_model_factory: Callable[[str], ModelClient],
    stub_judge_factory: Callable[[str], ModelClient],
    capsys: pytest.CaptureFixture[str],
) -> None:
    args = argparse.Namespace(
        role="not-a-real-role",
        models=["anthropic_cli/claude-sonnet-4-6"],
        judges=["anthropic_cli/claude-sonnet-4-6"],
        suite=str(fixture_suite_path),
        output_dir=str(tmp_path / "out"),
    )
    rc = benchmark_cli.run_from_args(
        args,
        model_client_factory=stub_model_factory,
        judge_client_factory=stub_judge_factory,
    )
    assert rc == 2
    assert "not in valid roles" in capsys.readouterr().err


def test_summary_line_includes_cost_and_score(
    fixture_suite_path: Path,
    tmp_path: Path,
    stub_model_factory: Callable[[str], ModelClient],
    stub_judge_factory: Callable[[str], ModelClient],
) -> None:
    out_dir = tmp_path / "out"
    args = _build_args(fixture_suite_path, out_dir)
    buf = io.StringIO()
    benchmark_cli.run_from_args(
        args,
        model_client_factory=stub_model_factory,
        judge_client_factory=stub_judge_factory,
        stdout=buf,
    )
    line = buf.getvalue().strip()
    # Stub judge always returns 7.0 → mean score 7.00.
    assert "mean score 7.00" in line
    assert "total cost $" in line


def test_run_from_args_with_failing_model_still_writes_outputs(
    fixture_suite_path: Path,
    tmp_path: Path,
    stub_judge_factory: Callable[[str], ModelClient],
) -> None:
    """A model that always raises produces error rows but does NOT crash."""

    def failing_factory(spec: str) -> ModelClient:
        return StubClient(provider=spec.split("/", 1)[0], raise_exc=RuntimeError("boom"))

    out_dir = tmp_path / "out"
    args = _build_args(fixture_suite_path, out_dir)
    buf = io.StringIO()
    rc = benchmark_cli.run_from_args(
        args,
        model_client_factory=failing_factory,
        judge_client_factory=stub_judge_factory,
        stdout=buf,
    )
    assert rc == 0  # Per-row failures don't fail the sweep.
    assert (out_dir / "report.md").is_file()
    raw = (out_dir / "scores.jsonl").read_text(encoding="utf-8")
    lines = [line for line in raw.split("\n") if line.strip()]
    # Header + 2 error rows.
    assert len(lines) == 3
    for line in lines[1:]:
        row = json.loads(line)
        assert row["error"] is not None


def test_run_from_args_overwrites_existing_output_dir(
    fixture_suite_path: Path,
    tmp_path: Path,
    stub_model_factory: Callable[[str], ModelClient],
    stub_judge_factory: Callable[[str], ModelClient],
) -> None:
    """Two consecutive runs into the same --output-dir: second run's files
    contain ONLY second-run content (no stale-file leak from the first).
    """
    out_dir = tmp_path / "out"

    # First run: single-prompt suite + single model = 1 row.
    first_suite_path = tmp_path / "first.yaml"
    first_suite_path.write_text(
        yaml.safe_dump(
            [
                {
                    "id": "first-only-id-aaa",
                    "judge_rubric": "score it",
                    "source": "first-run",
                }
            ]
        ),
        encoding="utf-8",
    )
    first_args = argparse.Namespace(
        role="triage",
        models=["anthropic_cli/claude-sonnet-4-6"],
        judges=["anthropic_cli/claude-sonnet-4-6"],
        suite=str(first_suite_path),
        output_dir=str(out_dir),
    )
    rc1 = benchmark_cli.run_from_args(
        first_args,
        model_client_factory=stub_model_factory,
        judge_client_factory=stub_judge_factory,
        stdout=io.StringIO(),
    )
    assert rc1 == 0
    md_after_first = (out_dir / "report.md").read_text(encoding="utf-8")
    jsonl_after_first = (out_dir / "scores.jsonl").read_text(encoding="utf-8")
    assert "first-only-id-aaa" in md_after_first
    assert "first-only-id-aaa" in jsonl_after_first

    # Second run: 2-entry fixture suite into the SAME output dir.
    second_args = _build_args(fixture_suite_path, out_dir)
    rc2 = benchmark_cli.run_from_args(
        second_args,
        model_client_factory=stub_model_factory,
        judge_client_factory=stub_judge_factory,
        stdout=io.StringIO(),
    )
    assert rc2 == 0
    md_after_second = (out_dir / "report.md").read_text(encoding="utf-8")
    jsonl_after_second = (out_dir / "scores.jsonl").read_text(encoding="utf-8")
    # Second-run content present, first-run id is gone (cleanly overwritten,
    # not appended).
    assert "triage-e2e-001" in md_after_second
    assert "triage-e2e-002" in md_after_second
    assert "first-only-id-aaa" not in md_after_second
    assert "first-only-id-aaa" not in jsonl_after_second
    # JSONL row count reflects second run only: 1 header + 2 rows.
    lines = [ln for ln in jsonl_after_second.split("\n") if ln.strip()]
    assert len(lines) == 3


def test_jsonl_row_count_matches_report_rows(
    fixture_suite_path: Path,
    tmp_path: Path,
    stub_model_factory: Callable[[str], ModelClient],
    stub_judge_factory: Callable[[str], ModelClient],
) -> None:
    """Producer-consumer round-trip: scores.jsonl row count equals the
    BenchmarkReport row count produced by the runner.

    Closes the producer-consumer integration-test gap per code-quality.md
    (the bug lives in the relationship, not in either endpoint).
    """
    from void_furnace.benchmark import run as benchmark_run

    # Build the report directly so we can assert against report.rows.
    suite = yaml.safe_load(fixture_suite_path.read_text(encoding="utf-8"))
    report = benchmark_run(
        role="triage",
        models=["anthropic_cli/claude-sonnet-4-6"],
        judges=["anthropic_cli/claude-sonnet-4-6"],
        suite=suite,
        model_client_factory=stub_model_factory,
        judge_client_factory=stub_judge_factory,
        suite_path=str(fixture_suite_path),
    )

    # Now run end-to-end through the CLI into a clean output dir and
    # assert the row count on disk matches the runner's report.
    out_dir = tmp_path / "out"
    args = _build_args(fixture_suite_path, out_dir)
    benchmark_cli.run_from_args(
        args,
        model_client_factory=stub_model_factory,
        judge_client_factory=stub_judge_factory,
        stdout=io.StringIO(),
    )
    raw = (out_dir / "scores.jsonl").read_text(encoding="utf-8")
    parsed = [json.loads(ln) for ln in raw.split("\n") if ln.strip()]
    row_records = [r for r in parsed if r.get("kind") == "row"]
    assert len(row_records) == len(report.rows)


# ---------------------------------------------------------------------
# Fallback-abort + empty-template abort (measurement-validity rule:
# "fail loud on fallback config"). The benchmark REFUSES to run when
# harness resolution degraded to the R8 fallback snapshot, or when the
# role's resolved prompt template is empty -- either would yield numbers
# indistinguishable from a real run.
# ---------------------------------------------------------------------


def test_run_from_args_aborts_on_fallback_snapshot(
    fixture_suite_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stub_model_factory: Callable[[str], ModelClient],
    stub_judge_factory: Callable[[str], ModelClient],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """VF_HARNESS_DIR pointed at a path with no CURRENT -> harness.current()
    returns the R8 fallback snapshot -> the benchmark aborts non-zero with an
    actionable message and writes NO output files. This is the exact Windows
    failure (VF_REPO_ROOT unset -> repo-root default absent -> fallback served).
    """
    missing = tmp_path / "nonexistent_harness_root"
    monkeypatch.setenv("VF_HARNESS_DIR", str(missing))
    out_dir = tmp_path / "out"
    args = _build_args(fixture_suite_path, out_dir)
    rc = benchmark_cli.run_from_args(
        args,
        model_client_factory=stub_model_factory,
        judge_client_factory=stub_judge_factory,
        stdout=io.StringIO(),
    )
    assert rc == 2
    err = capsys.readouterr().err
    assert "FALLBACK" in err
    assert "VF_REPO_ROOT" in err
    # Aborted BEFORE the sweep -> nothing written.
    assert not out_dir.exists()


def test_cmd_benchmark_aborts_on_fallback_without_touching_real_llm(
    fixture_suite_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The production entry (cmd_benchmark, no injected factories) also aborts
    on the fallback snapshot -- and does so BEFORE run(), so the real model
    factory is never reached (no LLM call, no credentials needed)."""
    missing = tmp_path / "no_harness_here"
    monkeypatch.setenv("VF_HARNESS_DIR", str(missing))
    args = argparse.Namespace(
        role="triage",
        models=["anthropic_cli/claude-sonnet-4-6"],
        judges=["anthropic_cli/claude-sonnet-4-6"],
        suite=str(fixture_suite_path),
        output_dir=str(tmp_path / "out"),
        timeout_s=INVOKE_TIMEOUT_S,
    )
    rc = benchmark_cli.cmd_benchmark(args)
    assert rc == 2
    assert "FALLBACK" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


def test_run_from_args_surfaces_empty_template_as_exit_2(
    fixture_suite_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stub_model_factory: Callable[[str], ModelClient],
    stub_judge_factory: Callable[[str], ModelClient],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A REAL (non-fallback) snapshot whose role prompt is blank: the fallback
    abort must NOT fire (version != fallback), but the empty-template abort
    must -- surfaced as a DISTINCT exit-2 message naming the role."""
    from void_furnace import harness
    from void_furnace.harness.loader import HarnessSnapshot

    snap = HarnessSnapshot(
        version="custom-empty-v",
        prompts={"triage": "", "coder": "c", "critic": "x", "retro": "r"},
    )
    # Patch the shared module attribute -- both cli's fallback check and the
    # runner's prompt resolution read void_furnace.harness.current.
    monkeypatch.setattr(harness, "current", lambda: snap)
    out_dir = tmp_path / "out"
    args = _build_args(fixture_suite_path, out_dir)  # role="triage"
    rc = benchmark_cli.run_from_args(
        args,
        model_client_factory=stub_model_factory,
        judge_client_factory=stub_judge_factory,
        stdout=io.StringIO(),
    )
    assert rc == 2
    err = capsys.readouterr().err
    assert "triage" in err
    assert "EMPTY" in err
    # Distinct from the fallback message.
    assert "FALLBACK" not in err
    assert not out_dir.exists()


def test_run_from_args_surfaces_judge_parse_failure_as_exit_2(
    fixture_suite_path: Path,
    tmp_path: Path,
    stub_model_factory: Callable[[str], ModelClient],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A judge that NEVER emits a parseable SCORE: line trips the post-sweep
    parse-fail-rate gate (Phase CV Step 9, G4). The CLI surfaces it as a
    DISTINCT exit-2 (not a traceback, not a silent 0-mean report) and writes
    NO output files."""

    def broken_judge_factory(spec: str) -> ModelClient:
        return StubClient(provider=spec.split("/", 1)[0], canned_stdout="no score here")

    out_dir = tmp_path / "out"
    args = _build_args(fixture_suite_path, out_dir)
    rc = benchmark_cli.run_from_args(
        args,
        model_client_factory=stub_model_factory,
        judge_client_factory=broken_judge_factory,
        stdout=io.StringIO(),
    )
    assert rc == 2
    err = capsys.readouterr().err
    assert "parse-failure rate" in err
    # Aborted before writing anything (the gate raised out of run()).
    assert not out_dir.exists()


def _parse_benchmark_args(argv: list[str]) -> argparse.Namespace:
    """Build the real benchmark parser + parse ``argv`` (without the leading
    ``benchmark`` subcommand)."""
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers()
    benchmark_cli.register_subparsers(sub)
    return parser.parse_args(["benchmark", *argv])


def test_timeout_s_flag_parses_and_defaults() -> None:
    """--timeout-s parses to an int; omitting it defaults to INVOKE_TIMEOUT_S."""
    base = ["--role", "coder", "--models", "p/m", "--judges", "p/m", "--suite", "x"]
    assert _parse_benchmark_args(base).timeout_s == INVOKE_TIMEOUT_S
    assert _parse_benchmark_args([*base, "--timeout-s", "1200"]).timeout_s == 1200


class _RecordingClient:
    """ModelClient stub that records the ``timeout_s`` it was invoked with."""

    provider = "rec"

    def __init__(self, sink: dict[str, int]) -> None:
        self._sink = sink

    def invoke(
        self,
        role: str,
        prompt: str,
        *,
        assignment: RoleAssignment,
        cwd: Path,
        timeout_s: int,
        run_dir: RunDir | None = None,
        claude_bin: str | None = None,
    ) -> RoleResult:
        self._sink["timeout_s"] = timeout_s
        return RoleResult(
            stdout="ok",
            stderr="",
            exit_code=0,
            duration_s=0.0,
            token_usage=None,
            killed=False,
        )


def test_run_from_args_threads_explicit_timeout_s(
    fixture_suite_path: Path,
    tmp_path: Path,
    stub_judge_factory: Callable[[str], ModelClient],
) -> None:
    """An explicit args.timeout_s reaches the model adapter's invoke()."""
    captured: dict[str, int] = {}
    args = _build_args(fixture_suite_path, tmp_path / "out")
    args.timeout_s = 555
    benchmark_cli.run_from_args(
        args,
        model_client_factory=lambda _spec: _RecordingClient(captured),
        judge_client_factory=stub_judge_factory,
        stdout=io.StringIO(),
    )
    assert captured["timeout_s"] == 555


def test_run_from_args_defaults_timeout_s_when_namespace_omits_it(
    fixture_suite_path: Path,
    tmp_path: Path,
    stub_judge_factory: Callable[[str], ModelClient],
) -> None:
    """A Namespace WITHOUT timeout_s (programmatic callers) falls back to the
    INVOKE_TIMEOUT_S default rather than raising AttributeError."""
    captured: dict[str, int] = {}
    args = _build_args(fixture_suite_path, tmp_path / "out")  # no timeout_s set
    assert not hasattr(args, "timeout_s")
    benchmark_cli.run_from_args(
        args,
        model_client_factory=lambda _spec: _RecordingClient(captured),
        judge_client_factory=stub_judge_factory,
        stdout=io.StringIO(),
    )
    assert captured["timeout_s"] == INVOKE_TIMEOUT_S
