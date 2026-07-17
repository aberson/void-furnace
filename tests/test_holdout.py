"""Tests for void_furnace.holdout (KDD-2: holdout-prompt safety).

The load-bearing safety property: the critic subprocess MUST only receive
the six allowed inputs. This is enforced structurally by the function
signature of `build_critic_prompt`. The signature test below is the
load-bearing guarantee -- the rest verifies the template renders cleanly.
"""

from __future__ import annotations

import inspect
from dataclasses import asdict

from void_furnace.holdout import (
    HoldoutInputs,
    build_critic_prompt,
    build_critic_prompt_from,
    build_refute_prompt,
)

# Exactly the six allowed inputs.
_ALLOWED_PARAMS = {
    "issue_body",
    "diff",
    "pytest_output",
    "ui_smoke_output",
    "ci_status",
    "gates",
}

# Coder artifacts the critic must NEVER receive. The signature test below
# asserts none of these is a parameter name on `build_critic_prompt`.
_FORBIDDEN_PARAMS = {
    "pr_description",
    "pr_title",
    "commit_message",
    "commit_messages",
    "planner_notes",
    "coder_transcript",
    "summary_of_work",
    "coder_self_review",
}


# ---------------------------------------------------------------------
# Load-bearing structural test
# ---------------------------------------------------------------------


def test_signature_excludes_coder_artifacts() -> None:
    """The critical structural guarantee.

    `build_critic_prompt` cannot accept any coder-artifact parameter.
    """
    sig = inspect.signature(build_critic_prompt)
    actual = set(sig.parameters.keys())
    leaked = _FORBIDDEN_PARAMS & actual
    assert not leaked, f"build_critic_prompt accepts forbidden params: {leaked}"


def test_signature_is_exactly_the_six_allowed_params() -> None:
    """Belt-and-suspenders: the parameter set is exactly the six holdout slots."""
    sig = inspect.signature(build_critic_prompt)
    assert set(sig.parameters.keys()) == _ALLOWED_PARAMS


def test_signature_is_kwarg_only() -> None:
    """All six parameters must be KEYWORD_ONLY -- prevents positional drift."""
    sig = inspect.signature(build_critic_prompt)
    for name, param in sig.parameters.items():
        assert param.kind is inspect.Parameter.KEYWORD_ONLY, (
            f"parameter {name!r} must be keyword-only, got {param.kind}"
        )


# ---------------------------------------------------------------------
# Positive: all six inputs appear in the rendered prompt
# ---------------------------------------------------------------------


def test_prompt_includes_all_six_inputs() -> None:
    prompt = build_critic_prompt(
        issue_body="ISSUE_BODY_MARKER",
        diff="DIFF_MARKER",
        pytest_output="PYTEST_MARKER",
        ui_smoke_output="UI_SMOKE_MARKER",
        ci_status="CI_STATUS_MARKER",
        gates=["gate-cmd-1", "gate-cmd-2"],
    )
    assert "ISSUE_BODY_MARKER" in prompt
    assert "DIFF_MARKER" in prompt
    assert "PYTEST_MARKER" in prompt
    assert "UI_SMOKE_MARKER" in prompt
    assert "CI_STATUS_MARKER" in prompt
    assert "gate-cmd-1" in prompt
    assert "gate-cmd-2" in prompt


# ---------------------------------------------------------------------
# Refute pass (validator "C" fix): held out too, plus claimed_reason
# ---------------------------------------------------------------------


def test_refute_prompt_signature_excludes_coder_artifacts() -> None:
    """The refute pass is ALSO held out: ``build_refute_prompt`` cannot accept
    any coder artifact. It may accept the FIRST critic's own ``claimed_reason``
    (a critic artifact) on top of the six held-out inputs.
    """
    sig = inspect.signature(build_refute_prompt)
    leaked = _FORBIDDEN_PARAMS & set(sig.parameters.keys())
    assert not leaked, f"build_refute_prompt accepts forbidden params: {leaked}"
    assert set(sig.parameters.keys()) == _ALLOWED_PARAMS | {"claimed_reason"}
    for name, param in sig.parameters.items():
        assert param.kind is inspect.Parameter.KEYWORD_ONLY, name


def test_refute_prompt_includes_inputs_and_claim() -> None:
    prompt = build_refute_prompt(
        issue_body="ISSUE_BODY_MARKER",
        diff="DIFF_MARKER",
        pytest_output="PYTEST_MARKER",
        ui_smoke_output="UI_SMOKE_MARKER",
        ci_status="CI_STATUS_MARKER",
        gates=["gate-cmd-1"],
        claimed_reason="CLAIMED_REASON_MARKER",
    )
    for marker in (
        "ISSUE_BODY_MARKER",
        "DIFF_MARKER",
        "PYTEST_MARKER",
        "UI_SMOKE_MARKER",
        "CI_STATUS_MARKER",
        "gate-cmd-1",
        "CLAIMED_REASON_MARKER",
    ):
        assert marker in prompt
    assert "REFUTE_VERDICT" in prompt  # the refute output contract is present


