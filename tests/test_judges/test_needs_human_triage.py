"""Tests for void_furnace.judges.needs_human_triage (Phase J Step 0).

Covers the classification schema + the LENIENT parser. The parser is the
defense-in-depth half of the strict-output-format lesson
(``feedback_llm_strict_output_format_recency``): the judge-config tells
the model to emit ONLY JSON, but Sonnet routinely preambles, so the
parser must dig the first balanced ``{...}`` out of surrounding prose --
AND it must fail toward the human (safe-default ``genuine`` verdict) on
anything it cannot trust.
"""

from __future__ import annotations

import json
import sys
from importlib import resources

import pytest

from void_furnace.judges import (
    VALID_BUCKETS,
    TriageVerdict,
    parse_triage_verdict,
)
from void_furnace.judges.needs_human_triage import (
    TriageBucket,
    _coerce_confidence,
    _extract_json_object,
)

_CONFIG_PACKAGE = "void_furnace.judges.config"
_CONFIG_NAME = "needs_human_triage.md"


# ---------------------------------------------------------------------
# Bucket constant -- single source of truth
# ---------------------------------------------------------------------


def test_valid_buckets_are_the_three_documented_buckets() -> None:
    assert set(VALID_BUCKETS) == {"false_reject", "mis_scope", "genuine"}


# ---------------------------------------------------------------------
# (1) Well-formed JSON parses with all five fields correct
# ---------------------------------------------------------------------


def test_well_formed_json_parses_all_fields() -> None:
    payload = {
        "bucket": "false_reject",
        "confidence": 0.92,
        "reasoning": "Validator rejected a 230-line PR against a stale 200-line cap.",
        "proposed_action": "reseed via proposer: size cap drifted from FACTORY_RULES.md",
    }
    verdict = parse_triage_verdict(json.dumps(payload), head_sha="abc1234")

    assert isinstance(verdict, TriageVerdict)
    assert verdict.bucket == "false_reject"
    assert verdict.confidence == 0.92
    assert verdict.reasoning == payload["reasoning"]
    assert verdict.proposed_action == payload["proposed_action"]
    assert verdict.head_sha == "abc1234"


def test_each_valid_bucket_parses() -> None:
    for bucket in VALID_BUCKETS:
        text = json.dumps({"bucket": bucket, "confidence": 0.5, "reasoning": "x"})
        verdict = parse_triage_verdict(text)
        assert verdict.bucket == bucket
        assert verdict.confidence == 0.5


def test_missing_optional_text_fields_default_to_empty_string() -> None:
    text = json.dumps({"bucket": "genuine", "confidence": 0.4})
    verdict = parse_triage_verdict(text)
    assert verdict.reasoning == ""
    assert verdict.proposed_action == ""


# ---------------------------------------------------------------------
# (2) Preamble-prefixed responses parse leniently
# ---------------------------------------------------------------------


def test_prose_then_raw_object_parses() -> None:
    text = (
        "Based on the evidence I reviewed, here is my classification:\n"
        '{"bucket": "mis_scope", "confidence": 0.7, '
        '"reasoning": "The seed describes an obsolete two-input design.", '
        '"proposed_action": "operator re-scope"}'
    )
    verdict = parse_triage_verdict(text, head_sha="deadbeef")
    assert verdict.bucket == "mis_scope"
    assert verdict.confidence == 0.7
    assert verdict.head_sha == "deadbeef"


def test_fenced_json_block_parses() -> None:
    text = (
        "Here is the verdict.\n"
        "```json\n"
        '{"bucket": "genuine", "confidence": 0.33, '
        '"reasoning": "Governance conflict between MISSION and CLAUDE.", '
        '"proposed_action": "leave for human"}\n'
        "```\n"
        "Let me know if you need more detail."
    )
    verdict = parse_triage_verdict(text)
    assert verdict.bucket == "genuine"
    assert verdict.confidence == 0.33
    assert verdict.reasoning.startswith("Governance conflict")


def test_extract_json_object_handles_nested_braces() -> None:
    # A string value containing braces must not confuse the brace tracker.
    raw = 'noise {"bucket": "genuine", "reasoning": "a {b} c", "confidence": 0.1} trailing'
    extracted = _extract_json_object(raw)
    parsed = json.loads(extracted)
    assert parsed["reasoning"] == "a {b} c"


