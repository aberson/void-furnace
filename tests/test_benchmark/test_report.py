"""Tests for void_furnace.benchmark.report."""

from __future__ import annotations

import json
from collections.abc import Callable

from void_furnace.benchmark import render, render_jsonl, run
from void_furnace.models.protocol import ModelClient


def _build_report(
    sample_suite: list[dict[str, object]],
    stub_model_factory: Callable[[str], ModelClient],
    stub_judge_factory: Callable[[str], ModelClient],
    fixed_now: Callable[[], str],
):
    return run(
        role="triage",
        models=["anthropic_cli/claude-sonnet-4-6", "deepseek/deepseek-chat"],
        judges=[
            "anthropic_cli/claude-sonnet-4-6",
            "deepseek/deepseek-chat",
        ],
        suite=sample_suite,
        model_client_factory=stub_model_factory,
        judge_client_factory=stub_judge_factory,
        now=fixed_now,
        suite_path="tests/fixtures/triage.yaml",
    )


def test_render_markdown_has_three_sections(
    sample_suite: list[dict[str, object]],
    stub_model_factory: Callable[[str], ModelClient],
    stub_judge_factory: Callable[[str], ModelClient],
    fixed_now: Callable[[], str],
) -> None:
    report = _build_report(sample_suite, stub_model_factory, stub_judge_factory, fixed_now)
    md = render(report)
    assert "# Benchmark report: triage" in md
    assert "## Header" in md
    assert "## Per-prompt rows" in md
    assert "## Per-model aggregate" in md


def test_render_markdown_has_one_row_per_cell(
    sample_suite: list[dict[str, object]],
    stub_model_factory: Callable[[str], ModelClient],
    stub_judge_factory: Callable[[str], ModelClient],
    fixed_now: Callable[[], str],
) -> None:
    report = _build_report(sample_suite, stub_model_factory, stub_judge_factory, fixed_now)
    md = render(report)
    # Both prompts and both models must appear by id.
    assert "triage-real-001" in md
    assert "triage-synthetic-001" in md
    assert "anthropic_cli/claude-sonnet-4-6" in md
    assert "deepseek/deepseek-chat" in md


def test_render_markdown_per_judge_columns_present(
    sample_suite: list[dict[str, object]],
    stub_model_factory: Callable[[str], ModelClient],
    stub_judge_factory: Callable[[str], ModelClient],
    fixed_now: Callable[[], str],
) -> None:
    """Header row of the per-row matrix names every judge column."""
    report = _build_report(sample_suite, stub_model_factory, stub_judge_factory, fixed_now)
    md = render(report)
    # Both judges appear in the table header row.
    assert "anthropic_cli/claude-sonnet-4-6" in md
    assert "deepseek/deepseek-chat" in md


def test_render_markdown_renders_error_cell(
    sample_suite: list[dict[str, object]],
    stub_judge_factory: Callable[[str], ModelClient],
    fixed_now: Callable[[], str],
) -> None:
    from tests.test_benchmark.conftest import StubClient

    def factory(spec: str) -> ModelClient:
        return StubClient(provider=spec.split("/", 1)[0], raise_exc=ValueError("boom"))

    report = run(
        role="triage",
        models=["anthropic_cli/claude-sonnet-4-6"],
        judges=["anthropic_cli/claude-sonnet-4-6"],
        suite=sample_suite,
        model_client_factory=factory,
        judge_client_factory=stub_judge_factory,
        now=fixed_now,
    )
    md = render(report)
    # Error string surfaces in the table.
    assert "boom" in md
    # n_errors column in aggregate shows 2 (both prompts failed).
    assert "| 2 |" in md  # n_errors cell value


def test_render_jsonl_has_header_plus_n_rows(
    sample_suite: list[dict[str, object]],
    stub_model_factory: Callable[[str], ModelClient],
    stub_judge_factory: Callable[[str], ModelClient],
    fixed_now: Callable[[], str],
) -> None:
    report = _build_report(sample_suite, stub_model_factory, stub_judge_factory, fixed_now)
    text = render_jsonl(report)
    lines = [line for line in text.split("\n") if line.strip()]
    # 1 header + 4 rows (2 prompts x 2 models).
    assert len(lines) == 5
    header = json.loads(lines[0])
    assert header["kind"] == "header"
    assert header["role"] == "triage"
    assert header["models"] == [
        "anthropic_cli/claude-sonnet-4-6",
        "deepseek/deepseek-chat",
    ]
    assert header["n_rows"] == 4
    for line in lines[1:]:
        row = json.loads(line)
        assert row["kind"] == "row"
        assert "prompt_id" in row
        assert "model" in row
        assert "cost_usd" in row
        assert "latency_s" in row
        # no_diff is a Phase N consumer contract (report.py:194); assert it
        # survives serialization so a silent drop fails here, not in Phase N.
        assert "no_diff" in row
        assert row["no_diff"] is False  # triage rows are never no_diff
        assert "judge_scores" in row
        assert "mean" in row["judge_scores"]
        assert "scores" in row["judge_scores"]


