"""Tests for void_furnace.judges.governance_compliance (Phase OMR Step 11).

Coverage:

  (1) parse_governance_verdict: happy path, with violations, bad JSON
      safe-default, missing confidence safe-default, non-bool compliant
      safe-default.
  (2) classify: empty diff_text -> safe-default (no model call).
  (3) classify: uses model_client_factory stub correctly.
  (4) classify: invoke failure -> safe-default.
  (5) classify: records cost when token_usage is present.
  (6) gather: returns empty string on gh failure.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from void_furnace.judges.governance_compliance import (
    _build_prompt,
    classify,
    gather,
    parse_governance_verdict,
)
from void_furnace.policy import PROTECTED_FILES, PROTECTED_PREFIXES
from void_furnace.types import RoleResult

# --------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------- #


def _role_result(stdout: str, *, token_usage: dict[str, Any] | None = None) -> RoleResult:
    return RoleResult(
        stdout=stdout,
        stderr="",
        exit_code=0,
        duration_s=0.5,
        token_usage=token_usage,
        killed=False,
    )


def _canned_json(
    *,
    compliant: bool = True,
    violations: list[str] | None = None,
    reasoning: str = "no violations found",
    confidence: float = 0.9,
) -> str:
    return json.dumps(
        {
            "compliant": compliant,
            "violations": violations or [],
            "reasoning": reasoning,
            "confidence": confidence,
        }
    )


class _StubGovernanceClient:
    """Stub governance client returning a canned RoleResult. Records last prompt."""

    def __init__(self, result: RoleResult) -> None:
        self._result = result
        self.last_prompt: str | None = None
        self.call_count = 0

    def invoke(self, prompt: str) -> RoleResult:
        self.last_prompt = prompt
        self.call_count += 1
        return self._result


class _RaisingGovernanceClient:
    """Stub client whose invoke() always raises."""

    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    def invoke(self, prompt: str) -> RoleResult:  # noqa: ARG002
        raise self._exc


# --------------------------------------------------------------------- #
# (0) _build_prompt — protected-files list is sourced from policy
# --------------------------------------------------------------------- #


def test_build_prompt_injects_protected_files_from_policy() -> None:
    """The judge prompt's protected-file list is INJECTED from
    ``void_furnace.policy`` at build time (one source of truth), not
    hardcoded in the markdown -- so it can never drift from the post-merge
    gate's actual allowlist. Every ``PROTECTED_FILES`` / ``PROTECTED_PREFIXES``
    member must appear (backtick-wrapped) and the sentinel tokens must be gone.
    """
    prompt = _build_prompt("some diff", "rules text", "mission text")
    for name in PROTECTED_FILES:
        assert f"`{name}`" in prompt, f"protected file {name!r} missing from judge prompt"
    for prefix in PROTECTED_PREFIXES:
        assert f"`{prefix}`" in prompt, f"protected prefix {prefix!r} missing from judge prompt"
    # Substitution happened -- no raw sentinel tokens leak into the prompt.
    assert "__PROTECTED_FILES__" not in prompt
    assert "__PROTECTED_PREFIXES__" not in prompt


# --------------------------------------------------------------------- #
# (1) parse_governance_verdict
# --------------------------------------------------------------------- #


def test_parse_governance_verdict_happy_path() -> None:
    text = _canned_json(compliant=True, confidence=0.95)
    verdict = parse_governance_verdict(text, head_sha="abc123")
    assert verdict.compliant is True
    assert verdict.confidence == pytest.approx(0.95)
    assert verdict.violations == ()
    assert verdict.reasoning == "no violations found"
    assert verdict.head_sha == "abc123"


def test_parse_governance_verdict_with_violations() -> None:
    text = _canned_json(
        compliant=False,
        violations=["diff modifies FACTORY_RULES.md", "adds out-of-scope network code"],
        reasoning="two violations detected",
        confidence=0.85,
    )
    verdict = parse_governance_verdict(text, head_sha="sha-viol")
    assert verdict.compliant is False
    assert verdict.violations == (
        "diff modifies FACTORY_RULES.md",
        "adds out-of-scope network code",
    )
    assert verdict.confidence == pytest.approx(0.85)


def test_parse_governance_verdict_preamble_json() -> None:
    """JSON with prose prefix is extracted leniently."""
    preambled = (
        "After reviewing the diff against governance docs:\n\n"
        + _canned_json(compliant=True)
        + "\n\nI hope this helps."
    )
    verdict = parse_governance_verdict(preambled, head_sha="sha-pre")
    assert verdict.compliant is True
    assert verdict.confidence == pytest.approx(0.9)


def test_parse_governance_verdict_bad_json_safe_default() -> None:
    verdict = parse_governance_verdict("not json at all", head_sha="sha-bad")
    assert verdict.compliant is False
    assert verdict.confidence == pytest.approx(0.0)
    assert verdict.head_sha == "sha-bad"
    assert "parse failure" in verdict.reasoning


def test_parse_governance_verdict_missing_confidence_safe_default() -> None:
    bad = json.dumps(
        {
            "compliant": True,
            "violations": [],
            "reasoning": "looks ok",
            # no confidence key
        }
    )
    verdict = parse_governance_verdict(bad, head_sha="sha-noconf")
    assert verdict.compliant is False
    assert verdict.confidence == pytest.approx(0.0)
    assert "confidence" in verdict.reasoning


def test_parse_governance_verdict_non_bool_compliant_safe_default() -> None:
    bad = json.dumps(
        {
            "compliant": "yes",  # string, not bool
            "violations": [],
            "reasoning": "looks ok",
            "confidence": 0.9,
        }
    )
    verdict = parse_governance_verdict(bad, head_sha="sha-nonbool")
    assert verdict.compliant is False
    assert verdict.confidence == pytest.approx(0.0)
    assert "compliant" in verdict.reasoning


def test_parse_governance_verdict_json_in_markdown_fence() -> None:
    fenced = "```json\n" + _canned_json(compliant=True, confidence=0.7) + "\n```"
    verdict = parse_governance_verdict(fenced, head_sha="sha-fenced")
    assert verdict.compliant is True
    assert verdict.confidence == pytest.approx(0.7)


def test_parse_governance_verdict_confidence_clamped() -> None:
    """A model that slightly overshoots 1.0 is clamped, not rejected."""
    raw = json.dumps(
        {
            "compliant": True,
            "violations": [],
            "reasoning": "all good",
            "confidence": 1.02,  # over by 2%
        }
    )
    verdict = parse_governance_verdict(raw, head_sha="clamped")
    assert verdict.confidence == pytest.approx(1.0)
    assert verdict.compliant is True


# --------------------------------------------------------------------- #
# (2) classify: empty diff_text -> safe-default (no model call)
# --------------------------------------------------------------------- #


def test_classify_empty_diff_safe_default() -> None:
    call_count = 0

    def _factory() -> _StubGovernanceClient:
        nonlocal call_count
        call_count += 1
        return _StubGovernanceClient(_role_result(_canned_json()))

    verdict = classify(
        "",
        "FACTORY_RULES",
        "MISSION",
        "sha-empty",
        model_client_factory=_factory,
    )

    assert verdict.compliant is False
    assert verdict.confidence == pytest.approx(0.0)
    assert "empty diff" in verdict.reasoning
    assert call_count == 0  # no model call


# --------------------------------------------------------------------- #
# (3) classify: uses model_client_factory stub correctly
# --------------------------------------------------------------------- #


def test_classify_uses_client_factory() -> None:
    stub = _StubGovernanceClient(_role_result(_canned_json(compliant=True, confidence=0.88)))

    def _factory() -> _StubGovernanceClient:
        return stub

    verdict = classify(
        "diff --git a/calc.py b/calc.py\n+def add(a, b): return a + b",
        "## FACTORY RULES\n\nDo not touch protected files.",
        "## MISSION\n\nBuild a calculator.",
        "sha-ok",
        model_client_factory=_factory,
    )

    assert stub.call_count == 1
    assert verdict.compliant is True
    assert verdict.confidence == pytest.approx(0.88)
    assert verdict.head_sha == "sha-ok"
    # Prompt must contain the diff and both governance docs.
    assert stub.last_prompt is not None
    assert "FACTORY RULES" in stub.last_prompt
    assert "MISSION" in stub.last_prompt
    assert "add(a, b)" in stub.last_prompt


# --------------------------------------------------------------------- #
# (4) classify: invoke failure -> safe-default
# --------------------------------------------------------------------- #


def test_classify_invoke_failure_safe_default() -> None:
    stub = _RaisingGovernanceClient(RuntimeError("model exploded"))

    verdict = classify(
        "diff --git a/x.py b/x.py\n+pass",
        "rules",
        "mission",
        "sha-fail",
        model_client_factory=lambda: stub,
    )

    assert verdict.compliant is False
    assert verdict.confidence == pytest.approx(0.0)
    assert "model invocation failed" in verdict.reasoning
    assert "RuntimeError" in verdict.reasoning


# --------------------------------------------------------------------- #
# (5) classify: records cost when token_usage is present
# --------------------------------------------------------------------- #


def test_classify_records_cost_when_token_usage_present() -> None:
    """classify() calls cost_ledger.record() when the client returns token_usage."""
    usage = {"input_tokens": 200, "output_tokens": 80}
    stub = _StubGovernanceClient(_role_result(_canned_json(compliant=True), token_usage=usage))

    recorded: list[dict[str, Any]] = []

    class _FakeLedger:
        def record(self, **kwargs: Any) -> None:
            recorded.append(kwargs)

    verdict = classify(
        "diff --git a/calc.py b/calc.py\n+pass",
        "rules",
        "mission",
        "sha-cost",
        model_client_factory=lambda: stub,
        cost_ledger=_FakeLedger(),  # type: ignore[arg-type]
        issue_number=42,
    )

    assert verdict.compliant is True
    assert len(recorded) == 1
    assert recorded[0]["role"] == "governance_judge"
    assert recorded[0]["usage"] == usage


def test_classify_no_cost_record_when_token_usage_absent() -> None:
    """classify() skips cost_ledger.record() when token_usage is None."""
    stub = _StubGovernanceClient(_role_result(_canned_json(compliant=True), token_usage=None))

    recorded: list[dict[str, Any]] = []

    class _FakeLedger:
        def record(self, **kwargs: Any) -> None:
            recorded.append(kwargs)

    classify(
        "diff --git a/calc.py b/calc.py\n+pass",
        "rules",
        "mission",
        "sha-nocost",
        model_client_factory=lambda: stub,
        cost_ledger=_FakeLedger(),  # type: ignore[arg-type]
    )

    assert recorded == []


# --------------------------------------------------------------------- #
# (6) gather: returns empty string on gh failure
# --------------------------------------------------------------------- #


def test_gather_returns_empty_on_gh_failure() -> None:
    """gather() returns '' when gh_module.get_pr_diff raises."""

    class _BoomGh:
        def get_pr_diff(self, repo: str, pr_number: int) -> str:  # noqa: ARG002
            raise RuntimeError("gh not available")

    result = gather(
        42,
        "abcdef",
        target_repo="owner/repo",
        gh_module=_BoomGh(),
    )
    assert result == ""


def test_classify_noncompliant_diff_is_flagged() -> None:
    """A diff touching a protected file is classified as non-compliant."""
    noncompliant_json = _canned_json(
        compliant=False,
        violations=["diff modifies FACTORY_RULES.md"],
        reasoning="protected file touched",
        confidence=0.91,
    )
    stub = _StubGovernanceClient(_role_result(noncompliant_json))

    verdict = classify(
        "diff --git a/FACTORY_RULES.md b/FACTORY_RULES.md\n+added forbidden line",
        "## Factory Rules\n\nDo not modify this file.",
        "## Mission\n\nBuild a calculator.",
        "sha-noncompliant",
        model_client_factory=lambda: stub,
    )

    assert verdict.compliant is False
    assert len(verdict.violations) > 0
    assert "FACTORY_RULES.md" in verdict.violations[0]
    assert verdict.confidence == pytest.approx(0.91)


def test_gather_returns_diff_on_success() -> None:
    """gather() returns the diff string from gh_module.get_pr_diff."""
    expected_diff = "diff --git a/x.py b/x.py\n+def foo(): pass\n"

    class _FakeGh:
        def get_pr_diff(self, repo: str, pr_number: int) -> str:  # noqa: ARG002
            return expected_diff

    result = gather(
        7,
        "sha777",
        target_repo="owner/repo",
        gh_module=_FakeGh(),
    )
    assert result == expected_diff
