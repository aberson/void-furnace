"""Holdout-prompt builder for the critic role (KDD-2: load-bearing safety).

The critic subprocess MUST receive only the six holdout inputs and nothing
else. This is enforced STRUCTURALLY by `build_critic_prompt`'s signature:
the function takes only the six allowed kwargs, so there is no parameter
that can accept a PR description, a commit message, planner notes, or a
coder transcript.

Test coverage in `tests/test_holdout.py` proves the structural guarantee
via `inspect.signature`, plus positive/boundary/negative coverage.
"""

from __future__ import annotations

from dataclasses import dataclass

from void_furnace import harness

# The slot name in the prompt template for the rendered gate command list.
# Kept as a module constant so tests can locate it deterministically.
_GATES_SLOT = "{gates_listed}"


def _load_template() -> str:
    """Load the active harness's critic prompt template (verbatim).

    Phase M Step M5: prompt source moved from
    ``importlib.resources.files("void_furnace.prompts")`` to the active
    ``harness/<version>/prompts/critic.md`` via
    :func:`void_furnace.harness.current`. The function signature of
    :func:`build_critic_prompt` (the KDD-2 holdout boundary) is
    unchanged.
    """
    return harness.current().prompt("critic")


def _render_gates(gates: list[str]) -> str:
    """Render the gate command list as a verbatim fenced block.

    Each gate command appears on its own line inside a single fenced code
    block, preserving the exact text from CLAUDE.md so the critic sees
    what would have been run, byte-for-byte.
    """
    if not gates:
        return "```\n(no gate commands provided)\n```"
    body = "\n".join(gates)
    return f"```\n{body}\n```"


def build_critic_prompt(
    *,
    issue_body: str,
    diff: str,
    pytest_output: str,
    ui_smoke_output: str,
    ci_status: str,
    gates: list[str],
) -> str:
    """Construct the critic prompt by inlining ONLY the six allowed inputs.

    This signature is the load-bearing safety boundary. It does NOT accept
    -- and CANNOT accept -- any of:

        pr_description, pr_title, commit_message(s), planner_notes,
        coder_transcript, summary_of_work, coder_self_review

    The absent-parameter test in `tests/test_holdout.py` enforces that
    invariant via `inspect.signature`. Mypy strict + kwarg-only `*`
    separator block both positional drift and accidental extra-kwarg
    passing at call sites.

    Uses `str.replace` (not `str.format`) because the markdown template
    contains literal braces in fenced code examples.
    """
    template = _load_template()
    rendered = template
    rendered = rendered.replace("{issue_body}", issue_body)
    rendered = rendered.replace("{diff}", diff)
    rendered = rendered.replace("{pytest_output}", pytest_output)
    rendered = rendered.replace("{ui_smoke_output}", ui_smoke_output)
    rendered = rendered.replace("{ci_status}", ci_status)
    rendered = rendered.replace(_GATES_SLOT, _render_gates(gates))
    return rendered


# Refute-pass template (validator "C" fix). A verification meta-prompt, NOT a
# role prompt -- kept in code (not a harness/<v>/prompts file) so it is fixed
# across configs and does not perturb the harness fingerprint. Holds the KDD-2
# barrier: build_refute_prompt's signature accepts the same six held-out inputs
# plus ``claimed_reason`` (the FIRST critic's own reason -- a CRITIC artifact,
# never a coder artifact).
_REFUTE_TEMPLATE = """# Dark Factory Validation -- refute pass

A first-pass critic returned a NON-PASS verdict on this PR. Your ONLY job is to
FACT-CHECK that one claim against the objective evidence. You are NOT re-reviewing
the whole PR and you are NOT looking for new problems -- you are verifying a single
stated defect.

You are given the same six held-out inputs (issue, diff, pytest output, UI-smoke
output, CI status, gate list) and the first critic's claimed reason.

## First critic's claimed defect

<claimed_defect>
{claimed_reason}
</claimed_defect>

## Issue (the spec)

<issue_body>
{issue_body}
</issue_body>

## Diff

<diff>
{diff}
</diff>

## Pytest output

<pytest_output>
{pytest_output}
</pytest_output>

## UI smoke output

<ui_smoke_output>
{ui_smoke_output}
</ui_smoke_output>

## CI status

<ci_status>
{ci_status}
</ci_status>

## Gate command list (verbatim from target's CLAUDE.md)

{gates_listed}

## Your task

Fact-check the claimed defect ONLY. Trace the ACTUAL control flow, INCLUDING any
helper functions the code calls (a check may already be enforced inside a helper
before the line the claim points at). The pytest / gate outputs are ground truth:
if they show every test passing, a claim that a test fails is BOGUS. Quote the
exact lines that confirm or refute the claim.

Decide ONE of:
- **REAL** -- you reproduced the claimed defect from the diff + evidence; the
  non-PASS stands.
- **BOGUS** -- the claim is not supported by the code + evidence (it misread the
  control flow, or the passing gates prove the opposite); the non-PASS should be
  dropped.

If the evidence is ambiguous, or you cannot conclusively disprove the claim,
answer REAL. Only answer BOGUS when you are confident the claim is wrong.

## Output format

```
REFUTE_VERDICT: <REAL|BOGUS>
REASON: <one paragraph -- the exact lines / test results that confirm or refute>
```
"""


def build_refute_prompt(
    *,
    issue_body: str,
    diff: str,
    pytest_output: str,
    ui_smoke_output: str,
    ci_status: str,
    gates: list[str],
    claimed_reason: str,
) -> str:
    """Construct the refute-pass prompt (validator "C" fix): fact-check ONE
    claimed defect against the same six held-out inputs.

    Adds ``claimed_reason`` -- the FIRST critic's stated reason, a CRITIC
    artifact (allowed). Like :func:`build_critic_prompt`, this signature does
    NOT accept -- and CANNOT accept -- any coder artifact (``pr_description``,
    ``coder_transcript``, ``summary_of_work``, ...), holding the KDD-2 barrier.
    ``claimed_reason`` is substituted LAST so its content can never be mangled
    by a later slot replacement.
    """
    rendered = _REFUTE_TEMPLATE
    rendered = rendered.replace("{issue_body}", issue_body)
    rendered = rendered.replace("{diff}", diff)
    rendered = rendered.replace("{pytest_output}", pytest_output)
    rendered = rendered.replace("{ui_smoke_output}", ui_smoke_output)
    rendered = rendered.replace("{ci_status}", ci_status)
    rendered = rendered.replace(_GATES_SLOT, _render_gates(gates))
    rendered = rendered.replace("{claimed_reason}", claimed_reason)
    return rendered


@dataclass(frozen=True)
class HoldoutInputs:
    """Typed bundle of the six (and only six) critic inputs."""

    issue_body: str
    diff: str
    pytest_output: str
    ui_smoke_output: str
    ci_status: str
    gates: list[str]


def build_critic_prompt_from(inputs: HoldoutInputs) -> str:
    """Construct the critic prompt from a `HoldoutInputs` bundle.

    Equivalent to calling `build_critic_prompt` with each field unpacked
    as a kwarg. Provided as a convenience for callers that already
    assemble a bundle.
    """
    return build_critic_prompt(
        issue_body=inputs.issue_body,
        diff=inputs.diff,
        pytest_output=inputs.pytest_output,
        ui_smoke_output=inputs.ui_smoke_output,
        ci_status=inputs.ci_status,
        gates=inputs.gates,
    )
