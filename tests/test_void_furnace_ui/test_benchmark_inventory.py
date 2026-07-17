"""Unit tests for ``services.benchmark_inventory`` (Phase M-late ML2 #121).

Coverage:

* Empty ``harness/_tmp/`` -> empty tuple
* Missing ``_tmp/`` entirely -> empty tuple
* One populated ``benchmark-<ts>/`` with valid ``report.md`` -> one
  :class:`BenchmarkRun` with role / models / judges / n_rows /
  mean_score / total_cost / started_at populated from the header.
* One ``compare-<ts>/`` -> :class:`BenchmarkRun` with ``kind="compare"``
  and ``n_rows`` sourced from the ``n_seeds`` field.
* Mixed benchmark + compare -> both surfaced, sorted newest-first.
* Malformed ``report.md`` (no header section) -> record with id +
  kind + mtime-derived ``started_at``; everything else absence-marker.
* Missing ``report.md`` -> same fallback.
* ``limit`` parameter caps results.

The report.md fixtures are produced by the real renderers
(:func:`void_furnace.benchmark.report.render` +
:func:`void_furnace.harness.compare._render_report_md`) where
possible, so the parser is exercised against the producer's actual
output shape (not a hand-stubbed approximation that could drift).
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from void_furnace.benchmark.judge import JudgeScore, JudgeScores
from void_furnace.benchmark.report import render as render_benchmark
from void_furnace.benchmark.runner import BenchmarkReport, BenchmarkRow
from void_furnace.harness.compare import (
    CompareOutcome,
    CompareReport,
    CompareRow,
)
from void_furnace.harness.compare import (
    _render_report_md as render_compare,
)
from void_furnace_ui.services.benchmark_inventory import (
    BenchmarkRun,
    collect_benchmark_runs,
)


def _make_benchmark_report() -> BenchmarkReport:
    """A small but realistic 2-prompt x 2-model benchmark report."""
    judges = ("default", "strict")
    rows = (
        BenchmarkRow(
            prompt_id="p1",
            model="anthropic_cli/claude-sonnet-4-6",
            response="...",
            cost_usd=0.0123,
            latency_s=2.5,
            judge_scores=JudgeScores(
                scores=(
                    JudgeScore(judge="default", score=8.0, rationale="ok"),
                    JudgeScore(judge="strict", score=7.5, rationale="ok"),
                )
            ),
        ),
        BenchmarkRow(
            prompt_id="p1",
            model="ollama/llama3.1:8b",
            response="...",
            cost_usd=0.0001,
            latency_s=5.7,
            judge_scores=JudgeScores(
                scores=(
                    JudgeScore(judge="default", score=5.5, rationale="ok"),
                    JudgeScore(judge="strict", score=4.5, rationale="ok"),
                )
            ),
        ),
        BenchmarkRow(
            prompt_id="p2",
            model="anthropic_cli/claude-sonnet-4-6",
            response="...",
            cost_usd=0.0234,
            latency_s=3.1,
            judge_scores=JudgeScores(
                scores=(
                    JudgeScore(judge="default", score=9.0, rationale="ok"),
                    JudgeScore(judge="strict", score=8.5, rationale="ok"),
                )
            ),
        ),
        BenchmarkRow(
            prompt_id="p2",
            model="ollama/llama3.1:8b",
            response="...",
            cost_usd=0.0,
            latency_s=6.0,
            judge_scores=JudgeScores(
                scores=(
                    JudgeScore(judge="default", score=6.0, rationale="ok"),
                    JudgeScore(judge="strict", score=5.0, rationale="ok"),
                )
            ),
        ),
    )
    return BenchmarkReport(
        role="coder",
        suite_path="src/void_furnace/benchmark/suites/coder.yaml",
        models=("anthropic_cli/claude-sonnet-4-6", "ollama/llama3.1:8b"),
        judges=judges,
        rows=rows,
        timestamp="2026-05-29T20:42:01+00:00",
    )


def _make_compare_report() -> CompareReport:
    """A small 2-seed v1-vs-v2 compare report (non-benchmark mode)."""
    outcome_a_s1 = CompareOutcome(
        pr_merged=True, cost_usd=0.10, duration_s=120.5, response="ok", error=None
    )
    outcome_b_s1 = CompareOutcome(
        pr_merged=False, cost_usd=0.12, duration_s=140.0, response="ok", error=None
    )
    outcome_a_s2 = CompareOutcome(
        pr_merged=True, cost_usd=0.09, duration_s=110.0, response="ok", error=None
    )
    outcome_b_s2 = CompareOutcome(
        pr_merged=True, cost_usd=0.11, duration_s=135.0, response="ok", error=None
    )
    empty_scores = JudgeScores(scores=())
    rows = (
        CompareRow(seed=11, version="v1", outcome=outcome_a_s1, judge_scores=empty_scores),
        CompareRow(seed=11, version="v2", outcome=outcome_b_s1, judge_scores=empty_scores),
        CompareRow(seed=12, version="v1", outcome=outcome_a_s2, judge_scores=empty_scores),
        CompareRow(seed=12, version="v2", outcome=outcome_b_s2, judge_scores=empty_scores),
    )
    return CompareReport(
        version_a="v1",
        version_b="v2",
        seeds=(11, 12),
        target_repo="aberson/void_furnace_calc-compare",
        benchmark=False,
        rows=rows,
        timestamp="2026-05-29T21:00:00+00:00",
        judges=(),
    )


def _seed_benchmark_dir(harness_root: Path, name: str) -> Path:
    """Write a real benchmark report.md under ``_tmp/<name>/``; return the dir."""
    run_dir = harness_root / "_tmp" / name
    run_dir.mkdir(parents=True)
    (run_dir / "report.md").write_text(render_benchmark(_make_benchmark_report()), encoding="utf-8")
    return run_dir


def _seed_compare_dir(harness_root: Path, name: str) -> Path:
    """Write a real compare report.md under ``_tmp/<name>/``; return the dir."""
    run_dir = harness_root / "_tmp" / name
    run_dir.mkdir(parents=True)
    (run_dir / "report.md").write_text(render_compare(_make_compare_report()), encoding="utf-8")
    return run_dir


# ----------------------------------------------------------------------
# Tests
# ----------------------------------------------------------------------


def test_missing_tmp_dir_returns_empty(tmp_path: Path) -> None:
    """``harness/`` with no ``_tmp/`` subdir -> empty tuple."""
    harness = tmp_path / "harness"
    harness.mkdir()
    assert collect_benchmark_runs(harness) == ()


def test_empty_tmp_dir_returns_empty(tmp_path: Path) -> None:
    """``harness/_tmp/`` exists but is empty -> empty tuple."""
    harness = tmp_path / "harness"
    (harness / "_tmp").mkdir(parents=True)
    assert collect_benchmark_runs(harness) == ()


def test_one_benchmark_dir_parsed(tmp_path: Path) -> None:
    """Single populated benchmark dir -> one BenchmarkRun with full fields."""
    harness = tmp_path / "harness"
    _seed_benchmark_dir(harness, "benchmark-1779579750")

    runs = collect_benchmark_runs(harness)

    assert len(runs) == 1
    run = runs[0]
    assert isinstance(run, BenchmarkRun)
    assert run.id == "benchmark-1779579750"
    assert run.kind == "benchmark"
    assert run.role == "coder"
    assert run.models == (
        "anthropic_cli/claude-sonnet-4-6",
        "ollama/llama3.1:8b",
    )
    assert run.judges == ("default", "strict")
    assert run.n_rows == 4
    # mean_score from aggregate: mean of per-model means.
    assert run.mean_score is not None
    assert run.mean_score > 0
    # total_cost sums the per-model aggregate column.
    assert run.total_cost is not None
    assert run.total_cost > 0
    # started_at comes from BenchmarkReport.timestamp (not mtime).
    assert run.started_at == "2026-05-29T20:42:01+00:00"
    assert run.report_path == harness / "_tmp" / "benchmark-1779579750" / "report.md"


def test_one_compare_dir_parsed(tmp_path: Path) -> None:
    """Single populated compare dir -> BenchmarkRun with kind=compare."""
    harness = tmp_path / "harness"
    _seed_compare_dir(harness, "compare-1779579999")

    runs = collect_benchmark_runs(harness)

    assert len(runs) == 1
    run = runs[0]
    assert run.id == "compare-1779579999"
    assert run.kind == "compare"
    # Compare reports have no `role` / `models` rows.
    assert run.role is None
    assert run.models == ()
    # Non-benchmark compare has no judges row, so tuple is empty.
    assert run.judges == ()
    # n_rows pulls from n_seeds for compare.
    assert run.n_rows == 2
    # mean_score column doesn't appear on compare's aggregate.
    assert run.mean_score is None
    # total_cost is present (compare per-version aggregate).
    assert run.total_cost is not None
    assert run.total_cost > 0


def test_mixed_runs_sorted_newest_first(tmp_path: Path) -> None:
    """Mixed benchmark + compare -> both returned, sorted by started_at desc."""
    harness = tmp_path / "harness"
    # Use a synthetic report.md to control timestamp ordering directly.
    older = harness / "_tmp" / "benchmark-1779000000"
    newer = harness / "_tmp" / "compare-1779999999"
    older.mkdir(parents=True)
    newer.mkdir(parents=True)
    (older / "report.md").write_text(
        "# Benchmark report: triage\n\n"
        "## Header\n\n"
        "| field | value |\n"
        "| --- | --- |\n"
        "| role | triage |\n"
        "| timestamp | 2026-05-28T10:00:00+00:00 |\n"
        "| models | a/b |\n"
        "| judges |  |\n"
        "| n_rows | 1 |\n\n"
        "## Per-model aggregate\n\n"
        "| model | n_prompts | mean_score | total_cost | mean_latency | n_errors |\n"
        "| --- | --- | --- | --- | --- | --- |\n"
        "| a/b | 1 | 7.00 | 0.0050 | 1.000 | 0 |\n",
        encoding="utf-8",
    )
    (newer / "report.md").write_text(
        "# Harness compare: v1 vs v2\n\n"
        "## Header\n\n"
        "| field | value |\n"
        "| --- | --- |\n"
        "| version_a | v1 |\n"
        "| version_b | v2 |\n"
        "| target_repo | t/r |\n"
        "| timestamp | 2026-05-29T21:00:00+00:00 |\n"
        "| benchmark | False |\n"
        "| n_seeds | 2 |\n\n"
        "## Per-version aggregate\n\n"
        "| version | n_seeds | n_pr_merged | total_cost | mean_duration | n_errors |\n"
        "| --- | --- | --- | --- | --- | --- |\n"
        "| v1 | 2 | 2 | 0.1900 | 115.250 | 0 |\n"
        "| v2 | 2 | 1 | 0.2300 | 137.500 | 0 |\n",
        encoding="utf-8",
    )

    runs = collect_benchmark_runs(harness)
    assert len(runs) == 2
    assert runs[0].id == "compare-1779999999"
    assert runs[0].kind == "compare"
    assert runs[1].id == "benchmark-1779000000"
    assert runs[1].kind == "benchmark"


def test_malformed_report_md_falls_back_to_mtime(tmp_path: Path) -> None:
    """report.md with no ``## Header`` section -> partial record + mtime."""
    harness = tmp_path / "harness"
    run_dir = harness / "_tmp" / "benchmark-bad"
    run_dir.mkdir(parents=True)
    (run_dir / "report.md").write_text("garbage no header table here", encoding="utf-8")

    runs = collect_benchmark_runs(harness)
    assert len(runs) == 1
    run = runs[0]
    assert run.id == "benchmark-bad"
    assert run.kind == "benchmark"
    assert run.role is None
    assert run.models == ()
    assert run.judges == ()
    assert run.n_rows == 0
    assert run.mean_score is None
    assert run.total_cost is None
    # mtime fallback: should be a parseable ISO string.
    assert run.started_at  # non-empty


