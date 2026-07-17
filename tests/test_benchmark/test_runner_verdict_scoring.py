"""Tests for the deterministic verdict-scoring path of ``benchmark.runner.run``.

Phase CV Step 8 (G3). For the verdict roles (triage + the validator
aliases) whose production job is to emit a parseable verdict, the PRIMARY
metric is deterministic ACCURACY: does the PRODUCTION ``parse_verdict``
extract the expected verdict from the transcript? -- not the LLM-judge's
opinion of the transcript prose (dev/.claude/rules/measurement-validity.md
"Score the production artifact, not a proxy").

Contract under test:

- A verdict-role row is scored via the SAME production ``parse_verdict``
  the factory uses (triage ``.decision`` / validator ``.outcome``).
- ``verdict_correct`` is True iff the parse succeeded AND the parsed verdict
  equals the entry's ``expected_outcome``; a mismatched verdict is False and
  an unparseable transcript is ``parse_ok=False`` + ``verdict_correct=False``.
- The judge score is still computed but is a SECONDARY signal -- independent
  of ``verdict_correct``.
- coder / retro / replay rows (and errored / no-target verdict rows) leave
  all four verdict fields None.

These exercise the production ``run`` path via the ``model_client_factory``
/ ``judge_client_factory`` seams; no real model is invoked.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tests.test_benchmark.conftest import StubClient
from void_furnace.benchmark import run
from void_furnace.models.protocol import ModelClient

_OK_USAGE: dict[str, int | str] = {
    "input_tokens": 100,
    "output_tokens": 50,
    "cache_read_tokens": 0,
    "source": "claude_json",
}


def _verdict_model_factory(canned_stdout: str) -> Callable[[str], ModelClient]:
    """Model factory whose adapter always emits ``canned_stdout`` as the
    transcript -- the string the production parse_verdict is run against."""

    def _factory(spec: str) -> ModelClient:
        return StubClient(
            provider=spec.split("/", 1)[0],
            canned_stdout=canned_stdout,
            canned_usage=dict(_OK_USAGE),
        )

    return _factory


def _entry(entry_id: str, expected_outcome: str) -> dict[str, object]:
    return {
        "id": entry_id,
        "source": "synthetic-test",
        "prompt_substitutions": {"issue_body": "do the thing"},
        "expected_outcome": expected_outcome,
        "judge_rubric": "Score 10 if the verdict is reasonable.",
    }


def _run_single(
    role: str,
    transcript: str,
    expected_outcome: str,
    stub_judge_factory: Callable[[str], ModelClient],
    fixed_now: Callable[[], str],
):
    report = run(
        role=role,
        models=["anthropic_cli/claude-sonnet-4-6"],
        judges=["anthropic_cli/claude-sonnet-4-6"],
        suite=[_entry(f"{role}-verdict-001", expected_outcome)],
        model_client_factory=_verdict_model_factory(transcript),
        judge_client_factory=stub_judge_factory,
        now=fixed_now,
    )
    assert len(report.rows) == 1
    return report.rows[0]


# ---------------------------------------------------------------------------
# triage: expected_outcome in {ACCEPT, REJECT}; parsed via .decision.
# ---------------------------------------------------------------------------


def test_triage_matching_verdict_is_correct(
    stub_judge_factory: Callable[[str], ModelClient],
    fixed_now: Callable[[], str],
) -> None:
    row = _run_single(
        "triage",
        "VERDICT: ACCEPT\nREASON: in scope, HI-1.\n",
        "ACCEPT",
        stub_judge_factory,
        fixed_now,
    )
    assert row.error is None
    assert row.parse_ok is True
    assert row.parsed_verdict == "ACCEPT"
    assert row.expected_outcome == "ACCEPT"
    assert row.verdict_correct is True
    # Judge score is a SECONDARY signal, still computed (stub judge -> 7.0).
    assert row.judge_scores.mean == 7.0


def test_triage_mismatched_verdict_is_incorrect(
    stub_judge_factory: Callable[[str], ModelClient],
    fixed_now: Callable[[], str],
) -> None:
    row = _run_single(
        "triage",
        "VERDICT: REJECT\nREASON: out of scope.\n",
        "ACCEPT",
        stub_judge_factory,
        fixed_now,
    )
    assert row.parse_ok is True  # a real REJECT verdict parsed fine
    assert row.parsed_verdict == "REJECT"
    assert row.expected_outcome == "ACCEPT"
    assert row.verdict_correct is False
    # The judge still scored 7.0 -- proving accuracy is INDEPENDENT of the judge.
    assert row.judge_scores.mean == 7.0


def test_triage_unparseable_transcript_is_parse_fail_and_incorrect(
    stub_judge_factory: Callable[[str], ModelClient],
    fixed_now: Callable[[], str],
) -> None:
    row = _run_single(
        "triage",
        "I think this issue is fine but I forgot to emit a verdict line.",
        "ACCEPT",
        stub_judge_factory,
        fixed_now,
    )
    assert row.parse_ok is False
    # Production parser reject-biases to NEEDS_CLARIFICATION on parse failure.
    assert row.parsed_verdict == "NEEDS_CLARIFICATION"
    # An unparseable verdict is a WRONG verdict.
    assert row.verdict_correct is False
    # Judge still computed separately.
    assert row.judge_scores.mean == 7.0


# ---------------------------------------------------------------------------
# validator (+ aliases): expected in {PASS, NEEDS_FIX, REJECT}; via .outcome.
# ---------------------------------------------------------------------------


def test_validator_matching_verdict_is_correct(
    stub_judge_factory: Callable[[str], ModelClient],
    fixed_now: Callable[[], str],
) -> None:
    row = _run_single(
        "validator",
        "VERDICT: PASS\nREASON: HI-1 + HI-2 satisfied.\n",
        "PASS",
        stub_judge_factory,
        fixed_now,
    )
    assert row.parse_ok is True
    assert row.parsed_verdict == "PASS"
    assert row.expected_outcome == "PASS"
    assert row.verdict_correct is True
    assert row.judge_scores.mean == 7.0


def test_validator_mismatched_verdict_is_incorrect(
    stub_judge_factory: Callable[[str], ModelClient],
    fixed_now: Callable[[], str],
) -> None:
    row = _run_single(
        "validator",
        "VERDICT: NEEDS_FIX\nREASON: missing tests.\n",
        "PASS",
        stub_judge_factory,
        fixed_now,
    )
    assert row.parse_ok is True
    assert row.parsed_verdict == "NEEDS_FIX"
    assert row.verdict_correct is False
    assert row.judge_scores.mean == 7.0


def test_validator_unparseable_transcript_is_parse_fail_and_incorrect(
    stub_judge_factory: Callable[[str], ModelClient],
    fixed_now: Callable[[], str],
) -> None:
    row = _run_single(
        "validator",
        "The diff looks acceptable overall, no verdict line here.",
        "PASS",
        stub_judge_factory,
        fixed_now,
    )
    assert row.parse_ok is False
    # Production validator reject-biases to NEEDS_FIX on parse failure.
    assert row.parsed_verdict == "NEEDS_FIX"
    assert row.verdict_correct is False
    assert row.judge_scores.mean == 7.0


@pytest.mark.parametrize("role", ["validator_primary", "validator_adversarial"])
def test_validator_aliases_are_deterministically_scored(
    role: str,
    stub_judge_factory: Callable[[str], ModelClient],
    fixed_now: Callable[[], str],
) -> None:
    """The validator aliases share the critic prompt AND the validator
    parse_verdict, so they too get deterministic accuracy scoring."""
    row = _run_single(
        role,
        "VERDICT: REJECT\nREASON: protected-file edit.\n",
        "REJECT",
        stub_judge_factory,
        fixed_now,
    )
    assert row.parse_ok is True
    assert row.parsed_verdict == "REJECT"
    assert row.verdict_correct is True


# ---------------------------------------------------------------------------
# Non-verdict roles + edge cases leave all four verdict fields None.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("role", ["retro", "replay"])
def test_non_verdict_roles_leave_verdict_fields_none(
    role: str,
    stub_judge_factory: Callable[[str], ModelClient],
    fixed_now: Callable[[], str],
) -> None:
    """retro / replay have no production parse_verdict, so their rows are NOT
    deterministically scored -- verdict fields stay None, judge scoring intact."""
    report = run(
        role=role,
        models=["anthropic_cli/claude-sonnet-4-6"],
        judges=["anthropic_cli/claude-sonnet-4-6"],
        suite=[_entry(f"{role}-001", "NO_ACTION")],
        model_client_factory=_verdict_model_factory("VERDICT: PASS\n"),
        judge_client_factory=stub_judge_factory,
        now=fixed_now,
    )
    row = report.rows[0]
    assert row.expected_outcome is None
    assert row.parsed_verdict is None
    assert row.verdict_correct is None
    assert row.parse_ok is None
    # Judge scoring is unaffected for non-verdict roles.
    assert row.judge_scores.mean == 7.0


def test_coder_role_leaves_verdict_fields_none(
    stub_judge_factory: Callable[[str], ModelClient],
    fixed_now: Callable[[], str],
) -> None:
    """A coder row (diff-scored) never gets verdict fields -- even though its
    entry carries an expected_outcome (PR_MERGEABLE), it is not a verdict role."""
    report = run(
        role="coder",
        models=["ollama_agentic/qwen2.5-coder:7b"],
        judges=["anthropic_cli/claude-sonnet-4-6"],
        suite=[_entry("coder-001", "PR_MERGEABLE")],
        model_client_factory=_verdict_model_factory("VERDICT: PASS\n"),
        judge_client_factory=stub_judge_factory,
        now=fixed_now,
    )
    row = report.rows[0]
    assert row.expected_outcome is None
    assert row.parsed_verdict is None
    assert row.verdict_correct is None
    assert row.parse_ok is None


def test_verdict_role_without_expected_outcome_is_not_scored(
    stub_judge_factory: Callable[[str], ModelClient],
    fixed_now: Callable[[], str],
) -> None:
    """A verdict entry with no expected_outcome has no accuracy target, so it
    is not deterministically scored (all four fields None)."""
    entry = {
        "id": "triage-no-target",
        "source": "synthetic",
        "prompt_substitutions": {"issue_body": "x"},
        "judge_rubric": "score it",
    }
    report = run(
        role="triage",
        models=["anthropic_cli/claude-sonnet-4-6"],
        judges=["anthropic_cli/claude-sonnet-4-6"],
        suite=[entry],
        model_client_factory=_verdict_model_factory("VERDICT: ACCEPT\n"),
        judge_client_factory=stub_judge_factory,
        now=fixed_now,
    )
    row = report.rows[0]
    assert row.expected_outcome is None
    assert row.verdict_correct is None
    assert row.parse_ok is None


def test_verdict_role_error_row_leaves_verdict_fields_none(
    stub_judge_factory: Callable[[str], ModelClient],
    fixed_now: Callable[[], str],
) -> None:
    """A verdict row whose model invocation FAILED has no transcript to parse,
    so verdict scoring is skipped and the fields stay None (the error field
    carries the story)."""

    def failing_factory(spec: str) -> ModelClient:
        return StubClient(provider="anthropic_cli", raise_exc=RuntimeError("boom"))

    report = run(
        role="triage",
        models=["anthropic_cli/claude-sonnet-4-6"],
        judges=["anthropic_cli/claude-sonnet-4-6"],
        suite=[_entry("triage-err", "ACCEPT")],
        model_client_factory=failing_factory,
        judge_client_factory=stub_judge_factory,
        now=fixed_now,
    )
    row = report.rows[0]
    assert row.error is not None
    assert row.expected_outcome is None
    assert row.parsed_verdict is None
    assert row.verdict_correct is None
    assert row.parse_ok is None


def test_verdict_scoring_uses_production_parser_case_normalized(
    stub_judge_factory: Callable[[str], ModelClient],
    fixed_now: Callable[[], str],
) -> None:
    """A lowercase expected_outcome still matches -- accuracy compares the
    production-parsed (upper) verdict against the case-normalized expected."""
    row = _run_single(
        "triage",
        "verdict: accept\n",  # production parser is case-insensitive
        "accept",
        stub_judge_factory,
        fixed_now,
    )
    assert row.parsed_verdict == "ACCEPT"
    assert row.verdict_correct is True