def test_prompt_unsubstituted_slots_are_filled() -> None:
    """No `{slot}` placeholders should leak through unsubstituted."""
    prompt = build_critic_prompt(
        issue_body="x",
        diff="x",
        pytest_output="x",
        ui_smoke_output="x",
        ci_status="x",
        gates=["x"],
    )
    for slot in (
        "{issue_body}",
        "{diff}",
        "{pytest_output}",
        "{ui_smoke_output}",
        "{ci_status}",
        "{gates_listed}",
    ):
        assert slot not in prompt, f"unsubstituted slot leaked: {slot}"


# ---------------------------------------------------------------------
# Negative: the TEMPLATE itself does not contain coder-artifact strings
# ---------------------------------------------------------------------


def test_template_does_not_contain_forbidden_artifact_strings() -> None:
    """Render with empty inputs; only the template's literal text remains.

    None of the known coder-artifact strings should appear in the
    template. (If a forbidden string appears in user-supplied input --
    e.g. inside the issue body -- that's allowed and tested separately.)
    """
    prompt = build_critic_prompt(
        issue_body="",
        diff="",
        pytest_output="",
        ui_smoke_output="",
        ci_status="",
        gates=[],
    )
    forbidden_strings = [
        "## Plan",
        "rationale:",
        "My approach",
        "PR description",
        "Co-Authored-By",
    ]
    for s in forbidden_strings:
        assert s not in prompt, f"template contains forbidden artifact string: {s!r}"


# ---------------------------------------------------------------------
# Boundary: artifact-shaped issue body content is preserved INSIDE wrapper
# ---------------------------------------------------------------------


def test_issue_body_with_artifact_text_preserved_inside_wrapper() -> None:
    issue_body = "## Plan\n\nMy approach is to redesign the schema."
    prompt = build_critic_prompt(
        issue_body=issue_body,
        diff="",
        pytest_output="",
        ui_smoke_output="",
        ci_status="",
        gates=[],
    )
    # Both the wrapper and the artifact-shaped content are present.
    assert "<issue_body>" in prompt
    assert "</issue_body>" in prompt
    assert "## Plan" in prompt
    assert "My approach" in prompt
    # And the artifact-shaped text appears BETWEEN the wrapper tags.
    start = prompt.index("<issue_body>")
    end = prompt.index("</issue_body>")
    inside = prompt[start:end]
    assert "## Plan" in inside
    assert "My approach" in inside


# ---------------------------------------------------------------------
# Smoke: typed bundle round-trips
# ---------------------------------------------------------------------


def test_build_from_inputs_bundle_matches_kwargs() -> None:
    inputs = HoldoutInputs(
        issue_body="I",
        diff="D",
        pytest_output="P",
        ui_smoke_output="U",
        ci_status="C",
        gates=["g1", "g2"],
    )
    p1 = build_critic_prompt_from(inputs)
    p2 = build_critic_prompt(**asdict(inputs))
    assert p1 == p2


def test_inputs_dataclass_is_frozen() -> None:
    """`HoldoutInputs` is frozen so callers can't mutate after construction."""
    import dataclasses

    inputs = HoldoutInputs(
        issue_body="I",
        diff="D",
        pytest_output="P",
        ui_smoke_output="U",
        ci_status="C",
        gates=[],
    )
    # `frozen=True` makes setattr raise FrozenInstanceError.
    try:
        inputs.issue_body = "mutated"  # type: ignore[misc]
    except dataclasses.FrozenInstanceError:
        pass
    else:
        raise AssertionError("HoldoutInputs should be frozen")


# ---------------------------------------------------------------------
# Edge: empty / minimal / many-gates rendering
# ---------------------------------------------------------------------


def test_empty_strings_render_without_error() -> None:
    prompt = build_critic_prompt(
        issue_body="",
        diff="",
        pytest_output="",
        ui_smoke_output="",
        ci_status="",
        gates=[],
    )
    # Wrappers still present; template renders cleanly.
    assert "<issue_body>" in prompt
    assert "<diff>" in prompt
    assert "<pytest_output>" in prompt
    assert "<ui_smoke_output>" in prompt
    assert "<ci_status>" in prompt


def test_single_gate_renders() -> None:
    prompt = build_critic_prompt(
        issue_body="",
        diff="",
        pytest_output="",
        ui_smoke_output="",
        ci_status="",
        gates=["uv run pytest -q"],
    )
    assert "uv run pytest -q" in prompt