def test_missing_report_md_falls_back_to_mtime(tmp_path: Path) -> None:
    """Directory exists with no report.md -> partial record + mtime ISO."""
    harness = tmp_path / "harness"
    run_dir = harness / "_tmp" / "compare-empty"
    run_dir.mkdir(parents=True)
    # No report.md written.

    runs = collect_benchmark_runs(harness)
    assert len(runs) == 1
    run = runs[0]
    assert run.id == "compare-empty"
    assert run.kind == "compare"
    assert run.role is None
    assert run.models == ()
    assert run.judges == ()
    assert run.n_rows == 0
    assert run.mean_score is None
    assert run.total_cost is None
    # The non-existent report.md path is still returned for the page
    # to display (operator can spot "file doesn't exist").
    assert run.report_path == run_dir / "report.md"
    assert run.started_at  # non-empty mtime fallback


def test_limit_caps_results(tmp_path: Path) -> None:
    """When more runs than ``limit`` exist, only the newest ``limit`` are returned."""
    harness = tmp_path / "harness"
    # Seed 5 dirs with descending timestamps so sort + cap is observable.
    for i in range(5):
        run_dir = harness / "_tmp" / f"benchmark-{2026_00_00 + i:08d}"
        run_dir.mkdir(parents=True)
        (run_dir / "report.md").write_text(
            "# Benchmark report: x\n\n"
            "## Header\n\n"
            "| field | value |\n"
            "| --- | --- |\n"
            f"| timestamp | 2026-05-{20 + i:02d}T00:00:00+00:00 |\n"
            "| n_rows | 1 |\n",
            encoding="utf-8",
        )

    capped = collect_benchmark_runs(harness, limit=3)
    assert len(capped) == 3
    # Newest-first means the i=4 dir is first.
    assert capped[0].started_at.startswith("2026-05-24")
    assert capped[2].started_at.startswith("2026-05-22")


