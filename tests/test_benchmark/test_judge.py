"""Tests for void_furnace.benchmark.judge."""

from __future__ import annotations

from collections.abc import Callable

from tests.test_benchmark.conftest import StubClient, make_sequence_judge_factory
from void_furnace.benchmark.judge import (
    JUDGE_SAMPLE_K,
    JudgeScore,
    JudgeScores,
    build_judge_prompt,
    parse_judge_response,
    score,
)
from void_furnace.models.protocol import ModelClient


def test_build_judge_prompt_includes_role_rubric_prompt_response() -> None:
    """The prompt template includes all four interpolation points."""
    out = build_judge_prompt(
        role="triage",
        prompt="ISSUE BODY: fix it",
        response="MODEL OUTPUT: VERDICT: ACCEPT",
        judge_rubric="Score 10 if ACCEPT, 0 otherwise.",
    )
    assert "triage" in out
    assert "ISSUE BODY: fix it" in out
    assert "MODEL OUTPUT" in out
    assert "Score 10 if ACCEPT" in out
    assert "SCORE:" in out
    assert "RATIONALE:" in out


def test_parse_judge_response_valid_score() -> None:
    parsed = parse_judge_response(
        "SCORE: 7.5\nRATIONALE: Looks fine. The verdict matches expected."
    )
    assert parsed is not None
    score_val, rationale = parsed
    assert score_val == 7.5
    assert "Looks fine" in rationale


def test_parse_judge_response_clamps_above_ten() -> None:
    """Models that emit 11/10 get clamped to 10."""
    parsed = parse_judge_response("SCORE: 11\nRATIONALE: Beyond perfect.")
    assert parsed is not None
    assert parsed[0] == 10.0


def test_parse_judge_response_no_score_returns_none() -> None:
    assert parse_judge_response("This is just prose, no score line.") is None


def test_parse_judge_response_missing_rationale_still_parses() -> None:
    parsed = parse_judge_response("SCORE: 8")
    assert parsed is not None
    assert parsed[0] == 8.0
    assert parsed[1] == ""


def test_judge_scores_mean_computed_in_post_init() -> None:
    js = JudgeScores(
        scores=(
            JudgeScore(judge="a/m", score=10.0, rationale="ten"),
            JudgeScore(judge="b/m", score=5.0, rationale="five"),
            JudgeScore(judge="c/m", score=0.0, rationale="zero"),
        )
    )
    assert js.mean == 5.0


def test_score_multi_judge_aggregates(
    stub_judge_factory: Callable[[str], ModelClient],
) -> None:
    """Three judges → three JudgeScore entries + mean."""
    result = score(
        prompt="Q?",
        response="A.",
        judges=[
            "anthropic_cli/claude-sonnet-4-6",
            "deepseek/deepseek-chat",
            "openrouter/meta-llama/llama-4-scout",
        ],
        judge_rubric="Score 10 if A is a real answer.",
        role="triage",
        judge_client_factory=stub_judge_factory,
    )
    assert len(result.scores) == 3
    # Stub returns SCORE: 7 for every judge → mean 7.0.
    assert result.mean == 7.0
    judges = {s.judge for s in result.scores}
    assert judges == {
        "anthropic_cli/claude-sonnet-4-6",
        "deepseek/deepseek-chat",
        "openrouter/meta-llama/llama-4-scout",
    }


def test_score_parse_failure_records_zero_with_prefix() -> None:
    """A judge that emits gibberish gets score 0.0 + 'parse-error:' rationale."""

    def gibberish_factory(spec: str) -> ModelClient:
        return StubClient(
            provider=spec.split("/", 1)[0],
            canned_stdout="I refuse to score this. No score line.",
            canned_usage=None,
        )

    result = score(
        prompt="Q",
        response="A",
        judges=["anthropic_cli/claude-sonnet-4-6"],
        judge_rubric="Score it.",
        role="triage",
        judge_client_factory=gibberish_factory,
    )
    assert len(result.scores) == 1
    assert result.scores[0].score == 0.0
    assert result.scores[0].rationale.startswith("parse-error:")
    assert result.mean == 0.0