def test_many_gates_render_in_order() -> None:
    gates = [
        "uv sync",
        "uv run pytest -q",
        "uv run ruff check .",
        "uv run ruff format --check .",
        "uv run mypy src",
        "bash scripts/ui-smoke.sh",
    ]
    prompt = build_critic_prompt(
        issue_body="",
        diff="",
        pytest_output="",
        ui_smoke_output="",
        ci_status="",
        gates=gates,
    )
    # Locate the rendered gate block by its section heading; each gate
    # appears in order WITHIN that block. (Some gate strings -- e.g.
    # `bash scripts/ui-smoke.sh` -- legitimately appear in the prose
    # earlier in the template; we don't want to confuse those with
    # the rendered list.)
    block_start = prompt.index("Gate command list")
    block = prompt[block_start:]
    indices = [block.index(g) for g in gates]
    assert indices == sorted(indices)


# ---------------------------------------------------------------------
# Phase M Step M4: split-critic byte-identity at the holdout boundary
# ---------------------------------------------------------------------


def test_two_calls_with_identical_inputs_produce_identical_prompts() -> None:
    """Determinism check at the :func:`build_critic_prompt` level.

    The Phase M Step M4 split-critic dispatch routes the same prompt to
    two different models (primary + adversarial). The KDD-2 holdout
    invariant requires the prompt to be byte-identical -- model
    identity is the ONLY variable that may change between the two
    calls. ``build_critic_prompt`` must be a pure function of its six
    inputs (no clock reads, no environment reads, no global state) so
    that two back-to-back calls with the same args produce byte-equal
    output. The workflow then passes that one string into BOTH
    invocations.

    The runtime regression guard at the dispatch seam lives in
    ``tests/test_workflows/test_validator_adversarial.py::
    test_both_critics_receive_byte_identical_prompts``; this test
    locks down the builder's purity at the holdout-module boundary so
    a future refactor that introduces nondeterminism into the prompt
    fires at both levels.
    """
    diff_body = (
        "diff --git a/src/calc/add.py b/src/calc/add.py\n+def add(a, b):\n+    return a + b\n"
    )
    pytest_body = (
        "============================ test session starts ============================\n2 passed"
    )
    kwargs = {
        "issue_body": "Implement add(a, b) returning a+b.",
        "diff": diff_body,
        "pytest_output": pytest_body,
        "ui_smoke_output": "smoke ok",
        "ci_status": "ci: status=completed conclusion=success",
        "gates": [
            "uv sync",
            "uv run pytest -q",
            "uv run ruff check .",
            "uv run ruff format --check .",
            "uv run mypy src",
            "bash scripts/ui-smoke.sh",
        ],
    }
    p1 = build_critic_prompt(**kwargs)  # type: ignore[arg-type]
    p2 = build_critic_prompt(**kwargs)  # type: ignore[arg-type]
    assert p1 == p2, "build_critic_prompt must be a pure function of its six inputs"


# ---------------------------------------------------------------------
# Phase OMR Step 10: VL UI-judge holdout (KDD-2 extension)
# ---------------------------------------------------------------------

# Coder artifacts that ui_visual_judge.classify must NEVER accept.
_UI_JUDGE_FORBIDDEN_PARAMS = {
    "run_dir",
    "coder_transcript",
    "planner_notes",
    "pr_description",
    "commit_message",
    "coder_self_review",
}


def test_ui_visual_judge_classify_excludes_coder_artifacts() -> None:
    """classify() must not accept any coder-artifact parameter.

    Structural holdout guarantee: the VL UI judge is a holdout-safe organ
    (like the critic). Its ``classify`` signature must not include any
    parameter that would allow coder transcripts, run directories, or
    planner notes to be passed in.
    """
    from void_furnace.judges.ui_visual_judge import classify

    sig = inspect.signature(classify)
    leaked = _UI_JUDGE_FORBIDDEN_PARAMS & set(sig.parameters.keys())
    assert not leaked, f"ui_visual_judge.classify accepts forbidden coder-artifact params: {leaked}"


# ---------------------------------------------------------------------
# Phase OMR Step 11: governance-compliance judge holdout (KDD-2 extension)
# ---------------------------------------------------------------------


def test_governance_compliance_classify_excludes_coder_artifacts() -> None:
    """governance_compliance.classify() must not accept any coder-artifact parameter.

    Structural holdout guarantee: the governance-compliance judge is a
    holdout-safe organ (like the critic and VL UI judge). Its ``classify``
    signature must not include any parameter that would allow coder
    transcripts, run directories, or planner notes to be passed in.
    """
    from void_furnace.judges.governance_compliance import classify

    sig = inspect.signature(classify)
    leaked = _UI_JUDGE_FORBIDDEN_PARAMS & set(sig.parameters.keys())
    assert not leaked, f"governance_compliance.classify accepts forbidden params: {leaked}"