def test_non_directory_entries_ignored(tmp_path: Path) -> None:
    """A regular file matching the glob shouldn't be parsed as a run."""
    harness = tmp_path / "harness"
    (harness / "_tmp").mkdir(parents=True)
    # A file (not a directory) matching the glob.
    (harness / "_tmp" / "benchmark-not-a-dir").write_text("stray file", encoding="utf-8")

    runs = collect_benchmark_runs(harness)
    assert runs == ()


def test_mtime_fallback_when_no_timestamp_in_header(tmp_path: Path) -> None:
    """Header without a timestamp row uses directory mtime."""
    harness = tmp_path / "harness"
    run_dir = harness / "_tmp" / "benchmark-no-ts"
    run_dir.mkdir(parents=True)
    (run_dir / "report.md").write_text(
        "# Benchmark report: x\n\n"
        "## Header\n\n"
        "| field | value |\n"
        "| --- | --- |\n"
        "| role | coder |\n"
        "| n_rows | 0 |\n",
        encoding="utf-8",
    )
    # Force a known mtime (1 hour ago) so we can assert it shows up.
    target_mtime = time.time() - 3600
    import os

    os.utime(run_dir, (target_mtime, target_mtime))

    runs = collect_benchmark_runs(harness)
    assert len(runs) == 1
    run = runs[0]
    assert run.role == "coder"
    # started_at should be the mtime-derived ISO string (not empty).
    assert run.started_at
    # And it must be parseable as ISO.
    from datetime import datetime

    parsed = datetime.fromisoformat(run.started_at)
    assert parsed.year == 2026 or parsed.year >= 2024  # sanity: real-ish year