def test_score_invoke_failure_records_invoke_error_prefix() -> None:
    """A judge whose adapter raises gets score 0.0 + 'invoke-error:' rationale."""

    def failing_factory(spec: str) -> ModelClient:
        return StubClient(
            provider=spec.split("/", 1)[0],
            raise_exc=RuntimeError("network down"),
        )

    result = score(
        prompt="Q",
        response="A",
        judges=["deepseek/deepseek-chat"],
        judge_rubric="Score it.",
        role="triage",
        judge_client_factory=failing_factory,
    )
    assert len(result.scores) == 1
    assert result.scores[0].score == 0.0
    assert result.scores[0].rationale.startswith("invoke-error:")
    assert "network down" in result.scores[0].rationale


def test_score_mixed_pass_fail_mean_uses_zero_for_failed_judges() -> None:
    """Two judges, one parses, one fails -- mean is (7 + 0) / 2 = 3.5."""

    def mixed_factory(spec: str) -> ModelClient:
        if "deepseek" in spec:
            return StubClient(
                provider="deepseek",
                canned_stdout="garbage output",
            )
        return StubClient(
            provider="anthropic_cli",
            canned_stdout="SCORE: 7\nRATIONALE: ok.",
        )

    result = score(
        prompt="Q",
        response="A",
        judges=["anthropic_cli/claude-sonnet-4-6", "deepseek/deepseek-chat"],
        judge_rubric="Score it.",
        role="triage",
        judge_client_factory=mixed_factory,
    )
    assert result.mean == 3.5
    # Per-judge parse accounting is broken out so the runner can gate each judge
    # on its OWN rate: the deepseek judge is 3/3 parse-fail, anthropic is 0/3.
    per_judge = {spec: (fail, total) for spec, fail, total in result.per_judge_parse_stats}
    assert per_judge["deepseek/deepseek-chat"] == (3, 3)
    assert per_judge["anthropic_cli/claude-sonnet-4-6"] == (0, 3)


# ---------------------------------------------------------------------------
# Phase CV Step 9 (G4) -- k>=3 median sampling. A single-sample judge scored
# the same build 10 and 5 (noise); the judge's contribution is now the MEDIAN
# of k samples.
# ---------------------------------------------------------------------------


def test_score_default_k_is_at_least_three() -> None:
    """The measurement-validity remedy is k>=3 (an odd default)."""
    assert JUDGE_SAMPLE_K >= 3
    assert JUDGE_SAMPLE_K % 2 == 1


def test_score_k_sampling_contributes_median_not_mean_or_single() -> None:
    """A judge invoked k=3 times with varying samples [3, 8, 9] contributes the
    MEDIAN (8.0) -- NOT the mean (6.67) and NOT a single arbitrary sample."""
    result = score(
        prompt="Q",
        response="A",
        judges=["anthropic_cli/claude-sonnet-4-6"],
        judge_rubric="Score it.",
        role="triage",
        judge_client_factory=make_sequence_judge_factory(
            [
                "SCORE: 3\nRATIONALE: harsh sample.\n",
                "SCORE: 8\nRATIONALE: middle sample.\n",
                "SCORE: 9\nRATIONALE: generous sample.\n",
            ]
        ),
        k=3,
    )
    assert len(result.scores) == 1
    assert result.scores[0].score == 8.0  # median([3, 8, 9]) -- not 6.67, not 3/9
    # The rationale surfaces the sampling depth.
    assert "median of 3/3 judge samples" in result.scores[0].rationale
    assert result.mean == 8.0
    # All three samples returned a parseable score -> zero parse-fails.
    assert result.parse_fail_samples == 0
    assert result.parse_total_samples == 3