def test_extract_json_object_handles_escaped_quote_and_brace_in_string() -> None:
    # The escape-handling branch of the brace scanner (escape_next + the
    # ``\\`` case) is the central correctness claim: an escaped quote inside
    # a string value must NOT flip in_string state, and a ``{`` that lives
    # inside that string must NOT inflate brace depth. Build a payload whose
    # reasoning value carries BOTH an escaped quote and a brace, then verify
    # it round-trips through both the extractor and the public parser.
    reasoning_value = 'he said \\"done\\" {x}'
    raw = (
        "preamble prose here "
        '{"bucket": "false_reject", "confidence": 0.6, '
        f'"reasoning": "{reasoning_value}"' + "} trailing prose"
    )
    extracted = _extract_json_object(raw)
    parsed = json.loads(extracted)
    # The decoded string is the un-escaped form: he said "done" {x}
    assert parsed["reasoning"] == 'he said "done" {x}'
    assert parsed["bucket"] == "false_reject"

    # And it round-trips through the public parser too.
    verdict = parse_triage_verdict(raw)
    assert verdict.bucket == "false_reject"
    assert verdict.confidence == 0.6
    assert verdict.reasoning == 'he said "done" {x}'


# ---------------------------------------------------------------------
# (3) Malformed / out-of-range -> safe default (fail toward the human)
# ---------------------------------------------------------------------


def test_garbage_yields_safe_default() -> None:
    verdict = parse_triage_verdict("this is not json at all", head_sha="sha9")
    assert verdict.bucket == "genuine"
    assert verdict.confidence == 0.0
    assert verdict.proposed_action == ""
    assert verdict.head_sha == "sha9"
    assert "parse failure" in verdict.reasoning


def test_non_object_top_level_yields_safe_default() -> None:
    verdict = parse_triage_verdict("[1, 2, 3]")
    assert verdict.bucket == "genuine"
    assert verdict.confidence == 0.0


def test_empty_object_yields_safe_default() -> None:
    # ``{}`` is a likely real LLM stub output. With no ``bucket`` key the
    # unknown-bucket path must fall toward the human (genuine / 0.0).
    verdict = parse_triage_verdict("{}")
    assert verdict.bucket == "genuine"
    assert verdict.confidence == 0.0
    assert "is not one of" in verdict.reasoning


def test_deeply_nested_json_yields_safe_default_without_raising() -> None:
    # SAFETY PROPERTY regression: the parser must NEVER raise on untrusted
    # input. json.loads raises RecursionError (a RuntimeError subclass, NOT a
    # ValueError) on deeply-nested input, which would escape a narrow
    # JSONDecodeError/ValueError catch and crash the sweep.
    #
    # The depth at which json.loads recurses is interpreter/build-dependent
    # (CPython's C scanner handles shallow nesting iteratively), so derive a
    # depth from the live recursion limit with a generous multiplier rather
    # than hardcoding a magic number that might parse fine on some build and
    # silently make this test pass for the wrong reason. We first ASSERT the
    # input genuinely triggers RecursionError out of a bare json.loads, then
    # assert the public parser absorbs it into the safe default.
    depth = sys.getrecursionlimit() * 30

    nested_array = "[" * depth + "]" * depth
    with pytest.raises(RecursionError):
        json.loads(nested_array)
    verdict = parse_triage_verdict(nested_array, head_sha="deep")
    assert verdict.bucket == "genuine"
    assert verdict.confidence == 0.0
    assert verdict.head_sha == "deep"

    nested_object = (
        '{"bucket":"genuine","confidence":0.5,"reasoning":'
        + '{"x":' * depth
        + "1"
        + "}" * depth
        + "}"
    )
    with pytest.raises(RecursionError):
        json.loads(nested_object)
    verdict2 = parse_triage_verdict(nested_object)
    assert verdict2.bucket == "genuine"
    assert verdict2.confidence == 0.0


def test_out_of_range_bucket_value_yields_safe_default() -> None:
    text = json.dumps({"bucket": "definitely_not_a_bucket", "confidence": 0.9})
    verdict = parse_triage_verdict(text, head_sha="zz")
    assert verdict.bucket == "genuine"
    assert verdict.confidence == 0.0
    assert verdict.head_sha == "zz"
    assert "is not one of" in verdict.reasoning