def test_compare_with_synthetic_mean_score_returns_none(tmp_path: Path) -> None:
    """Future-proof: a compare report carrying ``mean_score`` in its aggregate
    table must still yield ``mean_score=None`` on the parsed
    :class:`BenchmarkRun`.

    Today compare's aggregate has no ``mean_score`` column, so the
    parser returns ``None`` "by accident". If a future producer change
    appends ``mean_score`` (e.g. cross-version judge scoring), the
    kind-gate inside ``_parse_aggregate_mean_score`` must drop it so
    compare runs never pollute the benchmark-only ``mean_score`` slot
    on :class:`BenchmarkRun`. This pins the kind-gate behavior.
    """
    harness = tmp_path / "harness"
    cmp_dir = harness / "_tmp" / "compare-with-synthetic-score"
    cmp_dir.mkdir(parents=True)
    # Hand-crafted compare report that includes a (hypothetical) future
    # ``mean_score`` column on the per-version aggregate. If we parsed
    # this naively we'd record mean_score=7.50 on the compare run.
    (cmp_dir / "report.md").write_text(
        "# Harness compare: v1 vs v2\n\n"
        "## Header\n\n"
        "| field | value |\n"
        "| --- | --- |\n"
        "| version_a | v1 |\n"
        "| version_b | v2 |\n"
        "| target_repo | t/r |\n"
        "| timestamp | 2026-05-29T21:00:00+00:00 |\n"
        "| benchmark | False |\n"
        "| n_seeds | 2 |\n\n"
        "## Per-version aggregate\n\n"
        "| version | n_seeds | n_pr_merged | total_cost | mean_score | mean_duration |\n"
        "| --- | --- | --- | --- | --- | --- |\n"
        "| v1 | 2 | 2 | 0.1900 | 7.00 | 115.250 |\n"
        "| v2 | 2 | 1 | 0.2300 | 8.00 | 137.500 |\n",
        encoding="utf-8",
    )

    runs = collect_benchmark_runs(harness)
    assert len(runs) == 1
    run = runs[0]
    assert run.kind == "compare"
    # Kind-gate fires: synthetic mean_score column on compare aggregate
    # is ignored.
    assert run.mean_score is None
    # total_cost is still summed (compare aggregates legitimately carry it).
    assert run.total_cost is not None
    assert run.total_cost == pytest.approx(0.42, abs=0.001)