def test_score_even_survivor_count_averages_two_middle() -> None:
    """Tie-handling doc: statistics.median AVERAGES the two middle values on an
    even survivor count. k=4 samples [2, 4, 6, 8] -> median 5.0."""
    result = score(
        prompt="Q",
        response="A",
        judges=["anthropic_cli/claude-sonnet-4-6"],
        judge_rubric="Score it.",
        role="triage",
        judge_client_factory=make_sequence_judge_factory(
            [
                "SCORE: 2\nRATIONALE: a.\n",
                "SCORE: 4\nRATIONALE: b.\n",
                "SCORE: 6\nRATIONALE: c.\n",
                "SCORE: 8\nRATIONALE: d.\n",
            ]
        ),
        k=4,
    )
    assert result.scores[0].score == 5.0  # (4 + 6) / 2


def test_score_partial_parse_fail_takes_median_of_survivors() -> None:
    """Some (not all) of a judge's k samples parse-fail: the median is over the
    SURVIVORS, and each parse-fail still counts toward the parse-fail rate."""
    result = score(
        prompt="Q",
        response="A",
        judges=["anthropic_cli/claude-sonnet-4-6"],
        judge_rubric="Score it.",
        role="triage",
        judge_client_factory=make_sequence_judge_factory(
            [
                "SCORE: 6\nRATIONALE: parsed.\n",
                "no score line here -- unparseable",
                "SCORE: 8\nRATIONALE: parsed.\n",
            ]
        ),
        k=3,
    )
    # Median of the two survivors [6, 8] = 7.0 -- the parse-fail is dropped from
    # the median but NOT from the parse-fail accounting.
    assert result.scores[0].score == 7.0
    assert result.scores[0].rationale.endswith("[median of 2/3 judge samples]")
    assert result.parse_fail_samples == 1
    assert result.parse_total_samples == 3


def test_score_all_k_parse_fail_is_a_fully_failed_judge() -> None:
    """When ALL k samples parse-fail the judge contributes a parse-error 0.0 AND
    all k count toward the parse-fail rate (a fully-failed judge)."""

    def gibberish_factory(spec: str) -> ModelClient:
        return StubClient(provider=spec.split("/", 1)[0], canned_stdout="no score at all")

    result = score(
        prompt="Q",
        response="A",
        judges=["anthropic_cli/claude-sonnet-4-6"],
        judge_rubric="Score it.",
        role="triage",
        judge_client_factory=gibberish_factory,
        k=3,
    )
    assert result.scores[0].score == 0.0
    assert result.scores[0].rationale.startswith("parse-error:")
    assert result.parse_fail_samples == 3
    assert result.parse_total_samples == 3


def test_score_invoke_errors_excluded_from_parse_counts() -> None:
    """A raised adapter exception is an invoke-error, DISTINCT from parse-error:
    invoke-errored samples are excluded from BOTH parse counters."""

    def failing_factory(spec: str) -> ModelClient:
        return StubClient(provider=spec.split("/", 1)[0], raise_exc=RuntimeError("network down"))

    result = score(
        prompt="Q",
        response="A",
        judges=["deepseek/deepseek-chat"],
        judge_rubric="Score it.",
        role="triage",
        judge_client_factory=failing_factory,
        k=3,
    )
    assert result.scores[0].score == 0.0
    assert result.scores[0].rationale.startswith("invoke-error:")
    assert "network down" in result.scores[0].rationale
    # Transport failure != format failure: excluded from the parse-fail rate.
    assert result.parse_fail_samples == 0
    assert result.parse_total_samples == 0


def test_score_rejects_k_below_one() -> None:
    import pytest

    with pytest.raises(ValueError, match="k must be >= 1"):
        score(
            prompt="Q",
            response="A",
            judges=["anthropic_cli/claude-sonnet-4-6"],
            judge_rubric="Score it.",
            role="triage",
            judge_client_factory=lambda _s: StubClient(provider="anthropic_cli"),
            k=0,
        )
