"""Tests for void_furnace.harness.compare (Phase M Step M10).

A/B comparison drives ``tick_runner`` against a stub so no real ticks
spawn. Two harness fixtures (``v_test_a`` + ``v_test_b``) live under
``tmp_path`` so we exercise the production checkout/restore code without
mutating the shipped ``harness/`` directory. ``v_test_*`` (instead of
``v0`` / ``v1``) keeps these tests independent of the real ones.

The integration entry point is :func:`void_furnace.main.build_parser` so
the test reaches ``compare.run_from_args`` via the same argparse path the
``void_furnace harness compare`` console script uses, per the workspace
``code-quality.md`` § "New components require an integration test
through the production caller".
"""

from __future__ import annotations

import io
import json
import shutil
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from tests.test_benchmark.conftest import StubClient
from void_furnace.config import PRODUCTION_TARGET_REPO
from void_furnace.harness import compare as compare_mod
from void_furnace.harness import loader
from void_furnace.main import build_parser
from void_furnace.models.protocol import ModelClient

_REPO_ROOT = Path(__file__).resolve().parents[2]
_HARNESS_V0 = _REPO_ROOT / "harness" / "v0"

_TEST_TARGET_REPO = "aberson/void_furnace_calc_test"


def _seed_harness_dir(tmp_path: Path) -> Path:
    """Stand up a tmp ``harness/`` with two fork-of-v0 versions on disk.

    Copies the shipped ``harness/v0/`` snapshot twice (into ``v_test_a/``
    and ``v_test_b/``) and points ``CURRENT`` at ``v_test_a``. The fork
    is byte-identical -- compare.run does not inspect prompt contents,
    only the on-disk directory existence + the CURRENT pointer dance.
    """
    harness_dir = tmp_path / "harness"
    shutil.copytree(_HARNESS_V0, harness_dir / "v_test_a")
    shutil.copytree(_HARNESS_V0, harness_dir / "v_test_b")
    (harness_dir / loader.CURRENT_POINTER).write_text("v_test_a\n", encoding="utf-8")
    return harness_dir


@dataclass
class TickCall:
    """One recorded call to the stub tick_runner."""

    version: str
    seed: int
    target_repo: str
    pointer_at_call: str | None


def _build_stub_tick_runner(
    harness_dir: Path,
    *,
    pr_merged_versions: Iterable[str] = ("v_test_b",),
    fail_on: tuple[str, int] | None = None,
) -> tuple[Callable[[str, int, str], compare_mod.CompareOutcome], list[TickCall]]:
    """Return (tick_runner, log).

    ``pr_merged_versions``: each tick under one of these versions reports
    ``pr_merged=True`` so the per-version aggregate row has at least one
    merged PR -- the A/B report's load-bearing column.

    ``fail_on``: when set to ``(version, seed)``, the stub raises
    ``RuntimeError`` for that exact (seed, version) pair. The compare
    loop must catch the exception, record an error row, AND still
    restore the CURRENT pointer on exit.

    The stub also reads ``harness/CURRENT`` at invocation time and
    records its value so tests can assert checkout happened BEFORE the
    tick (not after).
    """
    log: list[TickCall] = []

    def _tick(version: str, seed: int, target_repo: str) -> compare_mod.CompareOutcome:
        pointer = loader.read_current_pointer(harness_dir)
        log.append(
            TickCall(
                version=version,
                seed=seed,
                target_repo=target_repo,
                pointer_at_call=pointer,
            )
        )
        if fail_on is not None and (version, seed) == fail_on:
            raise RuntimeError(f"stub forced failure on {version}/#{seed}")
        return compare_mod.CompareOutcome(
            pr_merged=version in pr_merged_versions,
            cost_usd=0.0125 if version == "v_test_a" else 0.0234,
            duration_s=1.5 if version == "v_test_a" else 2.0,
            response=f"stub tick output for {version} seed #{seed}",
            error=None,
        )

    return _tick, log


def _judge_factory_for_score(score_value: float) -> Callable[[str], ModelClient]:
    """Build a stub judge factory that always emits a parseable SCORE."""

    def _factory(spec: str) -> ModelClient:
        provider = spec.split("/", 1)[0]
        return StubClient(
            provider=provider,
            canned_stdout=(
                f"SCORE: {score_value}\nRATIONALE: stub judge says it's fine. another sentence.\n"
            ),
            canned_usage={
                "input_tokens": 100,
                "output_tokens": 30,
                "cache_read_tokens": 0,
                "source": "claude_json",
            },
        )

    return _factory


# ---------------------------------------------------------------------
# Safety gate
# ---------------------------------------------------------------------


def test_safety_gate_refuses_production_target_repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Passing the production target string MUST refuse with exit 2."""
    harness_dir = _seed_harness_dir(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    parser = build_parser()
    args = parser.parse_args(
        [
            "harness",
            "compare",
            "v_test_a",
            "v_test_b",
            "--seeds",
            "49",
            "--target-repo",
            PRODUCTION_TARGET_REPO,
        ]
    )
    tick, log = _build_stub_tick_runner(harness_dir)
    rc = compare_mod.run_from_args(args, tick_runner=tick)
    assert rc == 2
    err = capsys.readouterr().err
    assert PRODUCTION_TARGET_REPO in err
    assert "refusing" in err.lower()
    assert log == []
    # CURRENT was NOT touched.
    assert loader.read_current_pointer(harness_dir) == "v_test_a", (
        "safety gate must run before any pointer mutation"
    )


def test_safety_gate_refuses_missing_target_repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Argparse rejects --target-repo omission with SystemExit(2)."""
    _seed_harness_dir(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(tmp_path / "harness"))

    parser = build_parser()
    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args(
            [
                "harness",
                "compare",
                "v_test_a",
                "v_test_b",
                "--seeds",
                "49",
            ]
        )
    assert exc_info.value.code == 2
    err = capsys.readouterr().err
    assert "--target-repo" in err