def test_default_limit_is_twenty(tmp_path: Path) -> None:
    """Calling ``collect_benchmark_runs`` with NO ``limit`` returns at most 20.

    Pins the contract that the function default is the
    ``_DEFAULT_LIMIT=20`` documented in plan §5 (and matches the Health
    + Benchmarks pages' per-render cap). 21 dirs seeded -> 20 returned,
    newest-first means the oldest one is dropped.
    """
    harness = tmp_path / "harness"
    # Seed 21 dirs with strictly increasing timestamps so the newest-20
    # selection is unambiguous.
    for i in range(21):
        run_dir = harness / "_tmp" / f"benchmark-{i:03d}"
        run_dir.mkdir(parents=True)
        (run_dir / "report.md").write_text(
            "# Benchmark report: x\n\n"
            "## Header\n\n"
            "| field | value |\n"
            "| --- | --- |\n"
            # Day-of-month encodes ordering; pad so ISO sort lines up.
            f"| timestamp | 2026-06-{i + 1:02d}T00:00:00+00:00 |\n"
            "| n_rows | 1 |\n",
            encoding="utf-8",
        )

    # No limit argument -- exercises the function default.
    runs = collect_benchmark_runs(harness)
    assert len(runs) == 20
    # Newest-first means i=20 (timestamp 2026-06-21) is first; the
    # dropped entry is i=0 (timestamp 2026-06-01).
    assert runs[0].started_at.startswith("2026-06-21")
    assert runs[-1].started_at.startswith("2026-06-02")
    # i=0 (2026-06-01) is NOT in the result.
    assert not any(r.started_at.startswith("2026-06-01") for r in runs)


def test_sort_stability_when_mtime_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Directories whose ``_mtime_iso`` returns ``""`` sort to the END.

    Empty-string ``started_at`` (the fallback when both
    ``BenchmarkReport.timestamp`` is absent AND ``_mtime_iso`` returns
    ``""`` from a stat failure) compares less-than any populated ISO
    string under reverse sort, so it lands at the tail. The page
    rendering treats ``""`` as ``"—"``, so this also pins the operator's
    expected reading order: dirs we can date come first, undatable dirs
    last.

    Intentional behavior: a stat failure shouldn't promote a phantom run
    above real ones.

    Implementation note: rather than patching ``Path.stat`` (which
    upstream ``is_dir()`` also calls and would short-circuit the parse
    before sorting), we patch the module-level ``_mtime_iso`` to return
    ``""`` for the target directory. This isolates the empty-started_at
    branch the sort cares about.
    """
    harness = tmp_path / "harness"
    # One dir that will have a real timestamp (from report.md header).
    good = harness / "_tmp" / "benchmark-good"
    good.mkdir(parents=True)
    (good / "report.md").write_text(
        "# Benchmark report: x\n\n"
        "## Header\n\n"
        "| field | value |\n"
        "| --- | --- |\n"
        "| timestamp | 2026-05-28T10:00:00+00:00 |\n"
        "| n_rows | 1 |\n",
        encoding="utf-8",
    )
    # One dir with no report.md so the started_at falls back to
    # ``_mtime_iso``; the patch below makes that return ``""``.
    bad = harness / "_tmp" / "benchmark-bad-stat"
    bad.mkdir(parents=True)

    from void_furnace_ui.services import benchmark_inventory as bi

    original_mtime_iso = bi._mtime_iso

    def fake_mtime_iso(path: Path) -> str:
        if path == bad:
            return ""
        return original_mtime_iso(path)

    monkeypatch.setattr(bi, "_mtime_iso", fake_mtime_iso)

    runs = collect_benchmark_runs(harness)
    assert len(runs) == 2
    # Good (datable) first, bad (empty started_at) last under desc sort.
    assert runs[0].id == "benchmark-good"
    assert runs[0].started_at == "2026-05-28T10:00:00+00:00"
    assert runs[-1].id == "benchmark-bad-stat"
    assert runs[-1].started_at == ""