def test_render_jsonl_judge_scores_nested(
    sample_suite: list[dict[str, object]],
    stub_model_factory: Callable[[str], ModelClient],
    stub_judge_factory: Callable[[str], ModelClient],
    fixed_now: Callable[[], str],
) -> None:
    report = _build_report(sample_suite, stub_model_factory, stub_judge_factory, fixed_now)
    text = render_jsonl(report)
    lines = [line for line in text.split("\n") if line.strip()]
    first_row = json.loads(lines[1])
    js = first_row["judge_scores"]
    assert isinstance(js, dict)
    assert isinstance(js["scores"], list)
    # Two judges → two score entries.
    assert len(js["scores"]) == 2
    # Each score has judge/score/rationale keys.
    for s in js["scores"]:
        assert set(s.keys()) == {"judge", "score", "rationale"}


def test_render_jsonl_serializes_no_diff_true_for_coder_no_diff_row(
    stub_model_factory: Callable[[str], ModelClient],
    stub_judge_factory: Callable[[str], ModelClient],
    fixed_now: Callable[[], str],
) -> None:
    """A coder code-expected row that wrote zero files (no_diff) must
    serialize ``no_diff: true`` to the JSONL.

    The default StubClient writes NO files, so a coder role + a
    code-expected (non-BLOCKED) entry hits the runner's no_diff branch.
    This pins the Phase N consumer contract end-to-end: the flag set in the
    runner survives report.py serialization. (The False side is covered by
    ``test_render_jsonl_has_header_plus_n_rows``.)
    """
    coder_suite: list[dict[str, object]] = [
        {
            "id": "coder-synthetic-nodiff",
            "source": "synthetic",
            "prompt_substitutions": {"issue_body": "implement ops.py"},
            "expected_outcome": "PR_MERGEABLE",
            "judge_rubric": "Score 10 if ops.py is implemented.",
        }
    ]
    report = run(
        role="coder",
        models=["ollama_agentic/qwen2.5-coder:7b"],
        judges=["anthropic_cli/claude-sonnet-4-6"],
        suite=coder_suite,
        model_client_factory=stub_model_factory,
        judge_client_factory=stub_judge_factory,
        now=fixed_now,
    )
    text = render_jsonl(report)
    lines = [line for line in text.split("\n") if line.strip()]
    assert len(lines) == 2  # header + 1 row
    row = json.loads(lines[1])
    assert row["kind"] == "row"
    assert row["no_diff"] is True


# ---------------------------------------------------------------------
# Phase CV Step 8 (G3): verdict roles get an accuracy-PRIMARY report --
# a deterministic accuracy section + per-row verdict columns, with the
# judge mean demoted to a secondary signal. Non-verdict roles unchanged.
# ---------------------------------------------------------------------


def _verdict_factory(canned_stdout: str) -> Callable[[str], ModelClient]:
    from tests.test_benchmark.conftest import StubClient

    def _factory(spec: str) -> ModelClient:
        return StubClient(
            provider=spec.split("/", 1)[0],
            canned_stdout=canned_stdout,
            canned_usage={
                "input_tokens": 100,
                "output_tokens": 50,
                "cache_read_tokens": 0,
                "source": "claude_json",
            },
        )

    return _factory


def _verdict_report(
    sample_suite: list[dict[str, object]],
    stub_judge_factory: Callable[[str], ModelClient],
    fixed_now: Callable[[], str],
    transcript: str = "VERDICT: ACCEPT\nREASON: in scope.\n",
):
    # sample_suite: entry 1 expects ACCEPT, entry 2 expects REJECT. With an
    # ACCEPT transcript for both, model 'agrees' with entry 1 (correct) and
    # disagrees with entry 2 (incorrect) -> 1/2 accuracy per model.
    return run(
        role="triage",
        models=["anthropic_cli/claude-sonnet-4-6"],
        judges=["anthropic_cli/claude-sonnet-4-6"],
        suite=sample_suite,
        model_client_factory=_verdict_factory(transcript),
        judge_client_factory=stub_judge_factory,
        now=fixed_now,
        suite_path="tests/fixtures/triage.yaml",
    )


