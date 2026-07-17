"""Unit tests for :mod:`void_furnace.critic_parse`.

Coverage:
  - Happy path for each verdict literal (PASS / NEEDS_FIX / REJECT).
  - Case-insensitive verdict token (``verdict: pass``, ``VERDICT: Pass``).
  - Multi-paragraph reason -- parser captures only the first line after
    ``REASON:``, matching the validator's ``parse_verdict`` shape.
  - Missing ``VERDICT:`` marker -> ``NEEDS_FIX`` + ``parse_failure``.
  - Unknown verdict token -> same fallback.
  - Missing ``REASON:`` line -> ``"(no reason provided)"``.
  - Validator-formatted comment (HTML idempotency marker, ``## Dark
    Factory Validation`` heading, bold field labels) parses correctly.
  - Caller-supplied ``head_sha`` / ``posted_at`` round-trip into the
    resulting dataclass unchanged.
"""

from __future__ import annotations

from void_furnace.critic_parse import CriticVerdict, parse_critic_comment


def test_pass_with_reason() -> None:
    body = "VERDICT: PASS\nREASON: diff implements the spec; all gates green\n"
    v = parse_critic_comment(body)
    assert v.verdict == "PASS"
    assert v.reason == "diff implements the spec; all gates green"


def test_needs_fix_with_reason() -> None:
    body = "VERDICT: NEEDS_FIX\nREASON: missing test for overflow path\n"
    v = parse_critic_comment(body)
    assert v.verdict == "NEEDS_FIX"
    assert v.reason == "missing test for overflow path"


def test_reject_with_reason() -> None:
    body = "VERDICT: REJECT\nREASON: design conflicts with HI-1 Decimal contract\n"
    v = parse_critic_comment(body)
    assert v.verdict == "REJECT"
    assert v.reason == "design conflicts with HI-1 Decimal contract"


def test_case_insensitive_lowercase_token() -> None:
    body = "verdict: pass\nreason: ok\n"
    v = parse_critic_comment(body)
    assert v.verdict == "PASS"
    assert v.reason == "ok"


def test_case_insensitive_mixed_token() -> None:
    body = "VERDICT: Pass\nREASON: ok\n"
    v = parse_critic_comment(body)
    assert v.verdict == "PASS"


def test_multi_paragraph_reason_captures_first_line_only() -> None:
    """Reasons that span multiple lines yield only the first line.

    Mirrors ``workflows/validator.py:parse_verdict`` -- the validator
    capturing only the first line is itself a known coarsening, but R2
    must MATCH it so the two parsers don't disagree on the same comment.
    """
    body = (
        "VERDICT: NEEDS_FIX\n"
        "REASON: first paragraph of the reason\n"
        "\n"
        "second paragraph that we drop\n"
    )
    v = parse_critic_comment(body)
    assert v.verdict == "NEEDS_FIX"
    assert v.reason == "first paragraph of the reason"


def test_missing_verdict_marker_returns_parse_failure() -> None:
    body = "random comment with no verdict line\nsome other text\n"
    v = parse_critic_comment(body)
    assert v.verdict == "NEEDS_FIX"
    assert v.reason == "parse_failure"
    assert v.raw_body == body


def test_unknown_verdict_token_returns_parse_failure() -> None:
    body = "VERDICT: MAYBE\nREASON: idk\n"
    v = parse_critic_comment(body)
    assert v.verdict == "NEEDS_FIX"
    assert v.reason == "parse_failure"


def test_missing_reason_marker_renders_default_text() -> None:
    body = "VERDICT: PASS\n"
    v = parse_critic_comment(body)
    assert v.verdict == "PASS"
    assert v.reason == "(no reason provided)"


def test_empty_reason_text_renders_default() -> None:
    body = "VERDICT: PASS\nREASON:   \n"
    v = parse_critic_comment(body)
    assert v.verdict == "PASS"
    assert v.reason == "(no reason provided)"


def test_validator_formatted_comment_parses_through_decoration() -> None:
    """A comment in the shape ``_format_comment`` produces still parses.

    ``workflows/validator.py:_format_comment`` wraps the raw VERDICT /
    REASON markers in markdown decoration (heading, bold field labels,
    HTML idempotency marker, run_id annotation). The parser MUST be
    tolerant of all of it -- the markers are not anchored to line start.
    """
    body = (
        "<!-- factory:validator head=abc123def456 -->\n"
        "## Dark Factory Validation\n\n"
        "**Verdict:** PASS\n\n"
        "**Reason:** all gates green; diff implements HI-3 cleanly\n\n"
        "**PR:** #41\n"
        "**Head SHA:** `abc123d`\n"
        "_run_id: 01KS3NA0Q8GBRK3FE47E9431SR_\n\n"
        "<!-- factory:validator head=abc123def456 -->\n"
    )
    v = parse_critic_comment(body)
    # The first regex match in the body is "Verdict:" (inside the bold
    # field-label decoration). The parser must accept that match.
    assert v.verdict == "PASS"
    assert "all gates green" in v.reason


