"""Tests for void_furnace.judges.ui_visual_judge (Phase OMR Step 10).

Coverage:

  (1) parse_ui_verdict: happy path, preamble JSON, bad JSON safe-default,
      missing confidence safe-default.
  (2) classify: empty image_paths -> safe-default (no model call).
  (3) classify: uses model_client_factory stub correctly.
  (4) gather: graceful degrade when launch_and_capture raises/fails.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from void_furnace.judges.ui_visual_judge import (
    classify,
    gather,
    parse_ui_verdict,
)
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
    layout_ok: bool = True,
    usability_score: float = 0.8,
    issues: list[str] | None = None,
    reasoning: str = "looks like a calculator",
    confidence: float = 0.9,
) -> str:
    return json.dumps(
        {
            "layout_ok": layout_ok,
            "usability_score": usability_score,
            "issues": issues or [],
            "reasoning": reasoning,
            "confidence": confidence,
        }
    )


class _StubVlClient:
    """Stub VL client returning a canned RoleResult. Records last prompt."""

    def __init__(self, result: RoleResult) -> None:
        self._result = result
        self.last_prompt: str | None = None
        self.call_count = 0

    def invoke(self, prompt: str) -> RoleResult:
        self.last_prompt = prompt
        self.call_count += 1
        return self._result


class _RaisingVlClient:
    """Stub client whose invoke() always raises."""

    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    def invoke(self, prompt: str) -> RoleResult:  # noqa: ARG002
        raise self._exc


# --------------------------------------------------------------------- #
# (1) parse_ui_verdict
# --------------------------------------------------------------------- #


def test_parse_ui_verdict_happy_path() -> None:
    text = _canned_json(layout_ok=True, usability_score=0.85, confidence=0.95)
    verdict = parse_ui_verdict(text, head_sha="abc123")
    assert verdict.layout_ok is True
    assert verdict.usability_score == pytest.approx(0.85)
    assert verdict.confidence == pytest.approx(0.95)
    assert verdict.issues == ()
    assert verdict.reasoning == "looks like a calculator"
    assert verdict.head_sha == "abc123"


def test_parse_ui_verdict_with_issues() -> None:
    text = _canned_json(layout_ok=False, usability_score=0.2, issues=["button X cut off"])
    verdict = parse_ui_verdict(text, head_sha="sha1")
    assert verdict.layout_ok is False
    assert verdict.issues == ("button X cut off",)
    assert verdict.usability_score == pytest.approx(0.2)


def test_parse_ui_verdict_preamble_json() -> None:
    """JSON with prose prefix is extracted leniently."""
    preambled = (
        "Based on the screenshots, here is my assessment:\n\n"
        + _canned_json(layout_ok=True, usability_score=0.7)
        + "\n\nI hope that helps."
    )
    verdict = parse_ui_verdict(preambled, head_sha="sha2")
    assert verdict.layout_ok is True
    assert verdict.usability_score == pytest.approx(0.7)
    assert verdict.confidence == pytest.approx(0.9)


def test_parse_ui_verdict_bad_json_safe_default() -> None:
    verdict = parse_ui_verdict("not json at all", head_sha="sha3")
    assert verdict.layout_ok is False
    assert verdict.confidence == pytest.approx(0.0)
    assert verdict.head_sha == "sha3"
    assert "parse failure" in verdict.reasoning


def test_parse_ui_verdict_missing_confidence_safe_default() -> None:
    bad = json.dumps(
        {
            "layout_ok": True,
            "usability_score": 0.8,
            "issues": [],
            "reasoning": "looks ok",
            # no confidence key
        }
    )
    verdict = parse_ui_verdict(bad, head_sha="sha4")
    assert verdict.layout_ok is False
    assert verdict.confidence == pytest.approx(0.0)
    assert "confidence" in verdict.reasoning


def test_parse_ui_verdict_non_bool_layout_ok_safe_default() -> None:
    bad = json.dumps(
        {
            "layout_ok": "yes",  # string, not bool
            "usability_score": 0.8,
            "issues": [],
            "reasoning": "looks ok",
            "confidence": 0.9,
        }
    )
    verdict = parse_ui_verdict(bad, head_sha="sha5")
    assert verdict.layout_ok is False
    assert verdict.confidence == pytest.approx(0.0)
    assert "layout_ok" in verdict.reasoning


def test_parse_ui_verdict_missing_usability_score_safe_default() -> None:
    bad = json.dumps(
        {
            "layout_ok": True,
            # no usability_score
            "issues": [],
            "reasoning": "looks ok",
            "confidence": 0.9,
        }
    )
    verdict = parse_ui_verdict(bad, head_sha="sha6")
    assert verdict.layout_ok is False
    assert verdict.confidence == pytest.approx(0.0)
    assert "usability_score" in verdict.reasoning


def test_parse_ui_verdict_json_in_markdown_fence() -> None:
    fenced = "```json\n" + _canned_json(layout_ok=True, usability_score=0.6) + "\n```"
    verdict = parse_ui_verdict(fenced, head_sha="sha7")
    assert verdict.layout_ok is True
    assert verdict.usability_score == pytest.approx(0.6)


def test_parse_ui_verdict_usability_score_clamped() -> None:
    """A model that slightly overshoots 1.0 is clamped, not rejected."""
    raw = json.dumps(
        {
            "layout_ok": True,
            "usability_score": 1.05,  # over by 5%
            "issues": [],
            "reasoning": "x",
            "confidence": 0.9,
        }
    )
    verdict = parse_ui_verdict(raw, head_sha="clamped")
    assert verdict.usability_score == pytest.approx(1.0)
    assert verdict.layout_ok is True


# --------------------------------------------------------------------- #
# (2) classify: empty image_paths -> safe-default (no model call)
# --------------------------------------------------------------------- #


def test_classify_no_screenshots_safe_default() -> None:
    call_count = 0

    def _factory() -> _StubVlClient:
        nonlocal call_count
        call_count += 1
        return _StubVlClient(_role_result(_canned_json()))

    verdict = classify([], "MISSION: make a calculator", "sha-empty", model_client_factory=_factory)

    assert verdict.layout_ok is False
    assert verdict.confidence == pytest.approx(0.0)
    assert "no screenshots" in verdict.reasoning
    assert call_count == 0  # no model call


# --------------------------------------------------------------------- #
# (3) classify: uses model_client_factory stub correctly
# --------------------------------------------------------------------- #


def test_classify_uses_client_factory(tmp_path: Path) -> None:
    # Create a tiny fake PNG file (1 byte; base64 overhead doesn't matter here).
    png = tmp_path / "root.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\nfake")

    stub = _StubVlClient(_role_result(_canned_json(layout_ok=True, usability_score=0.75)))

    def _factory() -> _StubVlClient:
        return stub

    verdict = classify([png], "MISSION text", "sha-ok", model_client_factory=_factory)

    assert stub.call_count == 1
    assert verdict.layout_ok is True
    assert verdict.usability_score == pytest.approx(0.75)
    assert verdict.head_sha == "sha-ok"
    # Prompt must contain the image base64 tag and MISSION.
    assert stub.last_prompt is not None
    assert "<image>" in stub.last_prompt
    assert "MISSION text" in stub.last_prompt


def test_classify_invoke_failure_safe_default(tmp_path: Path) -> None:
    png = tmp_path / "root.png"
    png.write_bytes(b"\x89PNG fake")

    stub = _RaisingVlClient(RuntimeError("model exploded"))

    verdict = classify([png], "MISSION", "sha-fail", model_client_factory=lambda: stub)

    assert verdict.layout_ok is False
    assert verdict.confidence == pytest.approx(0.0)
    assert "model invocation failed" in verdict.reasoning
    assert "RuntimeError" in verdict.reasoning


def test_classify_malformed_response_safe_default(tmp_path: Path) -> None:
    png = tmp_path / "root.png"
    png.write_bytes(b"\x89PNG fake")
    stub = _StubVlClient(_role_result("this is not json"))
    verdict = classify([png], "MISSION", "sha-bad", model_client_factory=lambda: stub)
    assert verdict.layout_ok is False
    assert verdict.confidence == pytest.approx(0.0)


def test_classify_head_sha_threaded(tmp_path: Path) -> None:
    png = tmp_path / "root.png"
    png.write_bytes(b"\x89PNG fake")
    stub = _StubVlClient(_role_result(_canned_json(layout_ok=True, usability_score=0.5)))
    verdict = classify([png], "MISSION", "deadbeef1234", model_client_factory=lambda: stub)
    assert verdict.head_sha == "deadbeef1234"


# --------------------------------------------------------------------- #
# (4) gather: graceful degrade when launch_and_capture fails
# --------------------------------------------------------------------- #


def test_gather_degrade_on_launch_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """gather() returns [] when launch_and_capture raises."""
    import void_furnace.judges.ui_capture as ui_capture

    def _boom(*_args: Any, **_kwargs: Any) -> list[Path]:
        raise RuntimeError("streamlit not installed")

    monkeypatch.setattr(ui_capture, "launch_and_capture", _boom)

    result = gather(
        42,
        "abcdef",
        target_repo_path=tmp_path,
        out_dir=tmp_path / "shots",
    )
    assert result == []


def test_gather_degrade_on_empty_return(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """gather() returns [] when launch_and_capture returns []."""
    import void_furnace.judges.ui_capture as ui_capture

    monkeypatch.setattr(ui_capture, "launch_and_capture", lambda *_a, **_k: [])

    result = gather(
        7,
        "sha777",
        target_repo_path=tmp_path,
        out_dir=tmp_path / "shots",
    )
    assert result == []


# --------------------------------------------------------------------- #
# (5) classify: cost-ledger attribution when token_usage is present
# --------------------------------------------------------------------- #


def test_classify_records_cost_when_token_usage_present(tmp_path: Path) -> None:
    """classify() calls cost_ledger.record() when the client returns token_usage."""
    png = tmp_path / "root.png"
    png.write_bytes(b"\x89PNG fake")

    usage = {"input_tokens": 100, "output_tokens": 50}
    stub = _StubVlClient(_role_result(_canned_json(layout_ok=True), token_usage=usage))

    recorded: list[dict[str, Any]] = []

    class _FakeLedger:
        def record(self, **kwargs: Any) -> None:
            recorded.append(kwargs)

    verdict = classify(
        [png],
        "MISSION text",
        "sha-cost",
        model_client_factory=lambda: stub,
        cost_ledger=_FakeLedger(),  # type: ignore[arg-type]
        issue_number=7,
    )

    assert verdict.layout_ok is True
    assert len(recorded) == 1
    assert recorded[0]["role"] == "ui_judge"
    assert recorded[0]["usage"] == usage


def test_classify_no_cost_record_when_token_usage_absent(tmp_path: Path) -> None:
    """classify() skips cost_ledger.record() when token_usage is None."""
    png = tmp_path / "root.png"
    png.write_bytes(b"\x89PNG fake")

    stub = _StubVlClient(_role_result(_canned_json(layout_ok=True), token_usage=None))

    recorded: list[dict[str, Any]] = []

    class _FakeLedger:
        def record(self, **kwargs: Any) -> None:
            recorded.append(kwargs)

    classify(
        [png],
        "MISSION text",
        "sha-nocost",
        model_client_factory=lambda: stub,
        cost_ledger=_FakeLedger(),  # type: ignore[arg-type]
    )

    assert recorded == []


def test_gather_returns_paths_on_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """gather() returns screenshot paths when launch_and_capture succeeds."""
    import void_furnace.judges.ui_capture as ui_capture

    fake_png = tmp_path / "root.png"
    fake_png.write_bytes(b"PNG")
    monkeypatch.setattr(ui_capture, "launch_and_capture", lambda *_a, **_k: [fake_png])

    result = gather(
        99,
        "cafecafe",
        target_repo_path=tmp_path,
        out_dir=tmp_path / "shots",
    )
    assert result == [fake_png]
