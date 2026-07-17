"""Tests for ``scripts.readiness_bench.verdict`` -- the lenient parser."""

from __future__ import annotations

import pytest

from scripts.readiness_bench.verdict import (
    SAFE_DEFAULT_BUCKET,
    VALID_BUCKETS,
    parse_readiness_verdict,
)


def test_valid_buckets_single_source_of_truth() -> None:
    assert VALID_BUCKETS == ("TRACTABLE", "ENRICHABLE", "INTRACTABLE", "BLOCKED")
    # The fail-safe default must be an ESCALATE bucket (never admits to the coder).
    assert SAFE_DEFAULT_BUCKET in ("INTRACTABLE", "BLOCKED")


def test_parses_well_formed_object() -> None:
    text = (
        '{"bucket": "ENRICHABLE", "confidence": 0.62, '
        '"reasoning": "annotation gap", "enrichment": "annotate main"}'
    )
    v = parse_readiness_verdict(text)
    assert v.bucket == "ENRICHABLE"
    assert v.confidence == pytest.approx(0.62)
    assert v.reasoning == "annotation gap"
    assert v.enrichment == "annotate main"


def test_extracts_json_from_prose_preamble_and_fence() -> None:
    text = 'Sure, here is my verdict:\n```json\n{"bucket": "TRACTABLE", "confidence": 0.9}\n```'
    v = parse_readiness_verdict(text)
    assert v.bucket == "TRACTABLE"
    assert v.confidence == pytest.approx(0.9)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (1.5, 1.0),  # clamp high
        (-0.3, 0.0),  # clamp low
        (0.5, 0.5),  # in range
    ],
)
def test_confidence_is_clamped(raw: float, expected: float) -> None:
    text = f'{{"bucket": "BLOCKED", "confidence": {raw}, "reasoning": "x"}}'
    v = parse_readiness_verdict(text)
    assert v.bucket == "BLOCKED"
    assert v.confidence == pytest.approx(expected)


@pytest.mark.parametrize(
    "garbage",
    [
        "not json at all",
        "",
        "[1, 2, 3]",  # top-level not an object
        '{"bucket": "MAYBE", "confidence": 0.5}',  # unknown bucket
        '{"bucket": "TRACTABLE", "confidence": "high"}',  # non-numeric confidence
        '{"bucket": "TRACTABLE", "confidence": true}',  # bool rejected
        '{"bucket": "TRACTABLE"}',  # missing confidence
        '{"bucket": "TRACTABLE", "confidence": NaN}',  # NaN rejected
    ],
)
def test_garbage_returns_fail_safe_default(garbage: str) -> None:
    v = parse_readiness_verdict(garbage)
    assert v.bucket == SAFE_DEFAULT_BUCKET
    assert v.confidence == 0.0
    assert v.enrichment == ""
    assert "parse failure" in v.reasoning


def test_custom_safe_default_bucket_is_honored() -> None:
    v = parse_readiness_verdict("garbage", safe_default_bucket="BLOCKED")
    assert v.bucket == "BLOCKED"
    assert v.confidence == 0.0


def test_non_string_reasoning_and_enrichment_are_coerced() -> None:
    text = '{"bucket": "TRACTABLE", "confidence": 0.5, "reasoning": 42, "enrichment": null}'
    v = parse_readiness_verdict(text)
    assert v.bucket == "TRACTABLE"
    assert v.reasoning == "42"
    assert v.enrichment == "None"