def test_safety_gate_refuses_empty_target_repo_via_run_from_args(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Direct programmatic callers of run_from_args with target_repo=""
    must still hit the safety gate (argparse layer normally enforces
    required=True, but the inner function defends in depth).
    """
    import argparse

    _seed_harness_dir(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(tmp_path / "harness"))

    args = argparse.Namespace(
        version_a="v_test_a",
        version_b="v_test_b",
        seeds=[49],
        target_repo="",
        benchmark=False,
        judges=None,
        dry_run=False,
        output_dir=None,
    )
    rc = compare_mod.run_from_args(args)
    assert rc == 2
    err = capsys.readouterr().err
    assert "--target-repo is required" in err


# ---------------------------------------------------------------------
# Dry-run
# ---------------------------------------------------------------------


def test_dry_run_prints_plan_without_spawning_ticks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--dry-run must NOT call tick_runner and must NOT touch CURRENT."""
    harness_dir = _seed_harness_dir(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    parser = build_parser()
    args = parser.parse_args(
        [
            "harness",
            "compare",
            "v_test_a",
            "v_test_b",
            "--seeds",
            "49,50",
            "--target-repo",
            _TEST_TARGET_REPO,
            "--dry-run",
        ]
    )

    tick, log = _build_stub_tick_runner(harness_dir)
    buf = io.StringIO()
    rc = compare_mod.run_from_args(args, tick_runner=tick, stdout=buf)
    assert rc == 0
    assert log == []
    plan = buf.getvalue()
    assert "plan: compare v_test_a vs v_test_b" in plan
    assert _TEST_TARGET_REPO in plan
    assert "checkout v_test_a + tick on seed #49" in plan
    assert "checkout v_test_b + tick on seed #50" in plan
    assert "dry-run" in plan
    # Pointer untouched.
    assert loader.read_current_pointer(harness_dir) == "v_test_a"


# ---------------------------------------------------------------------
# End-to-end happy path
# ---------------------------------------------------------------------


def test_end_to_end_writes_report_and_scores(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full sweep writes report.md + scores.jsonl with expected shape.

    Exercised via the production argparse entry point (build_parser) so
    the test covers the CLI wiring per code-quality.md "new components
    require an integration test through the production caller".
    """
    harness_dir = _seed_harness_dir(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))
    out_dir = tmp_path / "out"

    parser = build_parser()
    args = parser.parse_args(
        [
            "harness",
            "compare",
            "v_test_a",
            "v_test_b",
            "--seeds",
            "49,50",
            "--target-repo",
            _TEST_TARGET_REPO,
            "--output-dir",
            str(out_dir),
        ]
    )
    tick, log = _build_stub_tick_runner(harness_dir)
    buf = io.StringIO()
    rc = compare_mod.run_from_args(args, tick_runner=tick, stdout=buf)
    assert rc == 0

    # 2 seeds x 2 versions = 4 ticks.
    assert len(log) == 4
    assert [(c.seed, c.version) for c in log] == [
        (49, "v_test_a"),
        (49, "v_test_b"),
        (50, "v_test_a"),
        (50, "v_test_b"),
    ]
    # Every call ran against the test target.
    assert {c.target_repo for c in log} == {_TEST_TARGET_REPO}
    # Each call saw CURRENT already flipped to the matching version.
    assert all(c.pointer_at_call == c.version for c in log)

    # report.md.
    md = (out_dir / "report.md").read_text(encoding="utf-8")
    assert "# Harness compare: v_test_a vs v_test_b" in md
    assert "## Header" in md
    assert "## Per-seed comparison" in md
    assert "## Per-version aggregate" in md
    assert "v_test_a pr_merged" in md
    assert "v_test_b pr_merged" in md
    # 2 seed rows.
    assert "| 49 |" in md
    assert "| 50 |" in md
    # v_test_b is the merging version per default stub config.
    assert " yes |" in md

    # scores.jsonl: 1 header + 4 rows (2 seeds x 2 versions).
    raw = (out_dir / "scores.jsonl").read_text(encoding="utf-8")
    lines = [line for line in raw.split("\n") if line.strip()]
    assert len(lines) == 5
    header = json.loads(lines[0])
    assert header["kind"] == "header"
    assert header["version_a"] == "v_test_a"
    assert header["version_b"] == "v_test_b"
    assert header["n_rows"] == 4
    assert header["target_repo"] == _TEST_TARGET_REPO
    assert header["benchmark"] is False
    rows = [json.loads(line) for line in lines[1:]]
    assert all(r["kind"] == "row" for r in rows)
    seed_version_pairs = {(r["seed"], r["version"]) for r in rows}
    assert seed_version_pairs == {
        (49, "v_test_a"),
        (49, "v_test_b"),
        (50, "v_test_a"),
        (50, "v_test_b"),
    }

    # Summary printed.
    summary = buf.getvalue()
    assert "compare complete" in summary
    assert "4 ticks" in summary


# ---------------------------------------------------------------------
# CURRENT restoration
# ---------------------------------------------------------------------


def test_current_pointer_restored_after_successful_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a clean sweep, CURRENT MUST be restored to its pre-run value."""
    harness_dir = _seed_harness_dir(tmp_path)
    # Operator starts on v_test_a; comparison flips through both and
    # must land back on v_test_a at the end.
    (harness_dir / loader.CURRENT_POINTER).write_text("v_test_a\n", encoding="utf-8")
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    parser = build_parser()
    args = parser.parse_args(
        [
            "harness",
            "compare",
            "v_test_a",
            "v_test_b",
            "--seeds",
            "49",
            "--target-repo",
            _TEST_TARGET_REPO,
            "--output-dir",
            str(tmp_path / "out"),
        ]
    )
    tick, _log = _build_stub_tick_runner(harness_dir)
    rc = compare_mod.run_from_args(args, tick_runner=tick, stdout=io.StringIO())
    assert rc == 0
    assert loader.read_current_pointer(harness_dir) == "v_test_a"


def test_current_pointer_restored_after_forced_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the stub fails mid-loop, the finally arm MUST still restore CURRENT."""
    harness_dir = _seed_harness_dir(tmp_path)
    (harness_dir / loader.CURRENT_POINTER).write_text("v_test_a\n", encoding="utf-8")
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    parser = build_parser()
    args = parser.parse_args(
        [
            "harness",
            "compare",
            "v_test_a",
            "v_test_b",
            "--seeds",
            "49,50",
            "--target-repo",
            _TEST_TARGET_REPO,
            "--output-dir",
            str(tmp_path / "out"),
        ]
    )
    # Force a failure on the SECOND tick (v_test_b, seed=49) so the run
    # is mid-loop when the exception is caught + recorded.
    tick, log = _build_stub_tick_runner(harness_dir, fail_on=("v_test_b", 49))
    rc = compare_mod.run_from_args(args, tick_runner=tick, stdout=io.StringIO())
    # Per-row failures are recorded, not propagated -- sweep completes.
    assert rc == 0
    # All 4 (seed, version) pairs attempted.
    assert len(log) == 4
    # CURRENT restored even though tick_runner raised mid-sweep.
    assert loader.read_current_pointer(harness_dir) == "v_test_a"

    # The failure row carries the error string.
    raw = (tmp_path / "out" / "scores.jsonl").read_text(encoding="utf-8")
    rows = [json.loads(ln) for ln in raw.split("\n") if ln.strip()][1:]
    failed = [r for r in rows if r["seed"] == 49 and r["version"] == "v_test_b"]
    assert len(failed) == 1
    assert failed[0]["error"] is not None
    assert "stub forced failure" in failed[0]["error"]


def test_current_pointer_restored_when_pre_run_pointer_was_absent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No CURRENT pre-run → no CURRENT post-run (cleanup hygiene)."""
    harness_dir = _seed_harness_dir(tmp_path)
    (harness_dir / loader.CURRENT_POINTER).unlink()
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    parser = build_parser()
    args = parser.parse_args(
        [
            "harness",
            "compare",
            "v_test_a",
            "v_test_b",
            "--seeds",
            "49",
            "--target-repo",
            _TEST_TARGET_REPO,
            "--output-dir",
            str(tmp_path / "out"),
        ]
    )
    tick, _log = _build_stub_tick_runner(harness_dir)
    rc = compare_mod.run_from_args(args, tick_runner=tick, stdout=io.StringIO())
    assert rc == 0
    assert not (harness_dir / loader.CURRENT_POINTER).exists()


# ---------------------------------------------------------------------
# --benchmark integration with judges
# ---------------------------------------------------------------------


def test_benchmark_flag_adds_judge_scores_to_rows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--benchmark + --judges scores each row with stub judge output."""
    harness_dir = _seed_harness_dir(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))
    out_dir = tmp_path / "out"

    parser = build_parser()
    args = parser.parse_args(
        [
            "harness",
            "compare",
            "v_test_a",
            "v_test_b",
            "--seeds",
            "49",
            "--target-repo",
            _TEST_TARGET_REPO,
            "--benchmark",
            "--judges",
            "anthropic_cli/claude-sonnet-4-6",
            "--output-dir",
            str(out_dir),
        ]
    )
    tick, _log = _build_stub_tick_runner(harness_dir)
    rc = compare_mod.run_from_args(
        args,
        tick_runner=tick,
        judge_client_factory=_judge_factory_for_score(8.0),
        stdout=io.StringIO(),
    )
    assert rc == 0

    raw = (out_dir / "scores.jsonl").read_text(encoding="utf-8")
    lines = [ln for ln in raw.split("\n") if ln.strip()]
    header = json.loads(lines[0])
    assert header["benchmark"] is True
    assert header["judges"] == ["anthropic_cli/claude-sonnet-4-6"]
    rows = [json.loads(ln) for ln in lines[1:]]
    for row in rows:
        assert row["judge_scores"]["mean"] == 8.0
        assert len(row["judge_scores"]["scores"]) == 1

    md = (out_dir / "report.md").read_text(encoding="utf-8")
    assert "judge_mean" in md
    assert "8.00" in md


def test_benchmark_flag_without_judges_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--benchmark without --judges is a config error (exit 2)."""
    harness_dir = _seed_harness_dir(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    parser = build_parser()
    args = parser.parse_args(
        [
            "harness",
            "compare",
            "v_test_a",
            "v_test_b",
            "--seeds",
            "49",
            "--target-repo",
            _TEST_TARGET_REPO,
            "--benchmark",
            "--output-dir",
            str(tmp_path / "out"),
        ]
    )
    tick, _log = _build_stub_tick_runner(harness_dir)
    rc = compare_mod.run_from_args(args, tick_runner=tick)
    assert rc == 2
    assert "--benchmark requires --judges" in capsys.readouterr().err


# ---------------------------------------------------------------------
# Version-existence gate
# ---------------------------------------------------------------------


def test_missing_version_directory_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Either version not on disk → exit 2 BEFORE any tick spawns."""
    harness_dir = _seed_harness_dir(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    parser = build_parser()
    args = parser.parse_args(
        [
            "harness",
            "compare",
            "v_test_a",
            "vGHOST",
            "--seeds",
            "49",
            "--target-repo",
            _TEST_TARGET_REPO,
            "--output-dir",
            str(tmp_path / "out"),
        ]
    )
    tick, log = _build_stub_tick_runner(harness_dir)
    rc = compare_mod.run_from_args(args, tick_runner=tick)
    assert rc == 2
    assert log == []  # No ticks dispatched.
    err = capsys.readouterr().err
    assert "vGHOST" in err
    # CURRENT untouched.
    assert loader.read_current_pointer(harness_dir) == "v_test_a"


def test_dry_run_rejects_missing_version_before_printing_plan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--dry-run with a typo'd version MUST fail loudly.

    The version-existence check runs BEFORE the dry-run exit so a
    typo'd ``--vA`` does not print a plan listing checkout steps for a
    non-existent version. Operator catches the typo without spending a
    real run to discover it.
    """
    harness_dir = _seed_harness_dir(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    parser = build_parser()
    args = parser.parse_args(
        [
            "harness",
            "compare",
            "v_does_not_exist",
            "v_test_b",
            "--seeds",
            "49",
            "--target-repo",
            _TEST_TARGET_REPO,
            "--dry-run",
        ]
    )
    buf = io.StringIO()
    rc = compare_mod.run_from_args(args, tick_runner=lambda v, s, t: None, stdout=buf)
    assert rc == 2
    err = capsys.readouterr().err
    assert "v_does_not_exist" in err
    # Plan was NOT printed.
    assert "plan: compare" not in buf.getvalue()


# ---------------------------------------------------------------------
# Safety-gate strict-slug validation
# ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "non_slug",
    [
        "https://github.com/aberson/void_furnace_calc",
        "http://github.com/aberson/void_furnace_calc",
        "github.com/aberson/void_furnace_calc",
        "www.github.com/aberson/void_furnace_calc",
        "git@github.com:aberson/void_furnace_calc.git",
        "ssh://git@github.com/aberson/void_furnace_calc.git",
        "aberson/void_furnace_calc/",
        "aberson/void_furnace_calc/issues",
        "aberson",
        "aberson/void_furnace_calc/extra/path",
        "aberson//void_furnace_calc",
        "aberson/void furnace calc",
        "",
    ],
)
def test_safety_gate_rejects_non_slug_forms(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    non_slug: str,
) -> None:
    """Anything that is not a bare ``owner/repo`` slug MUST refuse with exit 2.

    Whack-a-mole on prefix forms (URL schemes, hostnames, SSH, .git
    suffix, trailing path noise) is the audit-fail shape from
    code-quality.md. The structural fix is a strict input validator:
    reject any value that doesn't match the bare slug shape regex
    BEFORE checking against the production target. Operators pasting a
    URL get a clear error message pointing at the canonical slug form.
    """
    harness_dir = _seed_harness_dir(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    import argparse

    args = argparse.Namespace(
        version_a="v_test_a",
        version_b="v_test_b",
        seeds=[49],
        target_repo=non_slug,
        benchmark=False,
        judges=None,
        dry_run=False,
        output_dir=None,
    )
    rc = compare_mod.run_from_args(args)
    assert rc == 2, f"{non_slug!r} bypassed the slug-shape gate"
    err = capsys.readouterr().err.lower()
    if non_slug == "":
        assert "--target-repo is required" in err
    else:
        assert "bare owner/repo slug" in err
    assert loader.read_current_pointer(harness_dir) == "v_test_a"


@pytest.mark.parametrize(
    "dot_git",
    [
        "aberson/void_furnace_calc.git",
        "aberson/void_furnace_calc_test.git",
        "someone/repo.git",
        "aberson/void_furnace_calc.GIT",
        "aberson/void_furnace_calc.Git",
        "aberson/void_furnace_calc.gIt",
    ],
)
def test_safety_gate_rejects_dot_git_suffix_with_dedicated_message(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    dot_git: str,
) -> None:
    """``.git`` suffix passes the slug regex but is rejected with a
    targeted error pointing at the canonical form. Suffix is a common
    paste-from-git-clone artifact; surface it specifically so the
    operator knows what to drop.
    """
    harness_dir = _seed_harness_dir(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    import argparse

    args = argparse.Namespace(
        version_a="v_test_a",
        version_b="v_test_b",
        seeds=[49],
        target_repo=dot_git,
        benchmark=False,
        judges=None,
        dry_run=False,
        output_dir=None,
    )
    rc = compare_mod.run_from_args(args)
    assert rc == 2
    err = capsys.readouterr().err
    assert "Drop the .git suffix" in err
    assert loader.read_current_pointer(harness_dir) == "v_test_a"


def test_safety_gate_strips_whitespace_before_validating(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Whitespace is a paste accident, not malice -- strip before validating.

    The stripped value still has to pass the slug-shape regex and the
    production-target compare, but a leading or trailing space alone
    must not refuse a legitimate test target.
    """
    harness_dir = _seed_harness_dir(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    parser = build_parser()
    args = parser.parse_args(
        [
            "harness",
            "compare",
            "v_test_a",
            "v_test_b",
            "--seeds",
            "49",
            "--target-repo",
            "  aberson/void_furnace_calc_test  ",
            "--output-dir",
            str(tmp_path / "out"),
        ]
    )
    tick, log = _build_stub_tick_runner(harness_dir)
    rc = compare_mod.run_from_args(args, tick_runner=tick, stdout=io.StringIO())
    assert rc == 0, "whitespace-padded slug should strip and pass"
    assert len(log) > 0


@pytest.mark.parametrize(
    "production_variant",
    [
        "aberson/void_furnace_calc",
        "Aberson/void_furnace_calc",
        "ABERSON/VOID_FURNACE_CALC",
        "aBeRsOn/VoId_FuRnAcE_cAlC",
    ],
)
def test_safety_gate_rejects_production_target_after_casefold(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    production_variant: str,
) -> None:
    """Production slug with case variants is refused on the production-target
    check, not the slug-shape check. Each variant passes shape but
    casefold-compares equal to ``PRODUCTION_TARGET_REPO``.
    """
    harness_dir = _seed_harness_dir(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    import argparse

    args = argparse.Namespace(
        version_a="v_test_a",
        version_b="v_test_b",
        seeds=[49],
        target_repo=production_variant,
        benchmark=False,
        judges=None,
        dry_run=False,
        output_dir=None,
    )
    rc = compare_mod.run_from_args(args)
    assert rc == 2, f"{production_variant!r} bypassed the production-target gate"
    err = capsys.readouterr().err.lower()
    assert "refusing" in err
    assert "bare owner/repo slug" not in err, (
        f"{production_variant!r} should have failed the production gate, "
        "not the shape gate (it passes shape, fails content)"
    )
    assert loader.read_current_pointer(harness_dir) == "v_test_a"


@pytest.mark.parametrize(
    "non_production",
    [
        "aberson/void_furnace_calc_test",
        "aberson/void_furnace_calc-staging",
        "aberson/void_furnace_calc_dev",
        "someone/void_furnace_calc",
        "aberson/void-furnace-calc",
        "aberson/void_furnace_calc2",
    ],
)
def test_safety_gate_accepts_legitimate_test_targets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    non_production: str,
) -> None:
    """Bare-slug test targets MUST pass both the shape gate AND the
    production-target gate. No false positives on plausible operator
    inputs.
    """
    harness_dir = _seed_harness_dir(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    parser = build_parser()
    args = parser.parse_args(
        [
            "harness",
            "compare",
            "v_test_a",
            "v_test_b",
            "--seeds",
            "49",
            "--target-repo",
            non_production,
            "--output-dir",
            str(tmp_path / f"out-{hash(non_production) & 0xFFFF}"),
        ]
    )
    tick, log = _build_stub_tick_runner(harness_dir)
    rc = compare_mod.run_from_args(args, tick_runner=tick, stdout=io.StringIO())
    assert rc == 0, f"{non_production!r} was wrongly refused by the safety gate"
    assert len(log) > 0


# ---------------------------------------------------------------------
# Pre-sweep pointer-read safety
# ---------------------------------------------------------------------


def test_pre_sweep_pointer_read_oserror_does_not_destroy_current(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OSError on pre-sweep pointer read must NOT lead to unlink in finally.

    Simulates a transient FS error: ``read_current_pointer_strict``
    monkey-patched to raise OSError once. The pointer file exists on
    disk -- the previous implementation collapsed the OSError into a
    ``None`` "saved" value, then the finally arm ``pointer.unlink()``'d
    the operator's real CURRENT.

    Contract: when the pre-sweep read errors AND the file exists, the
    finally arm leaves the last-checked-out version in place (logged
    loudly) rather than silently destroying anything.
    """
    harness_dir = _seed_harness_dir(tmp_path)
    (harness_dir / loader.CURRENT_POINTER).write_text("v_test_a\n", encoding="utf-8")
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    real_strict = loader.read_current_pointer_strict

    def _raising(root: Path) -> str | None:
        # Patch raises ONLY for our harness root, so the loader's own
        # tests (if any indirect) are not affected.
        if root == harness_dir:
            raise OSError("simulated transient pre-sweep read failure")
        return real_strict(root)

    monkeypatch.setattr(loader, "read_current_pointer_strict", _raising)

    parser = build_parser()
    args = parser.parse_args(
        [
            "harness",
            "compare",
            "v_test_a",
            "v_test_b",
            "--seeds",
            "49",
            "--target-repo",
            _TEST_TARGET_REPO,
            "--output-dir",
            str(tmp_path / "out"),
        ]
    )
    tick, _log = _build_stub_tick_runner(harness_dir)
    rc = compare_mod.run_from_args(args, tick_runner=tick, stdout=io.StringIO())
    assert rc == 0
    # POINTER STILL EXISTS. The exact value is whichever version the
    # sweep last checked out (v_test_b for seed 49) -- the
    # safety contract is "do not destroy", not "restore to vA".
    pointer = harness_dir / loader.CURRENT_POINTER
    assert pointer.exists(), "OSError on pre-sweep read MUST NOT lead to unlink"
    last_value = pointer.read_text(encoding="utf-8").strip()
    assert last_value in ("v_test_a", "v_test_b")


# ---------------------------------------------------------------------
# Restore-failure exception chaining
# ---------------------------------------------------------------------


def test_restore_failure_does_not_mask_original_exception(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failure inside ``_restore_pointer`` MUST NOT replace the in-flight
    exception. The original exception propagates; the restoration
    failure is logged but suppressed.
    """
    harness_dir = _seed_harness_dir(tmp_path)
    (harness_dir / loader.CURRENT_POINTER).write_text("v_test_a\n", encoding="utf-8")
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    # Force `_checkout_pointer` to raise on its SECOND call so the
    # exception propagates out of the per-seed loop instead of being
    # caught by the tick wrapper.
    call_count = {"n": 0}
    real_checkout = compare_mod._checkout_pointer

    def _flaky_checkout(version: str) -> None:
        call_count["n"] += 1
        if call_count["n"] == 2:
            raise RuntimeError("simulated mid-sweep checkout failure")
        real_checkout(version)

    monkeypatch.setattr(compare_mod, "_checkout_pointer", _flaky_checkout)

    # Force the restoration step to ALSO fail. The contract: original
    # RuntimeError propagates; restoration failure is logged only.
    def _failing_restore(saved: str | None, absent: bool) -> None:
        raise OSError("simulated restore failure on top of original error")

    monkeypatch.setattr(compare_mod, "_restore_pointer", _failing_restore)

    tick, _log = _build_stub_tick_runner(harness_dir)
    with pytest.raises(RuntimeError, match="simulated mid-sweep checkout failure"):
        compare_mod.run(
            version_a="v_test_a",
            version_b="v_test_b",
            seeds=[49],
            target_repo=_TEST_TARGET_REPO,
            tick_runner=tick,
        )


def test_restore_failure_re_raises_when_no_original_exception(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the sweep completed cleanly but restoration fails, the OSError
    from restoration IS the only failure mode -- re-raise it so the
    operator notices (rather than silently losing the restore).
    """
    harness_dir = _seed_harness_dir(tmp_path)
    (harness_dir / loader.CURRENT_POINTER).write_text("v_test_a\n", encoding="utf-8")
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    def _failing_restore(saved: str | None, absent: bool) -> None:
        raise OSError("simulated restore failure on clean sweep")

    monkeypatch.setattr(compare_mod, "_restore_pointer", _failing_restore)

    tick, _log = _build_stub_tick_runner(harness_dir)
    with pytest.raises(OSError, match="simulated restore failure on clean sweep"):
        compare_mod.run(
            version_a="v_test_a",
            version_b="v_test_b",
            seeds=[49],
            target_repo=_TEST_TARGET_REPO,
            tick_runner=tick,
        )


# ---------------------------------------------------------------------
# Try/finally exception-propagation path
# ---------------------------------------------------------------------


def test_current_pointer_restored_when_checkout_raises_mid_sweep(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exception escapes the per-tick try/except; finally still restores.

    Raises in ``_checkout_pointer`` (which is OUTSIDE the per-tick
    except, where stub failures are swallowed) so the finally arm
    runs via exception propagation. Asserts CURRENT pointer is still
    restored along that code path.
    """
    harness_dir = _seed_harness_dir(tmp_path)
    (harness_dir / loader.CURRENT_POINTER).write_text("v_test_a\n", encoding="utf-8")
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    call_count = {"n": 0}
    real_checkout = compare_mod._checkout_pointer

    def _flaky_checkout(version: str) -> None:
        call_count["n"] += 1
        if call_count["n"] == 2:
            raise RuntimeError("simulated mid-sweep checkout failure")
        real_checkout(version)

    monkeypatch.setattr(compare_mod, "_checkout_pointer", _flaky_checkout)

    tick, _log = _build_stub_tick_runner(harness_dir)
    with pytest.raises(RuntimeError, match="simulated mid-sweep checkout failure"):
        compare_mod.run(
            version_a="v_test_a",
            version_b="v_test_b",
            seeds=[49],
            target_repo=_TEST_TARGET_REPO,
            tick_runner=tick,
        )
    # CURRENT restored via the exception-propagation path of finally.
    assert loader.read_current_pointer(harness_dir) == "v_test_a"


# ---------------------------------------------------------------------
# Output-dir collision guard
# ---------------------------------------------------------------------


def test_output_dir_collision_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Operator-supplied --output-dir pointing at existing dir → exit 2.

    Prevents accidentally clobbering a previous compare's report.md +
    scores.jsonl when the operator forgets to clean up between runs.
    """
    harness_dir = _seed_harness_dir(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))
    out_dir = tmp_path / "out"
    out_dir.mkdir()  # Pre-existing directory.

    parser = build_parser()
    args = parser.parse_args(
        [
            "harness",
            "compare",
            "v_test_a",
            "v_test_b",
            "--seeds",
            "49",
            "--target-repo",
            _TEST_TARGET_REPO,
            "--output-dir",
            str(out_dir),
        ]
    )
    tick, log = _build_stub_tick_runner(harness_dir)
    rc = compare_mod.run_from_args(args, tick_runner=tick)
    assert rc == 2
    err = capsys.readouterr().err
    assert "already exists" in err
    assert str(out_dir) in err
    # No ticks ran -- the gate fires pre-sweep.
    assert log == []


# ---------------------------------------------------------------------
# Telemetry extraction (default tick runner)
# ---------------------------------------------------------------------


def _make_fake_orchestrator_module(
    runs_dir: Path,
    ticks_path: Path,
    cost_ledger_path: Path,
    *,
    fake_run_id: str = "01XXXXXXXXXXXXXXXXXXXXXXXX",
    pr_merged: bool = True,
    usd_signal: float = 0.0125,
    rc: int = 0,
) -> Any:
    """Return a fake ``tick_for_issue`` callable that writes fixture telemetry.

    Production ``tick_for_issue`` writes one row to ``ticks.jsonl`` + N
    rows to ``cost_ledger.jsonl`` tagged with the run_id. The fake
    mirrors that contract using fixture values so the extraction code
    in ``_default_tick_runner`` reads back known content.
    """

    def _tick(config_in: Any, issue_number: int) -> tuple[int, str, str | None]:
        # Write a ticks.jsonl row matching the auto-merge + dispatched +
        # auto_merge_outcome="MERGED" signal `_extract_pr_merged` scans
        # for. Non-merged fixture writes "implement" so the action gate
        # alone rejects the row (no auto_merge_outcome stamped).
        ticks_path.parent.mkdir(parents=True, exist_ok=True)
        with ticks_path.open("a", encoding="utf-8") as fh:
            row: dict[str, Any] = {
                "ts": "2026-05-29T00:00:00+00:00",
                "action": "auto-merge" if pr_merged else "implement",
                "decision": "dispatched",
                "duration_ms": 4200,
                "issue_number": issue_number,
                "run_id": fake_run_id,
            }
            if pr_merged:
                row["auto_merge_outcome"] = "MERGED"
            fh.write(json.dumps(row) + "\n")

        # Write one cost_ledger row tagged with the run_id.
        cost_ledger_path.parent.mkdir(parents=True, exist_ok=True)
        with cost_ledger_path.open("a", encoding="utf-8") as fh:
            row = {
                "ts": "2026-05-29T00:00:00+00:00",
                "run_id": fake_run_id,
                "role": "coder",
                "provider": "anthropic_cli",
                "model_id": "claude-sonnet-4-6",
                "input_tokens": 100,
                "output_tokens": 50,
                "usd_signal": usd_signal,
            }
            fh.write(json.dumps(row) + "\n")
        return rc, fake_run_id, None

    return _tick


def test_default_tick_runner_extracts_pr_merged_and_cost_from_telemetry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_default_tick_runner reads pr_merged / cost from production telemetry.

    Bypasses real ``orchestrator.tick_for_issue`` via monkeypatch -- the
    fake writes fixture ticks.jsonl + cost_ledger rows that the
    extraction code under test reads back.
    """
    state_dir = tmp_path / "state"
    runs_dir = tmp_path / "runs"
    telemetry_dir = tmp_path / "telemetry"
    lock_dir = tmp_path / "lock"
    state_dir.mkdir()
    runs_dir.mkdir()
    telemetry_dir.mkdir()
    lock_dir.mkdir()

    monkeypatch.setenv("VF_STATE_DIR", str(state_dir))
    monkeypatch.setenv("VF_RUNS_DIR", str(runs_dir))
    monkeypatch.setenv("VF_TELEMETRY_DIR", str(telemetry_dir))
    monkeypatch.setenv("VF_LOCK_DIR", str(lock_dir))
    monkeypatch.setenv("VF_TARGET_REPO", "aberson/void_furnace_calc_test")

    from void_furnace import orchestrator as orch_mod

    fake_tick = _make_fake_orchestrator_module(
        runs_dir,
        telemetry_dir / "ticks.jsonl",
        telemetry_dir / "cost_ledger.jsonl",
        fake_run_id="01TESTPRMERGEDTRUE0000000",
        pr_merged=True,
        usd_signal=0.0125,
        rc=0,
    )
    monkeypatch.setattr(orch_mod, "tick_for_issue", fake_tick)

    outcome = compare_mod._default_tick_runner("v_test_a", 49, "aberson/void_furnace_calc_test")
    assert outcome.error is None
    assert outcome.pr_merged is True
    assert outcome.cost_usd == pytest.approx(0.0125)
    assert outcome.duration_s >= 0.0
    assert "run_id=01TESTPRMERGEDTRUE0000000" in outcome.response


def test_default_tick_runner_pr_merged_false_when_no_auto_merge_row(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the tick action is not 'auto-merge', pr_merged is False."""
    state_dir = tmp_path / "state"
    runs_dir = tmp_path / "runs"
    telemetry_dir = tmp_path / "telemetry"
    lock_dir = tmp_path / "lock"
    for d in (state_dir, runs_dir, telemetry_dir, lock_dir):
        d.mkdir()
    monkeypatch.setenv("VF_STATE_DIR", str(state_dir))
    monkeypatch.setenv("VF_RUNS_DIR", str(runs_dir))
    monkeypatch.setenv("VF_TELEMETRY_DIR", str(telemetry_dir))
    monkeypatch.setenv("VF_LOCK_DIR", str(lock_dir))
    monkeypatch.setenv("VF_TARGET_REPO", "aberson/void_furnace_calc_test")

    from void_furnace import orchestrator as orch_mod

    fake_tick = _make_fake_orchestrator_module(
        runs_dir,
        telemetry_dir / "ticks.jsonl",
        telemetry_dir / "cost_ledger.jsonl",
        fake_run_id="01TESTNOTMERGEDXXXXXXXXXX",
        pr_merged=False,
        usd_signal=0.0089,
        rc=0,
    )
    monkeypatch.setattr(orch_mod, "tick_for_issue", fake_tick)

    outcome = compare_mod._default_tick_runner("v_test_b", 50, "aberson/void_furnace_calc_test")
    assert outcome.error is None
    assert outcome.pr_merged is False
    assert outcome.cost_usd == pytest.approx(0.0089)


def test_compare_cli_via_default_tick_runner_writes_telemetry_rows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end test exercising compare's CLI surface WITHOUT a stub
    tick_runner -- proves the production caller path
    (run_from_args → _default_tick_runner → tick_for_issue) wires the
    telemetry extraction through to report.md / scores.jsonl rows.

    Per workspace ``code-quality.md`` § "New components require an
    integration test through the production caller".
    """
    harness_dir = _seed_harness_dir(tmp_path)
    state_dir = tmp_path / "state"
    runs_dir = tmp_path / "runs"
    telemetry_dir = tmp_path / "telemetry"
    lock_dir = tmp_path / "lock"
    for d in (state_dir, runs_dir, telemetry_dir, lock_dir):
        d.mkdir()
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))
    monkeypatch.setenv("VF_STATE_DIR", str(state_dir))
    monkeypatch.setenv("VF_RUNS_DIR", str(runs_dir))
    monkeypatch.setenv("VF_TELEMETRY_DIR", str(telemetry_dir))
    monkeypatch.setenv("VF_LOCK_DIR", str(lock_dir))
    monkeypatch.setenv("VF_TARGET_REPO", "aberson/void_furnace_calc_test")

    # Per-call run_id so each (seed, version) gets distinct telemetry
    # rows -- otherwise all 4 ticks aggregate into one shared row.
    call_state = {"n": 0}

    from void_furnace import orchestrator as orch_mod

    def _flaky_tick(config_in: Any, issue_number: int) -> tuple[int, str, str | None]:
        call_state["n"] += 1
        run_id = f"01TESTRUNID{call_state['n']:0>15}"
        # Make seed 49 merge, seed 50 not.
        pr_merged = issue_number == 49
        cost = 0.011 if pr_merged else 0.022
        ticks_path = telemetry_dir / "ticks.jsonl"
        cost_path = telemetry_dir / "cost_ledger.jsonl"
        row: dict[str, Any] = {
            "ts": "2026-05-29T00:00:00+00:00",
            "action": "auto-merge" if pr_merged else "implement",
            "decision": "dispatched",
            "duration_ms": 1234,
            "issue_number": issue_number,
            "run_id": run_id,
        }
        if pr_merged:
            row["auto_merge_outcome"] = "MERGED"
        with ticks_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")
        with cost_path.open("a", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "ts": "2026-05-29T00:00:00+00:00",
                        "run_id": run_id,
                        "role": "coder",
                        "provider": "anthropic_cli",
                        "model_id": "claude-sonnet-4-6",
                        "input_tokens": 100,
                        "output_tokens": 50,
                        "usd_signal": cost,
                    }
                )
                + "\n"
            )
        return 0, run_id, None

    monkeypatch.setattr(orch_mod, "tick_for_issue", _flaky_tick)

    out_dir = tmp_path / "out"
    parser = build_parser()
    args = parser.parse_args(
        [
            "harness",
            "compare",
            "v_test_a",
            "v_test_b",
            "--seeds",
            "49,50",
            "--target-repo",
            "aberson/void_furnace_calc_test",
            "--output-dir",
            str(out_dir),
        ]
    )
    # tick_runner=None forces _default_tick_runner (production path).
    rc = compare_mod.run_from_args(args, tick_runner=None, stdout=io.StringIO())
    assert rc == 0

    raw = (out_dir / "scores.jsonl").read_text(encoding="utf-8")
    rows = [json.loads(ln) for ln in raw.split("\n") if ln.strip()][1:]  # skip header
    # Every row's pr_merged + cost_usd must come from extraction of the
    # fake-tick's telemetry rows, not from defaults.
    by_seed: dict[int, list[dict[str, Any]]] = {}
    for r in rows:
        by_seed.setdefault(r["seed"], []).append(r)
    # Seed 49 ticks merged; seed 50 ticks did not.
    for r in by_seed[49]:
        assert r["pr_merged"] is True, f"seed 49 row missing pr_merged: {r}"
        assert r["cost_usd"] == pytest.approx(0.011)
    for r in by_seed[50]:
        assert r["pr_merged"] is False
        assert r["cost_usd"] == pytest.approx(0.022)

    # And report.md reflects them.
    md = (out_dir / "report.md").read_text(encoding="utf-8")
    assert " yes |" in md  # at least one merged signal.
    assert "0.0110" in md or "0.0220" in md


# ---------------------------------------------------------------------
# scores.jsonl NaN/Inf rejection
# ---------------------------------------------------------------------


def test_scores_jsonl_rejects_nan_cost(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """allow_nan=False guards downstream strict-JSON parsers.

    A degenerate tick that produces ``cost_usd=nan`` would otherwise
    serialize as a literal ``NaN`` token in the JSONL output, which
    breaks jq + JavaScript's JSON.parse + Python's json with
    parse_constant.
    """
    import math

    harness_dir = _seed_harness_dir(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    def _nan_tick(version: str, seed: int, target_repo: str) -> compare_mod.CompareOutcome:
        return compare_mod.CompareOutcome(
            pr_merged=False,
            cost_usd=math.nan,
            duration_s=1.0,
            response="bad",
            error=None,
        )

    parser = build_parser()
    args = parser.parse_args(
        [
            "harness",
            "compare",
            "v_test_a",
            "v_test_b",
            "--seeds",
            "49",
            "--target-repo",
            _TEST_TARGET_REPO,
            "--output-dir",
            str(tmp_path / "out"),
        ]
    )
    with pytest.raises(ValueError, match="(?i)nan"):
        compare_mod.run_from_args(args, tick_runner=_nan_tick, stdout=io.StringIO())


# ---------------------------------------------------------------------
# auto_merge_outcome plumbing -> pr_merged extraction
# ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("outcome", "expected_merged"),
    [
        ("MERGED", True),
        ("ALREADY_MERGED_NOOP", False),
        ("CI_PENDING_NOOP", False),
        ("REVERTED_TO_NEEDS_FIX", False),
        ("MERGE_FAIL", False),
    ],
)
def test_extract_pr_merged_only_true_when_outcome_is_merged(
    tmp_path: Path, outcome: str, expected_merged: bool
) -> None:
    """``pr_merged`` reads True iff ``auto_merge_outcome == "MERGED"``.

    The auto_merge workflow returns one of five outcomes. Only MERGED
    represents a successful squash-merge; the other four are no-ops or
    reverts. The extractor must filter on the literal so a
    CI_PENDING_NOOP / REVERTED_TO_NEEDS_FIX / MERGE_FAIL row does not
    silently inflate the A/B report's merged column.
    """
    ticks_path = tmp_path / "ticks.jsonl"
    run_id = "01TESTAMSCAN0000000000000"
    row = {
        "ts": "2026-05-29T00:00:00+00:00",
        "action": "auto-merge",
        "decision": "dispatched",
        "duration_ms": 4200,
        "issue_number": 49,
        "run_id": run_id,
        "auto_merge_outcome": outcome,
    }
    ticks_path.write_text(json.dumps(row) + "\n", encoding="utf-8")

    assert compare_mod._extract_pr_merged(ticks_path, run_id, 49) is expected_merged


def test_extract_pr_merged_false_when_auto_merge_outcome_absent(tmp_path: Path) -> None:
    """Missing ``auto_merge_outcome`` -> pr_merged=False (fail-closed).

    Rows written before the outcome field landed (or non-auto-merge
    actions mistakenly tagged) MUST NOT be treated as successful merges.
    The extractor returns False so an absent field never silently
    inflates the merged count.
    """
    ticks_path = tmp_path / "ticks.jsonl"
    run_id = "01TESTPREFEATURE000000000"
    row = {
        "ts": "2026-05-29T00:00:00+00:00",
        "action": "auto-merge",
        "decision": "dispatched",
        "duration_ms": 4200,
        "issue_number": 49,
        "run_id": run_id,
    }
    ticks_path.write_text(json.dumps(row) + "\n", encoding="utf-8")

    assert compare_mod._extract_pr_merged(ticks_path, run_id, 49) is False


# ---------------------------------------------------------------------
# Pinned-tick skip-reason propagation
# ---------------------------------------------------------------------


def _build_stub_gh_for_pin(
    issue_state: str = "OPEN",
    issue_labels: tuple[str, ...] = (),
    pr_for_issue: dict[str, Any] | None = None,
) -> Any:
    """Return a fake ``gh`` module exposing the surfaces ``_pick_action_for_issue`` reads."""

    class _StubGh:
        @staticmethod
        def get_issue(repo: str, issue_number: int) -> dict[str, Any]:
            return {
                "number": issue_number,
                "state": issue_state,
                "labels": [{"name": name} for name in issue_labels],
            }

        @staticmethod
        def get_pr_for_issue(repo: str, issue_number: int) -> dict[str, Any] | None:
            return pr_for_issue

    return _StubGh


def test_pick_action_for_issue_skips_when_needs_human_label_present() -> None:
    """An escalated issue MUST yield ``(None, PINNED_SKIP_ESCALATED)``.

    Mirrors the unpinned picker's bug-#51 filter: the recovery sweep
    can label a stuck issue ``factory:needs-human``; a pinned tick MUST
    NOT override the decision by re-dispatching.
    """
    from void_furnace import labels as labels_mod
    from void_furnace import orchestrator as orch_mod

    gh_stub = _build_stub_gh_for_pin(
        issue_state="OPEN",
        issue_labels=(labels_mod.NEEDS_HUMAN, labels_mod.IN_PROGRESS),
    )
    action, skip_reason = orch_mod._pick_action_for_issue(gh_stub, "aberson/test", 49)
    assert action is None
    assert skip_reason == orch_mod.PINNED_SKIP_ESCALATED


def test_pick_action_for_issue_skips_when_issue_closed() -> None:
    """A closed issue yields ``(None, PINNED_SKIP_CLOSED)``."""
    from void_furnace import orchestrator as orch_mod

    gh_stub = _build_stub_gh_for_pin(issue_state="CLOSED")
    action, skip_reason = orch_mod._pick_action_for_issue(gh_stub, "aberson/test", 49)
    assert action is None
    assert skip_reason == orch_mod.PINNED_SKIP_CLOSED


def test_pick_action_for_issue_skips_when_no_qualifying_label() -> None:
    """An open issue with no recognizable label -> PINNED_SKIP_NOT_RUNNABLE."""
    from void_furnace import orchestrator as orch_mod

    gh_stub = _build_stub_gh_for_pin(issue_state="OPEN", issue_labels=())
    action, skip_reason = orch_mod._pick_action_for_issue(gh_stub, "aberson/test", 49)
    assert action is None
    assert skip_reason == orch_mod.PINNED_SKIP_NOT_RUNNABLE


def test_pick_action_for_issue_returns_action_when_runnable() -> None:
    """An accepted issue with no PR yields an ``implement`` action and no skip reason."""
    from void_furnace import labels as labels_mod
    from void_furnace import orchestrator as orch_mod

    gh_stub = _build_stub_gh_for_pin(
        issue_state="OPEN",
        issue_labels=(labels_mod.ACCEPTED,),
        pr_for_issue=None,
    )
    action, skip_reason = orch_mod._pick_action_for_issue(gh_stub, "aberson/test", 49)
    assert action is not None
    assert action.kind == "implement"
    assert action.issue_number == 49
    assert skip_reason is None


@pytest.mark.parametrize(
    ("fake_skip_reason", "expected_error"),
    [
        ("pinned-issue-escalated", "pinned-issue-escalated"),
        ("pinned-issue-not-runnable", "pinned-issue-not-runnable"),
        ("pinned-issue-closed", "pinned-issue-closed"),
        ("orchestrator-locked", "orchestrator-locked"),
    ],
)
def test_default_tick_runner_surfaces_skip_reason_as_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_skip_reason: str,
    expected_error: str,
) -> None:
    """When ``tick_for_issue`` returns a skip_reason, compare surfaces it as ``error``.

    The compare row's ``error`` column is the operator's signal for
    "tick did not actually run a productive workflow". Without this
    plumbing, every silent-no-op path (AlreadyRunning, pinned-issue-*)
    looks identical to "tick ran cleanly, didn't merge".
    """
    state_dir = tmp_path / "state"
    runs_dir = tmp_path / "runs"
    telemetry_dir = tmp_path / "telemetry"
    lock_dir = tmp_path / "lock"
    for d in (state_dir, runs_dir, telemetry_dir, lock_dir):
        d.mkdir()
    monkeypatch.setenv("VF_STATE_DIR", str(state_dir))
    monkeypatch.setenv("VF_RUNS_DIR", str(runs_dir))
    monkeypatch.setenv("VF_TELEMETRY_DIR", str(telemetry_dir))
    monkeypatch.setenv("VF_LOCK_DIR", str(lock_dir))
    monkeypatch.setenv("VF_TARGET_REPO", "aberson/void_furnace_calc_test")

    from void_furnace import orchestrator as orch_mod

    def _stub_tick(config_in: Any, issue_number: int) -> tuple[int, str, str | None]:
        return 0, "01TESTSKIPREASON00000000X", fake_skip_reason

    monkeypatch.setattr(orch_mod, "tick_for_issue", _stub_tick)

    outcome = compare_mod._default_tick_runner("v_test_a", 49, "aberson/void_furnace_calc_test")
    assert outcome.error == expected_error
    assert outcome.pr_merged is False