def test_missing_confidence_yields_safe_default() -> None:
    text = json.dumps({"bucket": "false_reject", "reasoning": "x"})
    verdict = parse_triage_verdict(text)
    assert verdict.bucket == "genuine"
    assert verdict.confidence == 0.0


def test_non_numeric_confidence_yields_safe_default() -> None:
    text = json.dumps({"bucket": "false_reject", "confidence": "high"})
    verdict = parse_triage_verdict(text)
    assert verdict.bucket == "genuine"
    assert verdict.confidence == 0.0


def test_bool_confidence_yields_safe_default() -> None:
    # bool is a JSON-numeric in Python but not a meaningful confidence.
    text = json.dumps({"bucket": "genuine", "confidence": True})
    verdict = parse_triage_verdict(text)
    assert verdict.confidence == 0.0
    assert "non-numeric" in verdict.reasoning


# ---------------------------------------------------------------------
# Confidence coercion / clamping
# ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (1.2, 1.0),
        (-0.1, 0.0),
        (0.0, 0.0),
        (1.0, 1.0),
        (0.5, 0.5),
        (1, 1.0),
    ],
)
def test_confidence_clamps_into_range(value: object, expected: float) -> None:
    assert _coerce_confidence(value) == expected


@pytest.mark.parametrize("value", ["x", None, True, [], float("nan"), float("inf")])
def test_confidence_rejects_non_numeric_and_special(value: object) -> None:
    assert _coerce_confidence(value) is None


def test_over_range_confidence_clamps_not_rejected_in_full_parse() -> None:
    text = json.dumps({"bucket": "genuine", "confidence": 1.5, "reasoning": "x"})
    verdict = parse_triage_verdict(text)
    # An over-shoot is clamped, NOT treated as malformed: the bucket stays
    # genuine here only because the model emitted genuine.
    assert verdict.confidence == 1.0


# ---------------------------------------------------------------------
# head_sha resolution
# ---------------------------------------------------------------------


def test_explicit_head_sha_argument_wins_over_json() -> None:
    text = json.dumps({"bucket": "genuine", "confidence": 0.5, "head_sha": "from_json"})
    verdict = parse_triage_verdict(text, head_sha="from_arg")
    assert verdict.head_sha == "from_arg"


def test_json_head_sha_used_when_argument_empty() -> None:
    text = json.dumps({"bucket": "genuine", "confidence": 0.5, "head_sha": "from_json"})
    verdict = parse_triage_verdict(text)
    assert verdict.head_sha == "from_json"


def test_head_sha_empty_when_neither_supplied() -> None:
    text = json.dumps({"bucket": "genuine", "confidence": 0.5})
    verdict = parse_triage_verdict(text)
    assert verdict.head_sha == ""


# ---------------------------------------------------------------------
# (4) Judge-config markdown exists, is readable, has the taxonomy + model
# ---------------------------------------------------------------------


def test_judge_config_exists_and_has_taxonomy_and_model() -> None:
    # Locate the packaged config via importlib.resources so the test works
    # from any cwd (mirrors how prompt templates are located).
    config_text = (
        resources.files(_CONFIG_PACKAGE).joinpath(_CONFIG_NAME).read_text(encoding="utf-8")
    )

    assert config_text.strip(), "judge-config markdown is empty"

    # All three bucket names appear in the taxonomy.
    for bucket in VALID_BUCKETS:
        assert bucket in config_text, f"bucket {bucket!r} missing from judge-config"

    # Front-matter model line names the OAuth Sonnet model id this repo
    # uses for critic-class organs.
    assert "model: claude-sonnet-4-6" in config_text

    # The strict-output-format contract is a TRAILING CRITICAL block.
    assert "CRITICAL" in config_text
    critical_idx = config_text.index("CRITICAL")
    # "Recency matters" -- the CRITICAL block must be in the back half.
    assert critical_idx > len(config_text) // 2


def test_triage_bucket_alias_matches_runtime_tuple() -> None:
    from typing import get_args

    assert get_args(TriageBucket) == VALID_BUCKETS