def test_real_capture_dark_factory_needs_fix_shape() -> None:
    """A realistic NEEDS_FIX comment from the Gen-1 substrate format.

    Constructed to match what ``_format_comment`` emits when the critic
    rejects a diff for missing a test. The plan's Gen-1 retro at
    ``documentation/iteration-2-runlog.md`` shows this shape was the
    dominant verdict on issues #35/#36/#38 before R1 shipped.
    """
    body = (
        "<!-- factory:validator head=deadbeefcafe -->\n"
        "## Dark Factory Validation\n\n"
        "**Verdict:** NEEDS_FIX\n\n"
        "**Reason:** add() result not Decimal; uses float coercion\n\n"
        "**PR:** #42\n"
        "**Head SHA:** `deadbee`\n"
        "_run_id: 01KSAT7G8HJ4Z2P3Q5R6S7T8U_\n\n"
        "<!-- factory:validator head=deadbeefcafe -->\n"
    )
    v = parse_critic_comment(body, head_sha="deadbeefcafe", posted_at="2026-05-21T07:00:00Z")
    assert v.verdict == "NEEDS_FIX"
    assert v.reason == "add() result not Decimal; uses float coercion"
    assert v.head_sha == "deadbeefcafe"
    assert v.posted_at == "2026-05-21T07:00:00Z"
    assert v.raw_body == body


def test_parse_survives_gate_evidence_section() -> None:
    """Phase CV Step 2: a NEEDS_FIX comment carrying the machine-rendered
    red-gate evidence section still parses to the RIGHT verdict + reason.

    The evidence block is appended AFTER the ``**Reason:**`` line, so the
    first-``REASON:``-after-``VERDICT:`` rule must still bind the real reason
    -- the gate output inside the section (which can contain the substrings
    ``VERDICT:`` / ``REASON:`` in a failing test name) must NOT be mis-parsed.
    Built through the real producer ``validator._format_comment`` so this is a
    genuine round-trip, not a hand-typed approximation.
    """
    from void_furnace.types import Verdict
    from void_furnace.workflows import validator

    gate_outputs = [
        validator.GateOutput(
            command="uv run ruff check .",
            stdout=(
                "src/calc/add.py:12:5: UP007 Use `X | Y` for type annotations\n"
                "Found 1 error.\n"
                "# a red herring line mentioning REASON: not-the-real-reason\n"
            ),
            stderr="",
            exit_code=1,
        ),
    ]
    verdict = Verdict(
        outcome="NEEDS_FIX",
        reason="ruff UP007 still red on add.py",
        raw_output="",
        role="validator",
        run_id="01ROUNDTRIP",
    )
    body = validator._format_comment(verdict, "deadbeefcafe1234", 42, gate_outputs=gate_outputs)
    # Section actually present (guards the test against silently passing on a
    # comment that never got the evidence).
    assert "### Gate Evidence (deterministic)" in body
    assert "UP007" in body

    v = parse_critic_comment(body, head_sha="deadbeefcafe1234")
    assert v.verdict == "NEEDS_FIX"
    assert v.reason == "ruff UP007 still red on add.py"


def test_dataclass_is_frozen() -> None:
    """``CriticVerdict`` is frozen -- mutation should raise."""
    import dataclasses

    v = CriticVerdict(
        verdict="PASS",
        reason="ok",
        head_sha="",
        posted_at="",
        raw_body="",
    )
    try:
        v.reason = "changed"  # type: ignore[misc]
    except dataclasses.FrozenInstanceError:
        return
    raise AssertionError("expected FrozenInstanceError")


def test_caller_supplied_metadata_roundtrips() -> None:
    v = parse_critic_comment(
        "VERDICT: REJECT\nREASON: spec-conflict\n",
        head_sha="ffeeddccbbaa99887766",
        posted_at="2026-05-21T12:34:56Z",
    )
    assert v.head_sha == "ffeeddccbbaa99887766"
    assert v.posted_at == "2026-05-21T12:34:56Z"


def test_verdict_values_are_exhaustive() -> None:
    """Pin the contract R1 + R3 will consume.

    The downstream consumers (R1 fix-pr feedback injection,
    R3 UI loop view) need a closed set of verdict literals to chip-
    style render and to branch on. If the parser ever produces a
    string outside ``{"PASS","NEEDS_FIX","REJECT"}`` (or returns
    something different on parse_failure), downstream code breaks
    silently. This test makes any drift fail loudly.
    """
    samples = [
        "VERDICT: PASS\nREASON: ok",
        "VERDICT: NEEDS_FIX\nREASON: missing test",
        "VERDICT: REJECT\nREASON: out-of-scope",
        "garbage body with no verdict marker",
        "VERDICT: MAYBE\nREASON: unknown token",
    ]
    produced = {parse_critic_comment(body).verdict for body in samples}
    assert produced == {"PASS", "NEEDS_FIX", "REJECT"}, (
        f"parse_critic_comment produced verdicts {produced} -- "
        "must be a subset of {'PASS','NEEDS_FIX','REJECT'}. "
        "R1 (coder fix-pr feedback) and R3 (UI loop chips) depend on "
        "this closed set."
    )