def test_render_verdict_accuracy_section_present_and_primary(
    sample_suite: list[dict[str, object]],
    stub_judge_factory: Callable[[str], ModelClient],
    fixed_now: Callable[[], str],
) -> None:
    report = _verdict_report(sample_suite, stub_judge_factory, fixed_now)
    md = render(report)
    # The primary-metric section is present and labeled PRIMARY.
    assert "## Verdict accuracy (PRIMARY metric)" in md
    assert "judge_mean (secondary)" in md
    assert "parse_fail_rate" in md
    # 1 of 2 entries matched the ACCEPT transcript -> accuracy 0.50.
    assert "| 0.50 |" in md
    # The accuracy section renders BEFORE the per-row matrix (primary first).
    assert md.index("## Verdict accuracy") < md.index("## Per-prompt rows")


def test_render_verdict_per_row_columns_present(
    sample_suite: list[dict[str, object]],
    stub_judge_factory: Callable[[str], ModelClient],
    fixed_now: Callable[[], str],
) -> None:
    report = _verdict_report(sample_suite, stub_judge_factory, fixed_now)
    md = render(report)
    # The per-row matrix carries the verdict columns for a verdict role.
    assert "verdict_correct" in md
    assert "parsed_verdict" in md
    assert "parse_ok" in md
    # A correct row renders "yes", the mismatched row "no".
    assert " yes " in md
    assert " no " in md


def test_render_no_verdict_section_for_non_verdict_role(
    sample_suite: list[dict[str, object]],
    stub_judge_factory: Callable[[str], ModelClient],
    fixed_now: Callable[[], str],
) -> None:
    """A retro run (non-verdict role) shows NO accuracy section + NO verdict
    columns -- its report is byte-identical to before Step 8."""
    report = run(
        role="retro",
        models=["anthropic_cli/claude-sonnet-4-6"],
        judges=["anthropic_cli/claude-sonnet-4-6"],
        suite=sample_suite,
        model_client_factory=_verdict_factory("some retro narrative"),
        judge_client_factory=stub_judge_factory,
        now=fixed_now,
    )
    md = render(report)
    assert "Verdict accuracy" not in md
    assert "verdict_correct" not in md


def test_render_jsonl_includes_verdict_fields_for_verdict_role(
    sample_suite: list[dict[str, object]],
    stub_judge_factory: Callable[[str], ModelClient],
    fixed_now: Callable[[], str],
) -> None:
    report = _verdict_report(sample_suite, stub_judge_factory, fixed_now)
    text = render_jsonl(report)
    lines = [line for line in text.split("\n") if line.strip()]
    rows = [json.loads(ln) for ln in lines[1:]]
    # Entry 1 expects ACCEPT (correct), entry 2 expects REJECT (incorrect).
    by_id = {r["prompt_id"]: r for r in rows}
    r1 = by_id["triage-real-001"]
    r2 = by_id["triage-synthetic-001"]
    assert r1["expected_outcome"] == "ACCEPT"
    assert r1["parsed_verdict"] == "ACCEPT"
    assert r1["verdict_correct"] is True
    assert r1["parse_ok"] is True
    assert r2["expected_outcome"] == "REJECT"
    assert r2["verdict_correct"] is False
    assert r2["parse_ok"] is True


def test_render_jsonl_verdict_fields_null_for_non_verdict_role(
    sample_suite: list[dict[str, object]],
    stub_model_factory: Callable[[str], ModelClient],
    stub_judge_factory: Callable[[str], ModelClient],
    fixed_now: Callable[[], str],
) -> None:
    """The JSONL schema is stable across roles: a retro row carries the four
    verdict keys as null (not absent)."""
    report = run(
        role="retro",
        models=["anthropic_cli/claude-sonnet-4-6"],
        judges=["anthropic_cli/claude-sonnet-4-6"],
        suite=sample_suite,
        model_client_factory=stub_model_factory,
        judge_client_factory=stub_judge_factory,
        now=fixed_now,
    )
    text = render_jsonl(report)
    lines = [line for line in text.split("\n") if line.strip()]
    row = json.loads(lines[1])
    for key in ("expected_outcome", "parsed_verdict", "verdict_correct", "parse_ok"):
        assert key in row
        assert row[key] is None
