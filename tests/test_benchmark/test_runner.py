"""Tests for void_furnace.benchmark.runner."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from tests.test_benchmark.conftest import StubClient, make_sequence_judge_factory
from void_furnace.benchmark import BenchmarkReport, BenchmarkRow, run
from void_furnace.benchmark.runner import (
    JUDGE_PARSE_FAIL_RATE_THRESHOLD,
    VALID_ROLES,
    JudgeParseFailureError,
)
from void_furnace.models.protocol import ModelClient


def test_run_returns_n_prompts_times_n_models_rows(
    sample_suite: list[dict[str, object]],
    stub_model_factory: Callable[[str], ModelClient],
    stub_judge_factory: Callable[[str], ModelClient],
    fixed_now: Callable[[], str],
) -> None:
    """Two prompts x two models = 4 rows. Timestamp comes from ``now``."""
    report = run(
        role="triage",
        models=["anthropic_cli/claude-sonnet-4-6", "deepseek/deepseek-chat"],
        judges=["anthropic_cli/claude-sonnet-4-6"],
        suite=sample_suite,
        model_client_factory=stub_model_factory,
        judge_client_factory=stub_judge_factory,
        now=fixed_now,
        suite_path="tests/fixtures/triage.yaml",
    )
    assert isinstance(report, BenchmarkReport)
    assert report.timestamp == "2026-05-28T12:00:00+00:00"
    assert report.role == "triage"
    assert report.suite_path == "tests/fixtures/triage.yaml"
    assert len(report.rows) == 4  # 2 prompts * 2 models
    # First two rows share prompt_id (prompt-major iteration).
    assert report.rows[0].prompt_id == "triage-real-001"
    assert report.rows[1].prompt_id == "triage-real-001"
    assert report.rows[2].prompt_id == "triage-synthetic-001"
    assert report.rows[3].prompt_id == "triage-synthetic-001"


def test_run_captures_cost_and_latency_per_row(
    sample_suite: list[dict[str, object]],
    stub_model_factory: Callable[[str], ModelClient],
    stub_judge_factory: Callable[[str], ModelClient],
    fixed_now: Callable[[], str],
) -> None:
    """Every row records non-negative cost + latency."""
    report = run(
        role="triage",
        models=["anthropic_cli/claude-sonnet-4-6"],
        judges=["anthropic_cli/claude-sonnet-4-6"],
        suite=sample_suite,
        model_client_factory=stub_model_factory,
        judge_client_factory=stub_judge_factory,
        now=fixed_now,
    )
    for row in report.rows:
        assert isinstance(row, BenchmarkRow)
        assert row.cost_usd >= 0.0
        assert row.latency_s >= 0.0
        # 100 in + 50 out tokens at Sonnet rates = small but positive cost.
        assert row.cost_usd > 0.0
        assert row.error is None


def test_run_error_path_records_error_and_skips_judging(
    sample_suite: list[dict[str, object]],
    stub_judge_factory: Callable[[str], ModelClient],
    fixed_now: Callable[[], str],
) -> None:
    """A model that raises is captured as ``error != None`` + empty judges."""

    def failing_model_factory(spec: str) -> ModelClient:
        if "deepseek" in spec:
            return StubClient(provider="deepseek", raise_exc=RuntimeError("rate-limit"))
        return StubClient(
            provider="anthropic_cli",
            canned_stdout="ok",
            canned_usage={
                "input_tokens": 10,
                "output_tokens": 5,
                "cache_read_tokens": 0,
                "source": "claude_json",
            },
        )

    report = run(
        role="triage",
        models=["anthropic_cli/claude-sonnet-4-6", "deepseek/deepseek-chat"],
        judges=["anthropic_cli/claude-sonnet-4-6"],
        suite=sample_suite,
        model_client_factory=failing_model_factory,
        judge_client_factory=stub_judge_factory,
        now=fixed_now,
    )
    deepseek_rows = [r for r in report.rows if r.model == "deepseek/deepseek-chat"]
    assert len(deepseek_rows) == 2
    for row in deepseek_rows:
        assert row.error is not None
        assert "rate-limit" in row.error
        # Judging is skipped for error rows; JudgeScores is empty.
        assert row.judge_scores.scores == ()
        assert row.judge_scores.mean == 0.0
    # The non-failing model still produced healthy rows.
    anthropic_rows = [r for r in report.rows if r.model == "anthropic_cli/claude-sonnet-4-6"]
    assert all(r.error is None for r in anthropic_rows)


def test_run_deterministic_with_frozen_now(
    sample_suite: list[dict[str, object]],
    stub_model_factory: Callable[[str], ModelClient],
    stub_judge_factory: Callable[[str], ModelClient],
    fixed_now: Callable[[], str],
) -> None:
    """Two runs with the same inputs produce the same shape + timestamp."""
    kwargs = {
        "role": "triage",
        "models": ["anthropic_cli/claude-sonnet-4-6"],
        "judges": ["anthropic_cli/claude-sonnet-4-6"],
        "suite": sample_suite,
        "model_client_factory": stub_model_factory,
        "judge_client_factory": stub_judge_factory,
        "now": fixed_now,
    }
    r1 = run(**kwargs)  # type: ignore[arg-type]
    r2 = run(**kwargs)  # type: ignore[arg-type]
    assert r1.timestamp == r2.timestamp
    assert tuple(r.prompt_id for r in r1.rows) == tuple(r.prompt_id for r in r2.rows)
    assert tuple(r.response for r in r1.rows) == tuple(r.response for r in r2.rows)


def test_run_validates_role(
    sample_suite: list[dict[str, object]],
    stub_model_factory: Callable[[str], ModelClient],
    stub_judge_factory: Callable[[str], ModelClient],
) -> None:
    with pytest.raises(ValueError, match="not in valid roles"):
        run(
            role="not-a-role",
            models=["anthropic_cli/claude-sonnet-4-6"],
            judges=["anthropic_cli/claude-sonnet-4-6"],
            suite=sample_suite,
            model_client_factory=stub_model_factory,
            judge_client_factory=stub_judge_factory,
        )


def test_run_rejects_empty_models(
    sample_suite: list[dict[str, object]],
    stub_judge_factory: Callable[[str], ModelClient],
) -> None:
    with pytest.raises(ValueError, match="at least one model"):
        run(
            role="triage",
            models=[],
            judges=["anthropic_cli/claude-sonnet-4-6"],
            suite=sample_suite,
            judge_client_factory=stub_judge_factory,
        )


def test_run_rejects_empty_judges(
    sample_suite: list[dict[str, object]],
    stub_model_factory: Callable[[str], ModelClient],
) -> None:
    with pytest.raises(ValueError, match="at least one judge"):
        run(
            role="triage",
            models=["anthropic_cli/claude-sonnet-4-6"],
            judges=[],
            suite=sample_suite,
            model_client_factory=stub_model_factory,
        )


def test_run_rejects_empty_suite(
    stub_model_factory: Callable[[str], ModelClient],
    stub_judge_factory: Callable[[str], ModelClient],
) -> None:
    with pytest.raises(ValueError, match="suite must contain at least one entry"):
        run(
            role="triage",
            models=["anthropic_cli/claude-sonnet-4-6"],
            judges=["anthropic_cli/claude-sonnet-4-6"],
            suite=[],
            model_client_factory=stub_model_factory,
            judge_client_factory=stub_judge_factory,
        )


def test_run_local_model_zero_cost(
    sample_suite: list[dict[str, object]],
    stub_judge_factory: Callable[[str], ModelClient],
    fixed_now: Callable[[], str],
) -> None:
    """Ollama-sourced runs have cost_usd == 0.0 per R5."""

    def ollama_factory(spec: str) -> ModelClient:
        return StubClient(
            provider="ollama",
            canned_stdout="hello",
            canned_usage={
                "input_tokens": 100,
                "output_tokens": 50,
                "cache_read_tokens": 0,
                "source": "ollama-token-count",
            },
        )

    report = run(
        role="retro",
        models=["ollama/llama3.1:8b"],
        judges=["anthropic_cli/claude-sonnet-4-6"],
        suite=sample_suite,
        model_client_factory=ollama_factory,
        judge_client_factory=stub_judge_factory,
        now=fixed_now,
    )
    for row in report.rows:
        assert row.cost_usd == 0.0


def test_invalid_model_spec_raises_at_parse_time(
    sample_suite: list[dict[str, object]],
    stub_model_factory: Callable[[str], ModelClient],
    stub_judge_factory: Callable[[str], ModelClient],
) -> None:
    """A model spec without a slash fails fast before any invoke."""
    with pytest.raises(ValueError, match="provider/model_id"):
        run(
            role="triage",
            models=["no-slash-here"],
            judges=["anthropic_cli/claude-sonnet-4-6"],
            suite=sample_suite,
            model_client_factory=stub_model_factory,
            judge_client_factory=stub_judge_factory,
        )


def test_run_assembles_prompt_via_production_builder(
    stub_judge_factory: Callable[[str], ModelClient],
    fixed_now: Callable[[], str],
) -> None:
    """The prompt ``run()`` hands the model adapter is byte-identical to what
    the production ``triage.build_prompt()`` produces for the same entry
    (Phase CV Step 7 / G1 -- measurement validity). The prior ``{{key}}``
    payload-append shape is GONE: no ``BENCHMARK ENTRY PAYLOAD`` block, no
    literal ``{{`` markers.
    """
    from void_furnace.workflows import triage

    # Capture the prompt the model adapter receives.
    captured: dict[str, str] = {}

    def capturing_factory(spec: str) -> ModelClient:
        client = StubClient(
            provider=spec.split("/", 1)[0],
            canned_stdout="response",
            canned_usage={
                "input_tokens": 10,
                "output_tokens": 5,
                "cache_read_tokens": 0,
                "source": "claude_json",
            },
        )
        original_invoke = client.invoke

        def wrapped_invoke(role: str, prompt: str, **kwargs: object) -> object:
            captured["prompt"] = prompt
            return original_invoke(role, prompt, **kwargs)  # type: ignore[arg-type]

        client.invoke = wrapped_invoke  # type: ignore[method-assign]
        return client

    subs = {
        "issue_body": "the-payload-sentinel-value",
        "mission_md": "calc must work",
        "factory_rules_md": "no protected-file edits",
    }
    entry = {
        "id": "triage-real-001",
        "source": "void_furnace_calc#20",
        "prompt_substitutions": subs,
        "judge_rubric": "score it",
    }
    run(
        role="triage",
        models=["anthropic_cli/claude-sonnet-4-6"],
        judges=["anthropic_cli/claude-sonnet-4-6"],
        suite=[entry],
        model_client_factory=capturing_factory,
        judge_client_factory=stub_judge_factory,
        now=fixed_now,
    )
    prompt_seen = captured["prompt"]
    expected = triage.build_prompt(
        issue_body=subs["issue_body"],
        mission_md=subs["mission_md"],
        factory_rules_md=subs["factory_rules_md"],
    )
    assert prompt_seen == expected
    # The old {{key}} / payload-append shape is gone.
    assert "BENCHMARK ENTRY PAYLOAD" not in prompt_seen
    assert "{{" not in prompt_seen


# ---------------------------------------------------------------------
# Empty-template fail-loud (measurement-validity rule: "fail loud on
# fallback config"). An empty resolved prompt template is a silent
# measurement-invalidation path -- every benchmarked prompt would run
# malformed -- so _resolve_prompt_template / run ABORT rather than warn.
# ---------------------------------------------------------------------


def test_resolve_prompt_template_returns_real_prompt_under_pinned_harness() -> None:
    """Positive control: a role WITH a prompt in the active snapshot resolves
    to its non-empty template. A NORMAL run is completely unaffected -- this is
    the path the abort must NOT trip.
    """
    from void_furnace.benchmark import runner as runner_mod

    template = runner_mod._resolve_prompt_template("triage")
    assert template.strip(), "pinned v1 harness must yield a non-empty triage prompt"


def test_resolve_prompt_template_raises_on_missing_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A role whose prompt is ABSENT from the snapshot (KeyError path) aborts
    loud, naming the role + the snapshot version."""
    from void_furnace.benchmark import runner as runner_mod
    from void_furnace.harness.loader import HarnessSnapshot

    snap = HarnessSnapshot(version="custom-missing-v", prompts={"coder": "c"})
    monkeypatch.setattr(runner_mod.harness_module, "current", lambda: snap)
    with pytest.raises(runner_mod.EmptyPromptTemplateError) as exc_info:
        runner_mod._resolve_prompt_template("triage")
    msg = str(exc_info.value)
    assert "triage" in msg
    assert "custom-missing-v" in msg


def test_resolve_prompt_template_raises_on_blank_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A role present but whose prompt file is blank/whitespace aborts loud."""
    from void_furnace.benchmark import runner as runner_mod
    from void_furnace.harness.loader import HarnessSnapshot

    snap = HarnessSnapshot(version="custom-blank-v", prompts={"triage": "   \n\t "})
    monkeypatch.setattr(runner_mod.harness_module, "current", lambda: snap)
    with pytest.raises(runner_mod.EmptyPromptTemplateError) as exc_info:
        runner_mod._resolve_prompt_template("triage")
    msg = str(exc_info.value)
    assert "EMPTY" in msg
    assert "triage" in msg


def test_run_aborts_on_empty_template_before_any_model_call(
    sample_suite: list[dict[str, object]],
    stub_judge_factory: Callable[[str], ModelClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """run() propagates EmptyPromptTemplateError and does so BEFORE constructing
    or invoking any model client -- a loud abort, not a partial sweep."""
    from void_furnace.benchmark import runner as runner_mod
    from void_furnace.harness.loader import HarnessSnapshot

    def _poison_factory(spec: str) -> ModelClient:
        raise AssertionError(f"model factory must NOT be called on abort; got {spec!r}")

    snap = HarnessSnapshot(version="custom-blank-run-v", prompts={"triage": ""})
    monkeypatch.setattr(runner_mod.harness_module, "current", lambda: snap)
    with pytest.raises(runner_mod.EmptyPromptTemplateError):
        run(
            role="triage",
            models=["anthropic_cli/claude-sonnet-4-6"],
            judges=["anthropic_cli/claude-sonnet-4-6"],
            suite=sample_suite,
            model_client_factory=_poison_factory,
            judge_client_factory=stub_judge_factory,
        )


def test_run_aborts_on_fallback_snapshot_for_direct_callers(
    sample_suite: list[dict[str, object]],
    stub_model_factory: Callable[[str], ModelClient],
    stub_judge_factory: Callable[[str], ModelClient],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DIRECT callers of run() (bypassing cli.run_from_args -- e.g.
    autoresearch.promotion_gate) still fail loud on the R8 fallback snapshot.

    Forces the fallback the same way the cli test does: VF_HARNESS_DIR pointed
    at a path with no CURRENT -> harness.current() returns the fallback
    (version == FALLBACK_VERSION). run() must raise HarnessFallbackError BEFORE
    any model call, so a poisoned promote-vs-parent comparison can never run.
    """
    from void_furnace.benchmark import runner as runner_mod

    missing = tmp_path / "nonexistent_harness_root"
    monkeypatch.setenv("VF_HARNESS_DIR", str(missing))

    def _poison_factory(spec: str) -> ModelClient:
        raise AssertionError(f"model factory must NOT be called on abort; got {spec!r}")

    with pytest.raises(runner_mod.HarnessFallbackError) as exc_info:
        run(
            role="triage",
            models=["anthropic_cli/claude-sonnet-4-6"],
            judges=["anthropic_cli/claude-sonnet-4-6"],
            suite=sample_suite,
            model_client_factory=_poison_factory,
            judge_client_factory=stub_judge_factory,
        )
    msg = str(exc_info.value)
    assert "FALLBACK" in msg
    assert "VF_REPO_ROOT" in msg


# ---------------------------------------------------------------------
# Phase CV Step 7 (G1): the benchmarked prompt for EACH role EQUALS the
# production build_prompt(...) output over the same frozen-suite entry.
# Proves the runner assembles through the production code path
# (dev/.claude/rules/measurement-validity.md "Assemble through the
# production code path"), not a sibling {{key}} substitution shape.
# Entries come from the REAL frozen suites so a suite/builder drift trips
# these too. The autouse _pin_real_harness fixture makes both sides read
# the same seeded v1 harness prompt.
# ---------------------------------------------------------------------


_BENCHMARKS_DIR = Path(__file__).resolve().parents[2] / "harness" / "benchmarks"


def _frozen_entry(role_file: str, entry_id: str) -> dict[str, object]:
    from void_furnace.benchmark.cli import _load_suite

    entries = _load_suite(_BENCHMARKS_DIR / role_file)
    for entry in entries:
        if entry.get("id") == entry_id:
            return entry
    raise AssertionError(f"entry {entry_id!r} not found in {role_file}")


def test_bench_prompt_equals_production_triage() -> None:
    from void_furnace.benchmark import runner as runner_mod
    from void_furnace.workflows import triage

    entry = _frozen_entry("triage.yaml", "triage-real-001")
    subs = entry["prompt_substitutions"]
    expected = triage.build_prompt(
        issue_body=runner_mod._sub(subs, "issue_body"),
        mission_md=runner_mod._sub(subs, "mission_md"),
        factory_rules_md=runner_mod._sub(subs, "factory_rules_md"),
    )
    assert runner_mod._build_prompt("triage", entry) == expected


def test_bench_prompt_equals_production_coder() -> None:
    from void_furnace.benchmark import runner as runner_mod
    from void_furnace.workflows import coder

    entry = _frozen_entry("coder.yaml", "coder-real-001")
    subs = entry["prompt_substitutions"]
    # coder-real-001 source "void_furnace_calc#20 (closed via PR #41)" -> 20
    # (the issue, not the PR); the frozen coder suite carries no claude_md.
    expected = coder.build_prompt(
        20,
        runner_mod._sub(subs, "issue_body"),
        runner_mod._sub(subs, "mission_md"),
        runner_mod._sub(subs, "factory_rules_md"),
        runner_mod._sub(subs, "claude_md"),
    )
    assert runner_mod._build_prompt("coder", entry) == expected


def test_bench_prompt_equals_production_critic_all_validator_roles() -> None:
    from void_furnace import holdout
    from void_furnace.benchmark import runner as runner_mod

    entry = _frozen_entry("validator.yaml", "validator-real-001")
    subs = entry["prompt_substitutions"]
    expected = holdout.build_critic_prompt(
        issue_body=runner_mod._sub(subs, "issue_body"),
        diff=runner_mod._sub(subs, "pr_diff"),  # suite pr_diff -> builder diff
        pytest_output="",
        ui_smoke_output="",
        ci_status=runner_mod._sub(subs, "ci_status"),
        gates=[],
    )
    # All three validator aliases share the single critic branch.
    for role in ("validator", "validator_primary", "validator_adversarial"):
        assert runner_mod._build_prompt(role, entry) == expected
    # Holdout (KDD-2): the critic never sees the PR description; it must not
    # leak into the rendered prompt (the old payload-append shape did leak it).
    assert subs["pr_description"] not in runner_mod._build_prompt("validator", entry)


def test_bench_prompt_equals_production_retro() -> None:
    from void_furnace.benchmark import runner as runner_mod
    from void_furnace.workflows import retro

    entry = _frozen_entry("retro.yaml", "retro-real-001")
    subs = entry["prompt_substitutions"]
    expected = retro.build_prompt(
        aggregates=runner_mod._RETRO_BENCH_AGGREGATES,
        iteration_row={},
        per_issue_summary=runner_mod._retro_per_issue_summary(subs),
    )
    bench = runner_mod._build_prompt("retro", entry)
    assert bench == expected
    # The load-bearing operator narrative reached the rendered prompt.
    assert "returned inf" in bench


def test_bench_prompt_equals_production_replay() -> None:
    from void_furnace import replay
    from void_furnace.benchmark import runner as runner_mod

    entry = _frozen_entry("replay.yaml", "replay-real-001")
    subs = entry["prompt_substitutions"]
    expected = replay.build_prompt_from_template(
        replay._default_prompt_path(),
        issue_body=runner_mod._sub(subs, "tick_summary"),
        diff=runner_mod._sub(subs, "stdout"),
        pytest_output=runner_mod._sub(subs, "stderr"),
        ui_smoke_output="",
        ci_status=runner_mod._sub(subs, "exit_code"),
        gates=[],
    )
    bench = runner_mod._build_prompt("replay", entry)
    assert bench == expected
    # The tick stdout evidence reached the rendered prompt.
    assert "no Write tool invocation" in bench


# ---------------------------------------------------------------------
# Phase CV Step 9 (G4): judge parse-failure-rate gate. A judge model that
# can't emit the SCORE: format parse-fails, each fail is force-scored 0.0,
# and the emitted mean is a silent lie. When the sweep-wide parse-fail rate
# EXCEEDS JUDGE_PARSE_FAIL_RATE_THRESHOLD the run ABORTS loud (raises
# JudgeParseFailureError) instead of returning a 0-mean JudgeScores.
# ---------------------------------------------------------------------


def test_run_aborts_when_judge_always_parse_fails(
    sample_suite: list[dict[str, object]],
    stub_model_factory: Callable[[str], ModelClient],
    fixed_now: Callable[[], str],
) -> None:
    """A simulated ALWAYS-unparseable judge -> 100% parse-fail rate -> EXCEEDS
    the threshold -> run FAILS (raises), NOT a returned 0-mean report."""

    def broken_judge_factory(spec: str) -> ModelClient:
        # Emits prose with no SCORE: line on every sample -> every judge sample
        # parse-fails.
        return StubClient(provider=spec.split("/", 1)[0], canned_stdout="I won't score this.")

    with pytest.raises(JudgeParseFailureError) as exc_info:
        run(
            role="triage",
            models=["anthropic_cli/claude-sonnet-4-6"],
            judges=["anthropic_cli/claude-sonnet-4-6"],
            suite=sample_suite,
            model_client_factory=stub_model_factory,
            judge_client_factory=broken_judge_factory,
            now=fixed_now,
        )
    msg = str(exc_info.value)
    assert "parse-failure rate" in msg
    # 2 entries x 1 model x k samples, all parse-fail -> rate 1.00.
    assert "1.00" in msg


def test_run_tolerates_parse_fail_rate_under_threshold(
    stub_model_factory: Callable[[str], ModelClient],
    fixed_now: Callable[[], str],
) -> None:
    """A judge that parse-fails a MINORITY of its k samples (1 of 3 = 0.33 <
    0.50) does NOT trip the gate: the run completes and the cell's median is
    taken over the survivors."""
    single_entry = [
        {
            "id": "triage-under-thresh",
            "source": "synthetic",
            "prompt_substitutions": {"issue_body": "do the thing"},
            "expected_outcome": "ACCEPT",
            "judge_rubric": "Score it.",
        }
    ]
    # One cell, k=3 invokes: [valid, unparseable, valid] -> 1/3 parse-fail.
    judge_factory = make_sequence_judge_factory(
        [
            "SCORE: 7\nRATIONALE: fine.\n",
            "no score line here",
            "SCORE: 7\nRATIONALE: fine.\n",
        ]
    )
    report = run(
        role="triage",
        models=["anthropic_cli/claude-sonnet-4-6"],
        judges=["anthropic_cli/claude-sonnet-4-6"],
        suite=single_entry,
        model_client_factory=stub_model_factory,
        judge_client_factory=judge_factory,
        now=fixed_now,
    )
    assert len(report.rows) == 1
    row = report.rows[0]
    # Median of the two survivors [7, 7] = 7.0; the one parse-fail is under the
    # threshold so the run completes.
    assert row.judge_scores.mean == 7.0
    assert row.judge_scores.parse_fail_samples == 1
    assert row.judge_scores.parse_total_samples == 3
    assert 1 / 3 <= JUDGE_PARSE_FAIL_RATE_THRESHOLD


def test_run_aborts_when_one_of_several_judges_is_broken(
    sample_suite: list[dict[str, object]],
    stub_model_factory: Callable[[str], ModelClient],
    fixed_now: Callable[[], str],
) -> None:
    """Multi-judge masking regression: TWO judges, one 100%-unparseable + one
    healthy. The POOLED rate is 0.50 (would NOT trip a `> 0.50` gate), but the
    PER-JUDGE gate catches the broken judge and RAISES, naming it -- so a broken
    judge can no longer be diluted below the threshold by a healthy peer."""

    def per_spec_factory(spec: str) -> ModelClient:
        if spec.startswith("broken/"):
            return StubClient(provider="broken", canned_stdout="I refuse to emit a score.")
        return StubClient(provider="healthy", canned_stdout="SCORE: 7\nRATIONALE: ok. fine.\n")

    with pytest.raises(JudgeParseFailureError) as exc_info:
        run(
            role="triage",
            models=["anthropic_cli/claude-sonnet-4-6"],
            judges=["broken/model-x", "healthy/model-y"],
            suite=sample_suite,
            model_client_factory=stub_model_factory,
            judge_client_factory=per_spec_factory,
            now=fixed_now,
        )
    msg = str(exc_info.value)
    # Names the BROKEN judge (not the healthy one) + its rate.
    assert "broken/model-x" in msg
    assert "healthy/model-y" not in msg
    assert "rate 1.00" in msg


def test_run_does_not_abort_when_all_judges_healthy(
    sample_suite: list[dict[str, object]],
    stub_model_factory: Callable[[str], ModelClient],
    stub_judge_factory: Callable[[str], ModelClient],
    fixed_now: Callable[[], str],
) -> None:
    """Negative control: TWO healthy judges -> no offender -> the sweep
    completes (no false fire from the per-judge gate)."""
    report = run(
        role="triage",
        models=["anthropic_cli/claude-sonnet-4-6"],
        judges=["anthropic_cli/claude-sonnet-4-6", "deepseek/deepseek-chat"],
        suite=sample_suite,
        model_client_factory=stub_model_factory,
        judge_client_factory=stub_judge_factory,
        now=fixed_now,
    )
    # 2 entries x 1 model = 2 rows; both healthy judges scored 7.0 -> mean 7.0.
    assert len(report.rows) == 2
    for row in report.rows:
        assert row.judge_scores.mean == 7.0


def test_run_all_invoke_error_judge_completes_without_false_gate_fire(
    sample_suite: list[dict[str, object]],
    stub_model_factory: Callable[[str], ModelClient],
    fixed_now: Callable[[], str],
) -> None:
    """A judge whose EVERY sample raises (all invoke-errors) has ZERO
    parse-attempts, so the per-judge gate SKIPS it -- the sweep completes with
    no JudgeParseFailureError and no ZeroDivisionError (invoke-errors are a
    distinct failure mode from a broken output format)."""

    def all_invoke_error_judge(spec: str) -> ModelClient:
        return StubClient(provider=spec.split("/", 1)[0], raise_exc=RuntimeError("judge offline"))

    report = run(
        role="triage",
        models=["anthropic_cli/claude-sonnet-4-6"],
        judges=["anthropic_cli/claude-sonnet-4-6"],
        suite=sample_suite,
        model_client_factory=stub_model_factory,
        judge_client_factory=all_invoke_error_judge,
        now=fixed_now,
    )
    assert len(report.rows) == 2
    for row in report.rows:
        assert row.judge_scores.mean == 0.0
        assert row.judge_scores.scores[0].rationale.startswith("invoke-error:")
        # Zero parse-attempts -> excluded from the gate's denominator.
        assert row.judge_scores.parse_total_samples == 0


@pytest.mark.parametrize("role", sorted(VALID_ROLES))
def test_every_valid_role_has_a_production_builder_branch(role: str) -> None:
    """Drift guard (code-quality.md shape-drift discipline): every role in
    VALID_ROLES must have a _build_prompt dispatch branch to a production
    builder.

    A role added to VALID_ROLES without wiring its builder would pass
    ``run()``'s ``role in VALID_ROLES`` validation and only fail at RUNTIME
    via ``_build_prompt``'s terminal ``ValueError("no production prompt
    builder for role ...")`` -- invisible to CI until a live bench run. This
    asserts the dispatch resolves to a real builder (returns a non-empty
    rendered prompt) for EVERY valid role, so the omission fails here instead.

    The minimal synthesized entry carries benign strings for the governance
    fields the builders read; every builder tolerates the other fields being
    absent (they default to ""), so no builder errors on missing data. The
    autouse ``_pin_real_harness`` fixture makes ``_resolve_prompt_template``'s
    guard find real prompts.
    """
    from void_furnace.benchmark import runner as runner_mod

    entry = {
        "id": f"{role}-drift-guard",
        "source": "synthetic#1",
        "prompt_substitutions": {
            "issue_body": "benign",
            "mission_md": "benign",
            "factory_rules_md": "benign",
        },
        "judge_rubric": "score it",
    }
    # Would raise the terminal ValueError if `role` had no dispatch branch.
    prompt = runner_mod._build_prompt(role, entry)
    assert isinstance(prompt, str) and prompt.strip()
