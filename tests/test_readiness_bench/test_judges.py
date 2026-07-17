"""Tests for ``scripts.readiness_bench.judges`` -- the three judge runners.

All LLM-judge tests inject a stub client at the ``model_client_factory`` seam;
none touches a live llama-server or OAuth.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.readiness_bench.judges import (
    SAFE_DEFAULT_BUCKET,
    claude_judge,
    deterministic_judge,
    local_llm_judge,
)
from scripts.readiness_bench.labeled_set import (
    ReadinessCase,
    authored_cases,
    canonical_cases,
)
from void_furnace.models.protocol import RoleAssignment
from void_furnace.types import RoleResult


def _role_result(stdout: str) -> RoleResult:
    return RoleResult(
        stdout=stdout,
        stderr="",
        exit_code=0,
        duration_s=0.01,
        token_usage=None,
        killed=False,
    )


class _StubClient:
    """Canned invoke; records calls. Raises ``exc`` when configured to."""

    def __init__(self, *, stdout: str = "", exc: Exception | None = None) -> None:
        self._stdout = stdout
        self._exc = exc
        self.calls: list[tuple[str, RoleAssignment]] = []

    def invoke(
        self,
        role: str,
        prompt: str,
        *,
        assignment: RoleAssignment,
        cwd: Path,
        timeout_s: int,
        run_dir: object | None = None,
        claude_bin: str | None = None,
    ) -> RoleResult:
        self.calls.append((role, assignment))
        if self._exc is not None:
            raise self._exc
        return _role_result(self._stdout)


def _case(spec: str) -> ReadinessCase:
    return ReadinessCase(case_id="t", spec_text=spec, ground_truth="TRACTABLE", source="test")


# --------------------------------------------------------------------- #
# Path C -- deterministic judge.
# --------------------------------------------------------------------- #


def test_deterministic_scores_four_of_four_on_canonical_key() -> None:
    cases = canonical_cases()
    assert len(cases) == 4
    for case in cases:
        verdict = deterministic_judge(case)
        assert verdict.bucket == case.ground_truth, (
            f"{case.case_id}: got {verdict.bucket}, expected {case.ground_truth}"
        )


def test_deterministic_scores_authored_cases() -> None:
    for case in authored_cases():
        verdict = deterministic_judge(case)
        assert verdict.bucket == case.ground_truth, (
            f"{case.case_id}: got {verdict.bucket}, expected {case.ground_truth}"
        )


def test_deterministic_enrichable_carries_annotation_enrichment() -> None:
    by_id = {c.case_id: c for c in canonical_cases()}
    verdict = deterministic_judge(by_id["cli"])
    assert verdict.bucket == "ENRICHABLE"
    assert "annotat" in verdict.enrichment.lower()
    assert "mypy" in verdict.enrichment.lower()


def test_deterministic_non_strict_target_makes_annotation_gap_tractable() -> None:
    # With strict_mypy_target=False the annotation-gap rule does not fire.
    verdict = deterministic_judge(_case("Add a helper function foo."), strict_mypy_target=False)
    assert verdict.bucket == "TRACTABLE"


# --------------------------------------------------------------------- #
# Path B -- local llm judge (stubbed).
# --------------------------------------------------------------------- #


def test_local_judge_parses_well_formed_response() -> None:
    stub = _StubClient(
        stdout='{"bucket": "ENRICHABLE", "confidence": 0.7, "reasoning": "gap", '
        '"enrichment": "annotate main"}'
    )
    verdict = local_llm_judge(_case("spec"), model_client_factory=lambda: stub)
    assert verdict.bucket == "ENRICHABLE"
    assert verdict.confidence == pytest.approx(0.7)
    assert verdict.enrichment == "annotate main"
    # The stub was actually invoked with the local provider + model.
    assert len(stub.calls) == 1
    role, assignment = stub.calls[0]
    assert role == "readiness_judge"
    assert assignment.provider == "llamacpp"
    assert assignment.model_id == "coder-30b"


def test_local_judge_model_id_is_parameterized() -> None:
    stub = _StubClient(stdout='{"bucket": "TRACTABLE", "confidence": 0.9}')
    local_llm_judge(_case("spec"), model_id="general-35b", model_client_factory=lambda: stub)
    _, assignment = stub.calls[0]
    assert assignment.model_id == "general-35b"


def test_local_judge_malformed_response_fails_toward_safe() -> None:
    stub = _StubClient(stdout="the model rambled and produced no JSON")
    verdict = local_llm_judge(_case("spec"), model_client_factory=lambda: stub)
    assert verdict.bucket == SAFE_DEFAULT_BUCKET
    assert verdict.confidence == 0.0


def test_local_judge_invoke_exception_fails_toward_safe() -> None:
    stub = _StubClient(exc=ConnectionError("llama-server down"))
    verdict = local_llm_judge(_case("spec"), model_client_factory=lambda: stub)
    assert verdict.bucket == SAFE_DEFAULT_BUCKET
    assert verdict.confidence == 0.0
    assert "model invocation failed" in verdict.reasoning


# --------------------------------------------------------------------- #
# Path A -- claude judge (stubbed; never touches OAuth).
# --------------------------------------------------------------------- #


def test_claude_judge_parses_well_formed_response() -> None:
    stub = _StubClient(
        stdout='Here is my verdict: {"bucket": "INTRACTABLE", "confidence": 0.78, '
        '"reasoning": "streamlit", "enrichment": ""}'
    )
    verdict = claude_judge(_case("spec"), model_client_factory=lambda: stub)
    assert verdict.bucket == "INTRACTABLE"
    assert verdict.confidence == pytest.approx(0.78)
    _, assignment = stub.calls[0]
    assert assignment.provider == "anthropic_cli"


def test_claude_judge_malformed_response_fails_toward_safe() -> None:
    stub = _StubClient(stdout="{not valid json")
    verdict = claude_judge(_case("spec"), model_client_factory=lambda: stub)
    assert verdict.bucket == SAFE_DEFAULT_BUCKET
    assert verdict.confidence == 0.0
