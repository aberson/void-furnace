"""AppTest for the Benchmarks page (Phase M-late ML2 #121).

Mirrors the in-process AppTest pattern used by
``test_health_pause_resume.py`` -- ``AppTest.from_file`` against the
page module, with ``VF_HARNESS_DIR`` pointed at a tmp_path-backed
substrate so the test never reaches the real ``harness/_tmp/``.

Coverage:

* Empty ``harness/_tmp/`` -> empty-state caption renders + dataframe
  does NOT render.
* Populated ``harness/_tmp/benchmark-<ts>/`` -> dataframe element
  renders with the expected row(s) and the empty-state caption is
  absent.
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("streamlit")

from streamlit.testing.v1 import AppTest  # noqa: E402

_BENCHMARKS_PAGE = (
    Path(__file__).resolve().parent.parent.parent
    / "src"
    / "void_furnace_ui"
    / "pages"
    / "3_Benchmarks.py"
)


def _install_harness_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point ``VF_HARNESS_DIR`` at ``tmp_path/harness`` and return it.

    The page's ``main()`` calls ``harness_root()`` which honors
    ``VF_HARNESS_DIR`` first per ``loader.py:125``. Without this
    monkeypatch the page would reach for
    ``/home/factory/void_furnace/harness`` which doesn't exist on the
    test host (clean degrade — but we also want to exercise the
    populated path).
    """
    harness_dir = tmp_path / "harness"
    harness_dir.mkdir()
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))
    return harness_dir


def test_benchmarks_page_renders_empty_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No ``_tmp/`` subdir -> empty-state caption renders + no dataframe."""
    _install_harness_dir(monkeypatch, tmp_path)

    at = AppTest.from_file(str(_BENCHMARKS_PAGE), default_timeout=10)
    at.run()

    assert not at.exception
    titles = [t.value for t in at.title]
    assert "Benchmarks" in titles
    subheaders = [s.value for s in at.subheader]
    assert "Recent benchmark + compare runs" in subheaders
    captions = [c.value for c in at.caption]
    assert any("No benchmark or compare runs yet" in c for c in captions)
    # Dataframe NOT rendered for the empty path.
    assert len(at.dataframe) == 0


def test_benchmarks_page_renders_populated_dataframe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One populated ``benchmark-<ts>/`` -> dataframe renders one row."""
    harness_dir = _install_harness_dir(monkeypatch, tmp_path)
    # Synthesize a minimal-but-real benchmark report.md.
    run_dir = harness_dir / "_tmp" / "benchmark-1779579750"
    run_dir.mkdir(parents=True)
    (run_dir / "report.md").write_text(
        "# Benchmark report: coder\n\n"
        "## Header\n\n"
        "| field | value |\n"
        "| --- | --- |\n"
        "| role | coder |\n"
        "| suite | suites/coder.yaml |\n"
        "| timestamp | 2026-05-29T20:42:01+00:00 |\n"
        "| models | anthropic_cli/claude-sonnet-4-6 |\n"
        "| judges | default |\n"
        "| n_rows | 2 |\n\n"
        "## Per-model aggregate\n\n"
        "| model | n_prompts | mean_score | total_cost | mean_latency | n_errors |\n"
        "| --- | --- | --- | --- | --- | --- |\n"
        "| anthropic_cli/claude-sonnet-4-6 | 2 | 8.50 | 0.0500 | 2.500 | 0 |\n",
        encoding="utf-8",
    )

    at = AppTest.from_file(str(_BENCHMARKS_PAGE), default_timeout=10)
    at.run()

    assert not at.exception
    # Dataframe rendered with one row.
    assert len(at.dataframe) == 1
    df = at.dataframe[0].value
    rows = df.to_dict(orient="records")
    assert len(rows) == 1
    row = rows[0]
    assert row["kind"] == "benchmark"
    assert row["role"] == "coder"
    assert "anthropic_cli/claude-sonnet-4-6" in row["models"]
    assert row["n_rows"] == 2
    # mean_score formatted to 2 decimals.
    assert row["mean_score"] == "8.50"
    # total_cost formatted to 4 decimals.
    assert row["total_cost"] == "0.0500"
    # Empty-state caption MUST NOT have rendered.
    captions = [c.value for c in at.caption]
    assert not any("No benchmark or compare runs yet" in c for c in captions)


def test_benchmarks_page_renders_mixed_runs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mixed benchmark + compare dirs -> two rows in the dataframe."""
    harness_dir = _install_harness_dir(monkeypatch, tmp_path)
    # Older benchmark.
    bench_dir = harness_dir / "_tmp" / "benchmark-old"
    bench_dir.mkdir(parents=True)
    (bench_dir / "report.md").write_text(
        "# Benchmark report: x\n\n"
        "## Header\n\n"
        "| field | value |\n"
        "| --- | --- |\n"
        "| role | x |\n"
        "| timestamp | 2026-05-28T10:00:00+00:00 |\n"
        "| models | a/b |\n"
        "| judges |  |\n"
        "| n_rows | 1 |\n\n"
        "## Per-model aggregate\n\n"
        "| model | n_prompts | mean_score | total_cost | mean_latency | n_errors |\n"
        "| --- | --- | --- | --- | --- | --- |\n"
        "| a/b | 1 | 6.00 | 0.0050 | 1.000 | 0 |\n",
        encoding="utf-8",
    )
    # Newer compare.
    cmp_dir = harness_dir / "_tmp" / "compare-new"
    cmp_dir.mkdir(parents=True)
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
        "| version | n_seeds | n_pr_merged | total_cost | mean_duration | n_errors |\n"
        "| --- | --- | --- | --- | --- | --- |\n"
        "| v1 | 2 | 2 | 0.1900 | 115.250 | 0 |\n"
        "| v2 | 2 | 1 | 0.2300 | 137.500 | 0 |\n",
        encoding="utf-8",
    )

    at = AppTest.from_file(str(_BENCHMARKS_PAGE), default_timeout=10)
    at.run()

    assert not at.exception
    assert len(at.dataframe) == 1
    df = at.dataframe[0].value
    rows = df.to_dict(orient="records")
    assert len(rows) == 2
    # Newest first: compare row first.
    assert rows[0]["kind"] == "compare"
    assert rows[1]["kind"] == "benchmark"
