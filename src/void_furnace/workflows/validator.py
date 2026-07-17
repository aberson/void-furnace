"""Validator workflow.

Reads a single `factory:needs-review` PR from the target repo, runs the
critic role end-to-end against it, and posts a Dark Factory Validation
comment with the appropriate label transition.

Lifecycle (per tick):

1. Fetch the PR (head SHA, diff, comments).
2. **CI-pending gate (KDD: never-ambiguous-CI):** if any check is
   `pending` / `queued` / `in_progress`, exit 0 with `CI_PENDING_NOOP`.
   The critic is invoked ONLY when CI is in a terminal state (all
   `success`, or any `failure`/`cancelled`/`timed_out`). Without this
   gate, the critic could see "CI status: pending" and have to guess.
3. **Idempotency on PR head SHA:** if a validator comment for the
   current head SHA already exists, exit 0 with `ALREADY_VERDICT_NOOP`.
   We embed `<!-- factory:validator head=<short_sha> -->` in every
   posted comment; greppable from `gh pr view --json comments`.
4. Fresh-clone the target repo into `runs/<run_id>/clone/` and check
   out the PR head ref (KDD-7: fresh clone, never reuse a worktree).
5. Read CLAUDE.md from the cloned repo and parse the 6 gate commands
   from the `## Gate commands` heading. Run each in order via
   `subprocess.run(args=[...], shell=False)` (KDD-13). Continue running
   ALL gates even if some fail -- the critic needs the full picture.
6. Build the critic prompt via `holdout.build_critic_prompt(...)`,
   passing ONLY the six allowed inputs (issue body, diff, pytest
   output, ui-smoke output, ci status, gates). Coder transcripts /
   planner notes / PR descriptions are NOT in scope here -- the
   holdout-prompt builder's signature enforces that structurally.
7. Invoke `subprocess_runner.run_role("validator", prompt, ...)` with
   a 10-min cap. Parse stdout into a `Verdict`.
8. Post the `## Dark Factory Validation` comment with the marker. Apply
   labels: PASS -> `factory:approved`, NEEDS_FIX / downgraded REJECT ->
   `factory:needs-fix`. All paths remove `factory:needs-review`.

Reject-bias (KDD-6 variant): on parse failure, default to NEEDS_FIX
(NOT REJECT). The coder gets one more attempt.

Reject-invariant (settled 2026-07-02): a model `REJECT` verdict on a
BUILT PR is DOWNGRADED to `NEEDS_FIX` before labels are applied (see
`_reject_to_needs_fix`), so a built PR always gets fix-pr attempts and
escalates to `factory:needs-human` after the coder fix-budget cap --
never terminal `factory:rejected`. `factory:rejected` is a TRIAGE-ONLY
outcome (a bad seed); the validator never produces it, matching the Flow
state graph (`factory_spec.build_state_graph`: `rejected` reachable only
from `triaging`). Applies to ALL providers so the state machine has one
invariant.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

from void_furnace import git as git_module
from void_furnace import github as github_module
from void_furnace import harness, holdout, labels, mission_artifacts, subprocess_runner
from void_furnace import run_dir as run_dir_module
from void_furnace.config import Config
from void_furnace.mission_artifacts import NamedArtifact
from void_furnace.models import RoleAssignment, get_client
from void_furnace.models import anthropic_cli as _anthropic_cli
from void_furnace.models.config import PROVIDER_ENV_VARS
from void_furnace.state import State
from void_furnace.types import RoleResult, ValidatorResult, Verdict

# Phase OSS Step 12.5 (M5 model-routing wiring): these are now the
# FALLBACKS for ``harness.resolve_assignment("validator_primary"/
# "validator_adversarial", ...)``. The live tick reads the active
# harness's ``models.toml`` rows; CURRENT=v1 resolves byte-identically
# (v1 pins primary=anthropic_cli/claude-sonnet-4-6,
# adversarial=deepseek/deepseek-chat), and the R8 catastrophe path falls
# back to these constants (preserving today's split-critic behaviour).
# ``harness checkout v3`` routes both slots to open ollama models (qwen
# vs llama, kept family-diverse for critic diversity). KDD-2 holdout
# principle is preserved -- this is plumbing; the critic prompt
# construction (``build_prompt`` in this module) remains constitutionally
# frozen.
#
# Phase M Step M4: split-critic assignments (primary + adversarial) per
# D10 (Claude + DeepSeek adversarial default). The original
# ``_VALIDATOR_ASSIGNMENT`` alias is retained as a synonym for the
# primary slot so existing tests (e.g. test_validator_integration.py)
# that introspect the module symbol continue to work.
_VALIDATOR_PRIMARY_ASSIGNMENT = RoleAssignment(
    provider="anthropic_cli", model_id="claude-sonnet-4-6", params={}
)
_VALIDATOR_ADVERSARIAL_ASSIGNMENT = RoleAssignment(
    provider="deepseek", model_id="deepseek-chat", params={}
)
# Backward-compat alias -- some tests inspect this symbol directly.
_VALIDATOR_ASSIGNMENT = _VALIDATOR_PRIMARY_ASSIGNMENT

# Emergency single-critic escape hatch (M4): when set to ``"single"``
# this env var disables the adversarial second invocation. Primary
# still runs as normal. Operator-facing: ``VF_OVERRIDE_VALIDATOR_MODE=single``
# in ``/etc/void_furnace/secrets.env`` (or a transient ``systemd-run -E``
# overlay) cleanly reverts to v0/V1 single-critic behavior. Any other
# value (including absent) leaves dual-critic mode enabled.
_VF_OVERRIDE_VALIDATOR_MODE_ENV: str = "VF_OVERRIDE_VALIDATOR_MODE"
_VF_OVERRIDE_SINGLE: str = "single"

logger = logging.getLogger(__name__)


VALIDATOR_TIMEOUT_S = 600  # 10 minutes
GATE_TIMEOUT_S = 600  # per gate command -- generous; UI smoke can be slow


def _should_run_adversarial(adversarial_assignment: RoleAssignment) -> bool:
    """True iff the adversarial critic slot should be invoked this tick.

    Phase M Step M4: dual-critic mode is the v1 default per D10
    (Claude + DeepSeek). The operator may flip to single-critic mode
    in emergencies by setting ``VF_OVERRIDE_VALIDATOR_MODE=single``;
    primary still runs as normal, the adversarial call is skipped, and
    only one cost-ledger row is written.

    Secondary safety net (the "pair unsafe configs with safety checks"
    rule from ``security.md``): if the adversarial provider's API
    credential is absent, fall back to single-critic mode rather than
    crashing every tick on an auth error.

    Phase OSS Step 12.5 (M5 wiring): the credential check now follows the
    RESOLVED adversarial provider (``adversarial_assignment``) rather than
    hardcoding ``DEEPSEEK_API_KEY``. Under v1 the adversarial slot is
    DeepSeek, so this still gates on ``DEEPSEEK_API_KEY`` exactly as before
    (byte-identical). Under v3 the adversarial slot is a local ``ollama``
    model that needs NO credential, so the deliberately family-diverse
    open critic actually runs -- where the old hardcoded check would have
    silently skipped it (a producer/consumer gap: v3's ``models.toml``
    pins a dual open-critic, but the dispatch gate would have run single).
    Providers absent from :data:`PROVIDER_ENV_VARS` (ollama / ollama_agentic)
    are credential-free and never trigger the fallback.
    """
    if os.environ.get(_VF_OVERRIDE_VALIDATOR_MODE_ENV, "").strip() == _VF_OVERRIDE_SINGLE:
        return False
    env_var = PROVIDER_ENV_VARS.get(adversarial_assignment.provider)
    if env_var is not None and not os.environ.get(env_var, "").strip():
        # The resolved adversarial provider needs a credential that is
        # unset -- fall back to single-critic rather than break the tick.
        return False
    return True


# Open / local-model providers: zero marginal cost, and (per the OSS soak)
# their critic output sits below the Claude baseline. Mirror of the zero-cost
# provider set in ``models/pricing.py``.
_OPEN_PROVIDERS = frozenset({"ollama", "ollama_agentic", "llamacpp", "llamacpp_agentic"})


def _adversarial_override_suppressed(
    adversarial_assignment: RoleAssignment,
    gate_outputs: list[GateOutput],
) -> bool:
    """True iff a lone adversarial non-PASS should be DOWNGRADED to advisory.

    T6 (OSS-F flip): the open-model adversarial critic (e.g. coder-30b) sits
    below the Claude baseline and false-rejects correct PRs -- on the v4
    re-soak it returned NEEDS_FIX on PR #154 over a ``divide(nan, 0)`` claim
    that the 85 passing tests AND ``validator_primary``'s PASS both disprove,
    blocking the auto-merge. Fix ("gates+primary win"): when the adversarial
    ran on an OPEN provider AND every mechanical gate passed (objective ground
    truth), its lone non-PASS is advisory -- it does NOT override primary's
    PASS. The Claude/v1 path (``anthropic_cli`` / ``deepseek`` adversarial)
    keeps its veto unchanged: a strong adversarial's dissent still blocks even
    against green gates.

    Returns False (override stands -- pre-T6 behavior) when EITHER the
    adversarial is not an open provider OR any gate failed: a real gate failure
    must still block regardless of which model flagged it.
    """
    if adversarial_assignment.provider not in _OPEN_PROVIDERS:
        return False
    return all(g.exit_code == 0 for g in gate_outputs)


def _gate_red_override(
    verdict: Verdict,
    gate_outputs: list[GateOutput],
    run_id: str,
) -> Verdict:
    """Deterministic gate-red guard: a red quality gate forces NEEDS_FIX.

    The over-pass hole the open-model-config spike measures: the gate
    exit codes are fed to the critic *in the prompt*, but nothing forces
    the verdict to honor them -- a weaker ``validator_primary`` (e.g.
    Config A's small model) can return PASS on a gate-RED diff anyway.
    This guard evaluates BEFORE the LLM verdict is trusted: if the
    (possibly LLM-``PASS``) ``verdict`` is ``PASS`` but ANY gate exited
    non-zero, override to ``NEEDS_FIX`` regardless of what the model said.

    Objective ground truth (a process exit code) wins over an LLM verdict.
    Only ever makes the verdict *more* conservative -- ``REJECT`` and
    ``NEEDS_FIX`` pass through unchanged. Returns the original ``verdict``
    when it isn't PASS or when every gate is green.
    """
    if verdict.outcome != "PASS":
        return verdict
    red = [g for g in gate_outputs if g.exit_code != 0]
    if not red:
        return verdict
    failed = ", ".join(f"`{g.command}` (exit {g.exit_code})" for g in red)
    return Verdict(
        outcome="NEEDS_FIX",
        reason=(f"quality gate(s) failed; LLM PASS overridden by gate-red guard: {failed}"),
        raw_output=verdict.raw_output,
        role="validator",
        run_id=run_id,
    )


def _reject_to_needs_fix(verdict: Verdict, run_id: str) -> Verdict:
    """Reject-invariant guard: a model ``REJECT`` becomes ``NEEDS_FIX``.

    Settled 2026-07-02: the validator must NEVER land a *built* PR in
    terminal ``factory:rejected``. ``rejected`` is a **triage-only** outcome
    (a bad seed, before any code is written); once a request is *accepted*
    the factory works it until it can only **merge** or **escalate to
    ``needs-human``**. A model ``REJECT`` verdict is therefore downgraded to
    ``NEEDS_FIX`` so the bounded fix-pr loop retries and, after the coder
    fix-budget cap, the recovery sweep (``recovery._case3_exhausted_fix_budget``)
    escalates the issue to ``factory:needs-human`` -- recoverable, never
    terminally lost.

    Motivation: the first live v5 (Config-B, coder-30b single critic) soak
    showed the lone open critic issuing terminal ``REJECT`` on a *fixable* PR
    (``void_furnace_calc`` PR #181: ``ModuleNotFoundError: No module named
    'src'`` -- a src-layout / packaging issue a fix-pr attempt clears), which
    killed the fix loop prematurely. A weak model over-classifies fixable
    issues as unfixable, so the invariant cannot depend on the model.

    Applies to ALL providers (the Claude dev/test bridge included) so the
    Flow state machine (``factory_spec.build_state_graph``: ``rejected``
    reachable only from ``triaging``) has a single invariant. Covers BOTH
    the primary and the adversarial critic -- an adversarial override funnels
    back through the single re-parsed ``verdict`` this runs on. The model's
    reason is preserved so the coder's fix-pr attempt keeps the rejection
    rationale. Pass-through for PASS / NEEDS_FIX.
    """
    if verdict.outcome != "REJECT":
        return verdict
    return Verdict(
        outcome="NEEDS_FIX",
        reason=(
            "model REJECT downgraded to NEEDS_FIX (reject-invariant: the "
            "validator never terminally rejects a built PR; escalates to "
            "needs-human after the fix-budget cap). Model reason: "
            f"{verdict.reason}"
        ),
        raw_output=verdict.raw_output,
        role="validator",
        run_id=run_id,
    )


_REFUTE_VERDICT_RE = re.compile(
    r"^\s*REFUTE_VERDICT\s*:\s*(REAL|BOGUS)\s*$", re.IGNORECASE | re.MULTILINE
)


def _refute_says_bogus(stdout: str) -> bool:
    """True iff the C refute pass CONFIDENTLY declared the claimed defect BOGUS.

    Any parse failure, an empty result, or a REAL verdict -> False (conservative:
    keep the first critic's veto; only a clear BOGUS drops it).
    """
    m = _REFUTE_VERDICT_RE.search(stdout or "")
    if m is None:
        return False
    return m.group(1).upper() == "BOGUS"


# Terminal states (a check has finished). Pending states block the run.
_PENDING_STATUSES = frozenset({"pending", "queued", "in_progress", "waiting", "requested"})

_VERDICT_LINE_RE = re.compile(r"^\s*VERDICT\s*:\s*(\S+)\s*$", re.IGNORECASE | re.MULTILINE)
_REASON_LINE_RE = re.compile(r"^\s*REASON\s*:\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE)

# Matches `1. \`uv sync\`` style numbered gate lines under `## Gate commands`.
_GATE_LINE_RE = re.compile(r"^\s*\d+\.\s*`([^`]+)`\s*$")

_RUN_ID_SAFE = re.compile(r"^[A-Za-z0-9_-]+$")


# ----------------------------------------------------------------------
# Marker / idempotency helpers
# ----------------------------------------------------------------------


def _short_sha(sha: str) -> str:
    """Return a 7-char prefix for the head SHA (matches `git log --oneline`).

    Kept as a separate helper from :func:`_marker_sha` because it is also
    used in the human-facing fields of the validator comment body (where
    7 chars keeps the comment readable) while the idempotency marker
    itself widened to 12 chars in H2 to close the theoretical collision
    surface Inv 04 flagged.
    """
    return sha[:7] if len(sha) >= 7 else sha


def _marker_sha(sha: str) -> str:
    """Return a 12-char prefix for embedding in the idempotency marker.

    H2 widened the marker SHA from 7 to 12 chars. Backward-compat: the
    detection path (``_already_has_verdict``) matches BOTH 7-char and
    12-char markers in existing comments, so previously-posted 7-char
    markers still count as "already verdicted".
    """
    return sha[:12] if len(sha) >= 12 else sha


def marker_for(head_sha: str) -> str:
    """The HTML-comment marker we embed in validator comments for idempotency.

    Used both for embedding in posted comments AND for greppable
    detection in already-posted comment bodies. As of H2, newly-emitted
    markers carry a 12-char SHA prefix; the detection path remains
    backward-compatible with 7-char markers from pre-H2 comments.
    """
    return f"<!-- {labels.VALIDATOR_MARKER_PREFIX} head={_marker_sha(head_sha)} -->"


# Matches the existing-comment marker for EITHER the 7-char (pre-H2) or
# 12-char (H2+) SHA prefix. Detection is backward-compatible by design:
# the only attribute that changed in H2 is the WIDTH of the emitted
# SHA, not the marker shape -- pre-H2 comments stay recognized.
_MARKER_DETECTION_RE = re.compile(
    rf"<!-- {labels.VALIDATOR_MARKER_PREFIX} head=[0-9a-fA-F]{{7,40}} -->",
)


def _already_has_verdict(comments: list[dict[str, Any]], head_sha: str) -> bool:
    """True iff any existing comment carries a marker for ``head_sha``.

    Per-comment detection is delegated to :func:`_comment_carries_marker`
    (the single source of marker-detection semantics) so this any-comment
    scan and the label-reconcile path cannot drift. A match means "the
    validator has already posted a verdict for this commit"; re-posting
    would spam the PR.
    """
    for comment in comments:
        body = comment.get("body")
        if not isinstance(body, str):
            continue
        if _comment_carries_marker(body, head_sha):
            return True
    return False


def _comment_carries_marker(body: str, head_sha: str) -> bool:
    """True iff a single comment ``body`` carries the marker for ``head_sha``.

    The single source of marker-detection semantics: backward-compat layered
    detection accepting BOTH the new 12-char marker AND any pre-H2 7-char
    marker that is a prefix of the same ``head_sha`` (plus the 7-40 char
    defensive prefix form). Consumed by BOTH :func:`_already_has_verdict`
    (any-comment scan) and the label-reconcile path (which needs to know
    WHICH comment holds the verdict for the current head SHA).
    """
    new_marker = marker_for(head_sha)
    short_marker = f"<!-- {labels.VALIDATOR_MARKER_PREFIX} head={_short_sha(head_sha)} -->"
    if new_marker in body or short_marker in body:
        return True
    for found in _MARKER_DETECTION_RE.findall(body):
        prefix = found.split("head=", 1)[1].split(" ", 1)[0]
        if head_sha.startswith(prefix):
            return True
    return False


# Leniently match the ``**Verdict:** <OUTCOME>`` line ``_format_comment``
# emits, tolerant of surrounding whitespace and case. The outcome token is
# a bare word (PASS / NEEDS_FIX / REJECT / NEEDS_HUMAN); we uppercase it and
# let the caller decide what to do with an unknown value. Distinct from
# ``_VERDICT_LINE_RE`` (line 283), which matches the raw ``VERDICT: <token>``
# stdout line the critic emits -- this one matches the posted *comment* body.
_COMMENT_VERDICT_LINE_RE = re.compile(
    r"\*\*\s*Verdict\s*:\s*\*\*\s*([A-Za-z_]+)",
    re.IGNORECASE,
)


def _outcome_from_verdict_comment(comments: list[dict[str, Any]], head_sha: str) -> str | None:
    """Return the uppercased outcome recorded in the marked verdict comment.

    Finds the comment carrying the ``head_sha`` marker (the same marker
    :func:`_already_has_verdict` matches) and leniently parses THAT comment's
    ``**Verdict:** <OUTCOME>`` line (see :func:`_format_comment`). Returns the
    uppercased outcome string (e.g. ``"NEEDS_FIX"``), or ``None`` when there is
    no marked comment or no parseable ``Verdict`` line.

    Used by the idempotency-noop path to reconcile labels to the verdict
    already on record when a prior tick posted the comment but was interrupted
    before applying labels (the livelock the guard otherwise perpetuates).
    """
    for comment in comments:
        body = comment.get("body")
        if not isinstance(body, str):
            continue
        if not _comment_carries_marker(body, head_sha):
            continue
        match = _COMMENT_VERDICT_LINE_RE.search(body)
        if match:
            return match.group(1).upper()
        # Marked comment but no parseable Verdict line -> unreconcilable.
        return None
    return None


# ----------------------------------------------------------------------
# CI-pending gate
# ----------------------------------------------------------------------


def _ci_is_pending(checks: list[dict[str, Any]]) -> bool:
    """True iff any check is still running.

    `gh pr checks --json name,status,conclusion` emits a list of
    objects. `status` is the lifecycle field (`completed` /
    `in_progress` / etc); `conclusion` is the result for completed
    checks. We block on any non-terminal status.
    """
    for check in checks:
        status = check.get("status")
        if isinstance(status, str) and status.lower() in _PENDING_STATUSES:
            return True
    return False


# ----------------------------------------------------------------------
# Gate-command parsing + execution
# ----------------------------------------------------------------------


def parse_gate_commands(claude_md: str) -> list[str]:
    """Extract the numbered gate command list from CLAUDE.md.

    Reads everything under the `## Gate commands` heading until the next
    heading. Each line of the form ``  N. `<cmd>` `` is captured.
    Returns the verbatim command strings in order. Empty list if the
    section is missing or unparseable -- callers should treat that as a
    GATE_RUN_FAIL.
    """
    lines = claude_md.splitlines()
    in_section = False
    gates: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("## Gate commands"):
            in_section = True
            continue
        if in_section and stripped.startswith("## "):
            # Hit the next H2 -- end of section.
            break
        if not in_section:
            continue
        match = _GATE_LINE_RE.match(line)
        if match is not None:
            gates.append(match.group(1).strip())
    return gates


@dataclass(frozen=True)
class GateOutput:
    """Captured stdout+stderr+exit_code for a single gate command run."""

    command: str
    stdout: str
    stderr: str
    exit_code: int


def _run_gate(
    command: str,
    cwd: Path,
    *,
    subprocess_mod: ModuleType,
    timeout_s: int = GATE_TIMEOUT_S,
) -> GateOutput:
    """Run a single gate command in `cwd`. KDD-13: shell=False, args list.

    The command string from CLAUDE.md is split on whitespace -- V1
    expects simple commands like `uv run pytest -q` and
    `bash scripts/ui-smoke.sh`. Anything more exotic is out of scope.
    """
    args = command.split()
    if not args:
        return GateOutput(command=command, stdout="", stderr="(empty command)", exit_code=-1)
    try:
        result = subprocess_mod.run(  # noqa: PLW1510 -- explicit returncode handled
            args,
            capture_output=True,
            text=True,
            shell=False,
            cwd=str(cwd),
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired as exc:
        return GateOutput(
            command=command,
            stdout="",
            stderr=f"(timed out after {timeout_s}s: {exc})",
            exit_code=-1,
        )
    return GateOutput(
        command=command,
        stdout=result.stdout,
        stderr=result.stderr,
        exit_code=result.returncode,
    )


def _combine(out: GateOutput) -> str:
    """Combine stdout + stderr + trailing exit-code annotation."""
    parts = [out.stdout]
    if out.stderr:
        parts.append(out.stderr)
    parts.append(f"\n[exit_code={out.exit_code}]\n")
    return "".join(parts)


def _find_output(gate_outputs: list[GateOutput], needle: str) -> str:
    """Return combined output of the first gate whose command contains `needle`.

    Used to pick out pytest / ui-smoke output for the holdout prompt
    without coupling to the exact command string.
    """
    for out in gate_outputs:
        if needle in out.command:
            return _combine(out)
    return ""


# ----------------------------------------------------------------------
# Gate-evidence renderer (Phase CV Step 2)
#
# The deterministic gate results (which gate exited non-zero, the pytest
# short-summary tail, the ruff findings with file:line:rule) exist in this
# run but historically NEVER reached the coder's fix prompt -- it saw only the
# critic's one-line ``VERDICT: X / REASON: Y`` prose (production PR #199: the
# coder never heard about the one remaining ruff UP007 finding keeping a gate
# red, only the critic's -- wrong -- prose). ``_render_gate_evidence`` renders
# the red gates as a machine-parseable markdown section that ``_format_comment``
# appends to the NEEDS_FIX comment; the coder's ``_fetch_prior_critic_feedback``
# extracts it back out by the ``labels.GATE_EVIDENCE_START`` /
# ``labels.GATE_EVIDENCE_END`` fences. Delimiter contract lives in BOTH files'
# docstrings + ``labels.py`` (the single source of truth for the fences).
# ----------------------------------------------------------------------

# Max lines of gate output rendered per red gate in the evidence section. The
# useful signal -- the pytest short-summary tail, the ruff findings -- lives at
# the END of the output, so we keep the tail and bound it so a huge failure
# dump can't balloon the PR comment.
_GATE_EVIDENCE_MAX_LINES = 40


def _gate_evidence_tail(out: GateOutput, max_lines: int) -> str:
    """Return the most-useful bounded tail of a single red gate's output.

    For pytest, prefer the ``short test summary`` region (the
    ``=== short test summary info ===`` / ``N failed`` block pytest prints
    LAST) so the coder sees WHICH tests failed rather than a full traceback
    dump. For ruff / lint / other gates the findings (``file:line:col: RULE``)
    and the trailing summary already sit at the end, so a plain tail suffices.
    Combines stdout+stderr, keeps only the last ``max_lines`` lines of the
    selected region, and prepends a truncation note when it clipped.
    """
    combined = out.stdout
    if out.stderr:
        combined = f"{combined}\n{out.stderr}" if combined else out.stderr
    lines = combined.rstrip("\n").splitlines()
    if "pytest" in out.command:
        summary_idx: int | None = None
        for idx, line in enumerate(lines):
            if "short test summary" in line.lower():
                summary_idx = idx
        if summary_idx is not None:
            lines = lines[summary_idx:]
    truncated = len(lines) > max_lines
    if truncated:
        lines = lines[-max_lines:]
    body = "\n".join(lines)
    if truncated:
        body = f"...(truncated to last {max_lines} lines)\n{body}"
    return body


def _evidence_fence(content: str) -> str:
    """Return a backtick fence longer than any backtick run in ``content``.

    CommonMark: a fenced code block may contain shorter backtick runs but not
    an equal-or-longer one. Gate output (ruff messages, pytest reprs) can carry
    backticks, so we widen the fence rather than risk a broken render. The
    coder-side extraction keys off the HTML-comment fences, not these code
    fences, so this is purely render-robustness for the human-facing comment.
    """
    longest = 0
    run = 0
    for ch in content:
        if ch == "`":
            run += 1
            longest = max(longest, run)
        else:
            run = 0
    return "`" * max(3, longest + 1)


def _render_gate_evidence(gate_outputs: list[GateOutput]) -> str:
    """Render the machine-captured RED-gate evidence section (PURE).

    Returns ``""`` when no gate exited non-zero. Otherwise returns a block
    delimited by ``labels.GATE_EVIDENCE_START`` / ``labels.GATE_EVIDENCE_END``
    (the stable contract the coder's ``_fetch_prior_critic_feedback`` extracts
    by) containing, per red gate: the gate command, its exit code, and the most
    useful bounded tail of its output (``_gate_evidence_tail``: the pytest
    short-summary tail; the ruff/lint findings). Deterministic ground truth,
    not critic prose -- it threads through the fix prompt so the fix loop is
    steered by the actual failing gate, not the critic's summary alone.
    """
    red = [g for g in gate_outputs if g.exit_code != 0]
    if not red:
        return ""
    parts: list[str] = [
        labels.GATE_EVIDENCE_START,
        "### Gate Evidence (deterministic)",
        "",
        "The following quality gate(s) exited non-zero. This is machine-captured "
        "output (not critic prose) -- resolve every finding below before "
        "re-submitting.",
        "",
    ]
    for out in red:
        tail = _gate_evidence_tail(out, _GATE_EVIDENCE_MAX_LINES)
        fence = _evidence_fence(tail)
        parts.append(f"**Gate:** `{out.command}` (exit_code={out.exit_code})")
        parts.append("")
        parts.append(fence)
        parts.append(tail)
        parts.append(fence)
        parts.append("")
    parts.append(labels.GATE_EVIDENCE_END)
    return "\n".join(parts)


# ----------------------------------------------------------------------
# Verdict-vs-gate contradiction detector (Phase CV Step 3)
#
# The C refute pass (the sole open-critic false-reject guard, in ``run`` below)
# historically fired ONLY when EVERY gate was green. Soak round 1 (PR #199)
# exposed the hole: the v5 critic HALLUCINATED test failures on an 85/85-green
# pytest run, but the refute pass was SKIPPED because one UNRELATED gate (a ruff
# UP007 finding) was red -- so the hallucinated NEEDS_FIX stood and escalated a
# near-mergeable PR. This detector lets the refute pass ALSO fire when the
# critic's REASON directly CONTRADICTS a GREEN gate (claims a test is failing
# while the pytest gate exited 0), even with an unrelated gate red. It only
# DECIDES WHETHER TO INVOKE the fact-check -- the refute model stays the sole
# decider of the downgrade (PR #240 lesson: never mechanically auto-downgrade a
# genuine semantic REJECT).
# ----------------------------------------------------------------------

# Keyword set (matched case-insensitively against the critic's REASON). Every
# phrase asserts an EXISTING test RAN AND FAILED -- the only claim a GREEN pytest
# gate directly disproves. Deliberately EXCLUDES coverage-gap / negated language
# ("no test covers X", "missing test", "untested", "tests fail TO COVER"): a green
# gate does NOT disprove a MISSING-test / uncovered-behaviour / semantic claim
# (PR #240 lesson). Two conservative guards keep this on the right side of the
# line: (1) the ``tests?\s+fail\w*`` alt carries a ``(?!\s+to\b)`` negative
# lookahead so "tests fail to cover/exercise/..." (a capability gap) does NOT
# match; (2) :func:`_claims_test_failure` drops any match preceded by a nearby
# absence marker (:data:`_TEST_CLAIM_NEGATION_RE`) so "no failing tests" / "lacks
# failing tests" do NOT fire. Biased toward NOT firing -- a false negative just
# preserves today's all-green-only behaviour, while a false positive only costs
# one bounded, model-decided refute call.
_TEST_FAILURE_CLAIM_RE = re.compile(
    r"(?:"
    r"\bfailing\s+tests?\b"  # "a failing test" / "failing tests"
    r"|\bfailed\s+tests?\b"  # "a failed test" / "failed tests"
    r"|\btests?\s+fail\w*(?!\s+to\b)"  # "test fails"/"tests failed"; NOT "tests fail to cover"
    r"|\btests?\s+(?:are|is)\s+failing\b"  # "tests are failing" / "test is failing"
    r"|\bassertion\s*(?:error|failed)\b"  # "assertion error/failed" / "assertionerror"
    r"|\bpytest\s+fail\w*"  # direct false claim: "pytest failed" / "pytest failing"
    r")",
    re.IGNORECASE,
)

# Absence / negation markers (see _claims_test_failure). When one sits just
# BEFORE a failure phrase, the phrase is a MISSING-test / coverage-gap claim
# ("no failing tests", "the PR lacks failing tests"), NOT a claim that an
# existing test failed -- a green gate does NOT disprove it (PR #240 lesson), so
# it must NOT fire.
_TEST_CLAIM_NEGATION_RE = re.compile(r"\b(?:no|lacks?|without|missing|absent)\b", re.IGNORECASE)

# Characters before a failure-phrase match to scan for a negation marker. Every
# observed negated phrasing puts the marker within a couple tokens ("no failing
# tests", "the PR lacks failing tests", "no test fails"), so a short window
# suppresses them without swallowing a negation from an earlier sentence.
_NEGATION_LOOKBACK_CHARS = 24


def _claims_test_failure(reason: str) -> bool:
    """True iff ``reason`` asserts an EXISTING test RAN AND FAILED.

    A failure phrase (:data:`_TEST_FAILURE_CLAIM_RE`) counts ONLY when it is not
    negated by a nearby preceding absence marker (:data:`_TEST_CLAIM_NEGATION_RE`,
    scanned within :data:`_NEGATION_LOOKBACK_CHARS`). This is the guard that keeps
    the detector on the RIGHT side of the PR #240 line: "the tests fail" /
    "AssertionError" / "pytest failed" fire, but "no failing tests", "the PR lacks
    failing tests", and "tests fail to cover X" do NOT -- a green pytest gate
    disproves a real failure, never a missing-test / uncovered-behaviour claim.
    """
    for m in _TEST_FAILURE_CLAIM_RE.finditer(reason):
        preceding = reason[max(0, m.start() - _NEGATION_LOOKBACK_CHARS) : m.start()]
        if _TEST_CLAIM_NEGATION_RE.search(preceding):
            continue
        return True
    return False


def _gate_is_green(gate_outputs: list[GateOutput], needle: str) -> bool:
    """True iff the FIRST gate whose command contains ``needle`` exited 0.

    Mirrors :func:`_find_output`'s needle-based gate identification (first gate
    whose command contains the needle) so "the pytest gate" resolves to the same
    gate here and in the holdout prompt. Returns False when no such gate ran --
    conservative: absent a green gate there is nothing for the reason to
    contradict.
    """
    for out in gate_outputs:
        if needle in out.command:
            return out.exit_code == 0
    return False


def _reason_contradicts_green_gate(reason: str, gate_outputs: list[GateOutput]) -> bool:
    """True iff the critic's non-PASS ``reason`` claims a failure a GREEN gate disproves.

    PURE over ``(reason, gate_outputs)``. Fires ONLY on the one evidence-backed
    contradiction we can assert deterministically: the reason claims an existing
    test RAN AND FAILED (:func:`_claims_test_failure` -- which excludes coverage-
    gap / negated phrasings) while the pytest gate exited 0. Used to WIDEN the
    refute-pass precondition so a lone open critic's green-gate-contradicting
    claim is fact-checked even when an UNRELATED gate is red -- it never itself
    downgrades anything (the refute model decides; PR #240 lesson). Empty reason
    or no green pytest gate -> False.
    """
    if not reason:
        return False
    return _gate_is_green(gate_outputs, "pytest") and _claims_test_failure(reason)


# ----------------------------------------------------------------------
# Verdict parsing
# ----------------------------------------------------------------------


def parse_verdict(raw_output: str, run_id: str) -> Verdict:
    """Parse claude's stdout into a `Verdict`.

    Picks the FIRST `VERDICT:` line found (case-insensitive). On parse
    failure, returns NEEDS_FIX with reason "could not parse validator
    output" -- the validator's safe default is "coder gets another
    attempt", NOT REJECT. (A model-emitted REJECT token is parsed
    faithfully here but downgraded to NEEDS_FIX at the workflow level by
    `_reject_to_needs_fix` -- the reject-invariant; see the module docstring.)
    """
    match = _VERDICT_LINE_RE.search(raw_output)
    if match is None:
        return Verdict(
            outcome="NEEDS_FIX",
            reason="could not parse validator output",
            raw_output=raw_output,
            role="validator",
            run_id=run_id,
        )
    token = match.group(1).strip().upper().rstrip(":,.;")
    if token == "PASS":
        outcome: str = "PASS"
    elif token == "NEEDS_FIX":
        outcome = "NEEDS_FIX"
    elif token == "REJECT":
        outcome = "REJECT"
    else:
        return Verdict(
            outcome="NEEDS_FIX",
            reason="could not parse validator output",
            raw_output=raw_output,
            role="validator",
            run_id=run_id,
        )

    reason = ""
    reason_match = _REASON_LINE_RE.search(raw_output, match.end())
    if reason_match is not None:
        reason = reason_match.group(1).strip()
    if not reason:
        reason = "(no reason provided)"

    return Verdict(
        outcome=outcome,  # type: ignore[arg-type]
        reason=reason,
        raw_output=raw_output,
        role="validator",
        run_id=run_id,
    )


# ----------------------------------------------------------------------
# Comment formatting + label transitions
# ----------------------------------------------------------------------


def _format_comment(
    verdict: Verdict,
    head_sha: str,
    pr_number: int,
    adversarial_advisory: Verdict | None = None,
    gate_outputs: list[GateOutput] | None = None,
) -> str:
    """Format the Dark Factory Validation comment.

    Embeds the head-SHA marker as an HTML comment so the next tick can
    detect it (idempotency). The marker MUST appear in every comment
    emitted by this workflow -- and stays LAST, after the (optional) gate
    evidence, so ``_already_has_verdict`` still greps it on the next tick.

    ``adversarial_advisory`` (T6): when set, the open-model adversarial critic
    returned a non-PASS that was downgraded to advisory (gates green + primary
    PASS). Surface it so the override is observable -- it's the signal for
    judging whether the open adversarial is reliably wrong.

    ``gate_outputs`` (Phase CV Step 2): the run's captured gate results. When
    the verdict is NEEDS_FIX (the fix-triggering outcome) AND >=1 gate exited
    non-zero, ``_render_gate_evidence`` appends a machine-parseable red-gate
    evidence section between the ``labels.GATE_EVIDENCE_START`` /
    ``labels.GATE_EVIDENCE_END`` fences so the coder's fix prompt gets the
    deterministic ground truth (not just the critic's one-line reason). The
    section is placed AFTER the ``**Reason:**`` line (so ``parse_critic_comment``
    still binds the real reason -- first-REASON-after-VERDICT wins) and BEFORE
    the idempotency marker (which must remain last). Defaults to None so the
    other call paths and existing tests render byte-identically.
    """
    advisory_block = ""
    if adversarial_advisory is not None:
        advisory_block = (
            f"**Adversarial critic (advisory, open model):** "
            f"{adversarial_advisory.outcome} -- downgraded to advisory because all "
            f"gates passed and the primary critic returned PASS (T6). "
            f"Reason: {adversarial_advisory.reason}\n\n"
        )
    evidence_block = ""
    if verdict.outcome == "NEEDS_FIX" and gate_outputs:
        rendered = _render_gate_evidence(gate_outputs)
        if rendered:
            evidence_block = f"{rendered}\n\n"
    return (
        f"## Dark Factory Validation\n\n"
        f"**Verdict:** {verdict.outcome}\n\n"
        f"**Reason:** {verdict.reason}\n\n"
        f"{advisory_block}"
        f"**PR:** #{pr_number}\n"
        f"**Head SHA:** `{_short_sha(head_sha)}`\n"
        f"_run_id: {verdict.run_id}_\n\n"
        f"{evidence_block}"
        f"{marker_for(head_sha)}\n"
    )


def _format_gate_fail_comment(reason: str, head_sha: str, pr_number: int, run_id: str) -> str:
    """Comment for the GATE_RUN_FAIL path -- no critic was invoked."""
    return (
        f"## Dark Factory Validation\n\n"
        f"**Verdict:** NEEDS_FIX\n\n"
        f"**Reason:** validator could not run gates -- {reason}\n\n"
        f"**PR:** #{pr_number}\n"
        f"**Head SHA:** `{_short_sha(head_sha)}`\n"
        f"_run_id: {run_id}_\n\n"
        f"{marker_for(head_sha)}\n"
    )


def _format_no_linked_issue_comment(head_sha: str, pr_number: int, run_id: str) -> str:
    """Comment for the NO_LINKED_ISSUE path -- holdout invariant blocks
    silent fallback to PR body, manual triage required.

    The marker is still embedded so idempotency works on the same head
    SHA (next tick won't re-post the same notice).
    """
    return (
        f"## Dark Factory Validation\n\n"
        f"**Verdict:** NEEDS_HUMAN\n\n"
        f"**Reason:** no linked issue found -- validator refuses to "
        f"substitute PR body for spec; manual triage required.\n\n"
        f"**PR:** #{pr_number}\n"
        f"**Head SHA:** `{_short_sha(head_sha)}`\n"
        f"_run_id: {run_id}_\n\n"
        f"{marker_for(head_sha)}\n"
    )


def _format_missing_artifacts_comment(
    missing: tuple[NamedArtifact, ...],
    head_sha: str,
    pr_number: int,
    run_id: str,
) -> str:
    """Format the Dark Factory Validation comment for the Phase 1.6 P1
    pre-flight MISSING_NAMED_ARTIFACT path.

    Mirrors ``_format_comment``'s structure (head-SHA marker, run_id,
    PR + head fields) but adds a ``## Missing artifact details`` block
    that surfaces each missing artifact's source excerpt verbatim.

    The single-line ``Reason:`` field stays operator-grep-friendly
    (comma-separated artifact paths/identifiers). The details block
    gives the human reading the PR enough context to act -- which HI
    the artifact is cited under, what MISSION literally said.
    """
    reason_values = ", ".join(a.value for a in missing)
    bullets = []
    for artifact in missing:
        cited = artifact.cited_hi if artifact.cited_hi else "MISSION"
        bullets.append(f'- **{artifact.value}** (cited under {cited}): "{artifact.source_excerpt}"')
    details = "\n".join(bullets)
    return (
        f"## Dark Factory Validation\n\n"
        f"**Verdict:** NEEDS_FIX\n\n"
        f"**Reason:** missing MISSION-named artifact(s): {reason_values}\n\n"
        f"**PR:** #{pr_number}\n"
        f"**Head SHA:** `{_short_sha(head_sha)}`\n"
        f"_run_id: {run_id}_\n\n"
        f"## Missing artifact details\n\n"
        f"{details}\n\n"
        f"{marker_for(head_sha)}\n"
    )


def _apply_labels(
    gh: ModuleType,
    repo: str,
    issue_number: int,
    verdict: Verdict,
    *,
    state: State | None,
    run_id: str,
) -> bool:
    """Add destination label first, then remove `factory:needs-review`.

    Issue `factory:needs-review` lives on the PR (label-on-PR), not on
    the linked issue, so we operate on `pr_number` via the same gh
    issue/edit endpoints. (`gh issue edit <N> --add-label` works for
    PRs because the underlying GitHub API treats them uniformly.)

    Returns True iff BOTH operations succeeded. False means the PR is in
    a label-inconsistent state (e.g. `factory:approved` + lingering
    `factory:needs-review`); idempotency-noop on the next tick blocks
    automatic recovery, so we surface this via the return value so the
    caller can stamp `label_inconsistent=True` on the result.

    Each successful gh op writes a paired ``label_transitions`` row
    attributed to the "validator" role + ``run_id``. ``state=None`` is
    tolerated for legacy tests; on that path the rows are silently
    skipped.
    """
    # Reject-invariant defense-in-depth: REJECT maps to NEEDS_FIX (never
    # `factory:rejected`) so the LABEL SEAM itself cannot terminally reject a
    # built PR even on a hypothetical path where the upstream
    # `_reject_to_needs_fix` downgrade was missed. On the live path the verdict
    # is already NEEDS_FIX before it reaches here (comment + result stay
    # consistent); this entry preserves the invariant regardless.
    # `factory:rejected` is triage-only.
    label_map = {
        "PASS": labels.APPROVED,
        "NEEDS_FIX": labels.NEEDS_FIX,
        "REJECT": labels.NEEDS_FIX,
    }
    destination = label_map[verdict.outcome]
    ok = True
    try:
        gh.add_label(repo, issue_number, destination)
        if state is not None:
            state.record_label_transition(
                issue_number,
                op="add",
                label=destination,
                role="validator",
                run_id=run_id,
            )
    except Exception as exc:  # noqa: BLE001
        ok = False
        logger.warning(
            "validator.add_label_failed",
            extra={
                "operation": "add",
                "label": destination,
                "pr": issue_number,
                "error": str(exc),
            },
        )
    try:
        gh.remove_label(repo, issue_number, labels.NEEDS_REVIEW)
        if state is not None:
            state.record_label_transition(
                issue_number,
                op="remove",
                label=labels.NEEDS_REVIEW,
                role="validator",
                run_id=run_id,
            )
    except Exception as exc:  # noqa: BLE001
        ok = False
        logger.warning(
            "validator.remove_needs_review_failed",
            extra={
                "operation": "remove",
                "label": labels.NEEDS_REVIEW,
                "pr": issue_number,
                "error": str(exc),
            },
        )
    return ok


def _apply_needs_human_label(
    gh: ModuleType,
    repo: str,
    issue_number: int,
    *,
    state: State | None,
    run_id: str,
) -> bool:
    """Add `factory:needs-human` and remove `factory:needs-review` for the
    NO_LINKED_ISSUE path (no critic verdict; manual triage required).

    Returns True iff both ops succeeded. ``state``+``run_id`` are
    plumbed through so each successful gh op writes a paired
    ``label_transitions`` row attributed to the "validator" role.
    """
    ok = True
    try:
        gh.add_label(repo, issue_number, labels.NEEDS_HUMAN)
        if state is not None:
            state.record_label_transition(
                issue_number,
                op="add",
                label=labels.NEEDS_HUMAN,
                role="validator",
                run_id=run_id,
            )
    except Exception as exc:  # noqa: BLE001
        ok = False
        logger.warning(
            "validator.add_label_failed",
            extra={
                "operation": "add",
                "label": labels.NEEDS_HUMAN,
                "pr": issue_number,
                "error": str(exc),
            },
        )
    try:
        gh.remove_label(repo, issue_number, labels.NEEDS_REVIEW)
        if state is not None:
            state.record_label_transition(
                issue_number,
                op="remove",
                label=labels.NEEDS_REVIEW,
                role="validator",
                run_id=run_id,
            )
    except Exception as exc:  # noqa: BLE001
        ok = False
        logger.warning(
            "validator.remove_needs_review_failed",
            extra={
                "operation": "remove",
                "label": labels.NEEDS_REVIEW,
                "pr": issue_number,
                "error": str(exc),
            },
        )
    return ok


# ----------------------------------------------------------------------
# Run-dir artifact persistence
# ----------------------------------------------------------------------


def _persist_run_artifacts(
    run_cwd: Path,
    prompt: str,
    gate_outputs: list[GateOutput],
) -> None:
    """Persist the rendered validator prompt + per-gate command log.

    Stdout/stderr are NOT written here -- they land in
    ``transcripts/validator.log`` via the RunDir handle (single source
    of truth per H1). The prompt + gate transcript stay as top-level
    convenience artifacts for postmortem review.
    """
    try:
        run_cwd.mkdir(parents=True, exist_ok=True)
        (run_cwd / "validator_prompt.txt").write_text(prompt, encoding="utf-8")
        gates_log = "\n\n".join(
            f"$ {g.command}\n[exit_code={g.exit_code}]\n--- stdout ---\n{g.stdout}\n"
            f"--- stderr ---\n{g.stderr}"
            for g in gate_outputs
        )
        (run_cwd / "validator_gates.txt").write_text(gates_log, encoding="utf-8")
    except OSError as exc:
        logger.warning("validator.run_dir_write_failed", extra={"error": str(exc)})


# ----------------------------------------------------------------------
# PR head-ref checkout
# ----------------------------------------------------------------------


def _checkout_pr_head(
    git: ModuleType,
    clone: Path,
    pr_number: int,
    *,
    subprocess_mod: ModuleType,
) -> None:
    """Fetch and check out the PR head ref into the fresh clone.

    Uses `git fetch origin pull/<N>/head:pr-head` then `git checkout
    pr-head`. We go through `subprocess_mod.run` directly because the
    `git` module's helpers don't cover this specific fetch-pull-ref
    invocation. KDD-13: shell=False, args list.
    """
    fetch_args = [
        "git",
        "-C",
        str(clone),
        "fetch",
        "origin",
        f"pull/{pr_number}/head:pr-head",
    ]
    fetch_res = subprocess_mod.run(  # noqa: PLW1510
        fetch_args,
        capture_output=True,
        text=True,
        shell=False,
        timeout=120,
    )
    if fetch_res.returncode != 0:
        raise git.GitError(fetch_args, fetch_res.returncode, fetch_res.stderr)
    checkout_args = ["git", "-C", str(clone), "checkout", "pr-head"]
    co_res = subprocess_mod.run(  # noqa: PLW1510
        checkout_args,
        capture_output=True,
        text=True,
        shell=False,
        timeout=60,
    )
    if co_res.returncode != 0:
        raise git.GitError(checkout_args, co_res.returncode, co_res.stderr)


# ----------------------------------------------------------------------
# Public entry point
# ----------------------------------------------------------------------


def run(
    config: Config,
    pr_number: int,
    run_id: str,
    *,
    gh: ModuleType | None = None,
    runner: ModuleType | None = None,
    git: ModuleType | None = None,
    subprocess_mod: ModuleType | None = None,
    cost_ledger: object | None = None,
    state: State | None = None,
    iteration_id: int | None = None,
) -> ValidatorResult:
    """Run the validator workflow on a single PR end-to-end.

    Dependency injection: production passes `None` and we resolve to
    the real modules; tests pass fakes/stubs to cover all branches.
    `cost_ledger` is the `CostLedger` instance the orchestrator passes
    so the per-tick usage gets persisted before either the
    SUBPROCESS_FAIL or VERDICT_POSTED exit can return.

    `state` is the SQLite handle used to bump
    ``role_attempts(linked_issue, 'validator')`` on subprocess-failure
    and parse-failure paths (H2 per-role DLQ feed for recovery sweep
    case 5). Keyed by the linked issue number, not the PR number, so
    it matches the case-3 (``fix_attempts``) and case-5
    label-on-issue semantics. When ``None``, the increment is skipped
    (legacy tests pass no state).
    """
    if not _RUN_ID_SAFE.match(run_id):
        raise ValueError(f"unsafe run_id (path traversal risk): {run_id!r}")

    gh_mod = gh or github_module
    runner_mod = runner or subprocess_runner
    git_mod = git or git_module
    sp_mod: ModuleType = subprocess_mod if subprocess_mod is not None else subprocess

    repo = config.target_repo
    run_cwd = config.runs_dir / run_id
    clone_dir = run_cwd / "clone"

    # H1: initialize the run-dir up front so meta.json + the prompts/
    # and transcripts/ subdirs exist before any subprocess can crash.
    # For the validator, the linked issue number is the PR number when we
    # don't yet have a resolved linked-issue (CI_PENDING_NOOP and
    # NO_LINKED_ISSUE return before that resolution).
    handle = run_dir_module.init(
        runs_dir=config.runs_dir,
        run_id=run_id,
        issue_number=pr_number,
        role="validator",
        iteration_id=iteration_id,
    )

    def _finalize_meta(
        exit_code: int | None = None,
        killed: bool = False,
        duration_s: float | None = None,
    ) -> None:
        try:
            handle.finalize(exit_code=exit_code, killed=killed, duration_s=duration_s)
        except OSError as exc:
            logger.warning("validator.run_dir_finalize_failed", extra={"error": str(exc)})

    # 1. Fetch PR metadata: head SHA, comments, diff, linked issue, labels.
    pr_view = _gh_pr_view(gh_mod, repo, pr_number)
    head_sha_raw = pr_view.get("headRefOid")
    head_sha = head_sha_raw if isinstance(head_sha_raw, str) else ""
    if not head_sha:
        _finalize_meta()
        return ValidatorResult(
            outcome="GATE_RUN_FAIL",
            verdict=None,
            pr_number=pr_number,
            run_id=run_id,
            head_sha="",
            reason="could not determine PR head SHA",
        )

    # 2. CI-pending gate.
    try:
        checks = gh_mod.get_pr_checks(repo, pr_number)
    except Exception as exc:  # noqa: BLE001
        logger.warning("validator.checks_fetch_failed", extra={"error": str(exc)})
        checks = []
    if _ci_is_pending(checks):
        logger.info(
            "validator.ci_pending_noop",
            extra={"pr": pr_number, "head_sha": _short_sha(head_sha)},
        )
        _finalize_meta()
        return ValidatorResult(
            outcome="CI_PENDING_NOOP",
            verdict=None,
            pr_number=pr_number,
            run_id=run_id,
            head_sha=head_sha,
            reason="CI is still in flight",
        )

    # 3. Idempotency on PR head SHA.
    comments = _get_pr_comments(gh_mod, repo, pr_number)
    if _already_has_verdict(comments, head_sha):
        logger.info(
            "validator.already_verdict_noop",
            extra={"pr": pr_number, "head_sha": _short_sha(head_sha)},
        )
        # Label-reconcile (livelock fix): a prior tick posted the verdict
        # comment but may have been interrupted before applying labels
        # (between _post_comment_safe and _apply_labels), leaving the PR
        # with a verdict comment yet still labeled factory:needs-review.
        # Without healing, every later tick short-circuits here and the PR
        # livelocks forever (repro: void_furnace_calc PR #188). Reconcile
        # the labels to the verdict already on record -- WITHOUT re-running
        # the critic or re-posting the comment (add/remove ops are
        # idempotent, so a correctly-labeled PR is a safe no-op).
        reconciled_outcome = _outcome_from_verdict_comment(comments, head_sha)
        if reconciled_outcome in ("PASS", "NEEDS_FIX", "REJECT"):
            reconcile_verdict = Verdict(
                outcome=reconciled_outcome,  # type: ignore[arg-type]
                reason="reconciled from existing verdict comment",
                raw_output="",
                role="validator",
                run_id=run_id,
            )
            _apply_labels(gh_mod, repo, pr_number, reconcile_verdict, state=state, run_id=run_id)
            logger.info(
                "validator.already_verdict_reconciled",
                extra={
                    "pr": pr_number,
                    "head_sha": _short_sha(head_sha),
                    "outcome": reconciled_outcome,
                },
            )
        elif reconciled_outcome == "NEEDS_HUMAN":
            # NEEDS_HUMAN has no _apply_labels label_map key (KeyError);
            # it routes through the dedicated needs-human helper.
            _apply_needs_human_label(gh_mod, repo, pr_number, state=state, run_id=run_id)
            logger.info(
                "validator.already_verdict_reconciled",
                extra={
                    "pr": pr_number,
                    "head_sha": _short_sha(head_sha),
                    "outcome": reconciled_outcome,
                },
            )
        else:
            # Unparseable / unknown verdict -> can't reconcile to a label.
            # Bump the validator role_attempts counter so recovery case5's
            # per-role DLQ cap (ROLE_ATTEMPT_CAP) can eventually fire and
            # break the livelock rather than tick forever. linked_issue is
            # not resolved yet at this branch, so resolve it here.
            _, reconcile_issue_number, _ = _resolve_linked_issue(gh_mod, repo, pr_view)
            logger.warning(
                "validator.already_verdict_unreconciled",
                extra={
                    "pr": pr_number,
                    "head_sha": _short_sha(head_sha),
                    "outcome": reconciled_outcome,
                    "linked_issue": reconcile_issue_number,
                },
            )
            _bump_role_attempts(state, reconcile_issue_number, "validator")
        _finalize_meta()
        return ValidatorResult(
            outcome="ALREADY_VERDICT_NOOP",
            verdict=None,
            pr_number=pr_number,
            run_id=run_id,
            head_sha=head_sha,
            reason=f"verdict already posted for head SHA {_short_sha(head_sha)}",
        )

    # Linked-issue lookup: validator labels are applied to the PR (issue
    # number IS the PR number for label endpoints under gh's model).
    pr_label_target = pr_number

    # 3b. Holdout invariant (KDD-2): the critic must see the SPEC, never
    # a coder artifact. If we can't resolve a linked-issue body, refuse
    # to construct the critic prompt at all -- substituting the PR body
    # would break the structural guarantee. Route to NO_LINKED_ISSUE.
    #
    # The resolved issue NUMBER is captured here too so the H2 per-role
    # DLQ counter (role_attempts) can key off the linked issue rather
    # than the PR. NO_LINKED_ISSUE path returns before any DLQ bump --
    # that branch is already manually escalated to factory:needs-human.
    issue_body, linked_issue_number, issue_title = _resolve_linked_issue(gh_mod, repo, pr_view)
    if issue_body is None:
        _finalize_meta()
        return _no_linked_issue_fail(
            gh_mod, repo, pr_label_target, head_sha, pr_number, run_id, state=state
        )

    # 4. Fresh clone + check out PR head.
    try:
        run_cwd.mkdir(parents=True, exist_ok=True)
        git_mod.clone_repo(repo, clone_dir)
    except Exception as exc:  # noqa: BLE001
        logger.warning("validator.clone_failed", extra={"error": str(exc)})
        _finalize_meta()
        return _gate_run_fail(
            gh_mod,
            repo,
            pr_label_target,
            head_sha,
            pr_number,
            run_id,
            f"clone failed: {exc}",
            state=state,
        )

    try:
        _checkout_pr_head(git_mod, clone_dir, pr_number, subprocess_mod=sp_mod)
    except Exception as exc:  # noqa: BLE001
        logger.warning("validator.checkout_failed", extra={"error": str(exc)})
        _finalize_meta()
        return _gate_run_fail(
            gh_mod,
            repo,
            pr_label_target,
            head_sha,
            pr_number,
            run_id,
            f"checkout failed: {exc}",
            state=state,
        )

    # 5. Read CLAUDE.md from the clone, parse the 6 gate commands.
    try:
        claude_md = (clone_dir / "CLAUDE.md").read_text(encoding="utf-8")
    except OSError as exc:
        logger.warning("validator.claude_md_missing", extra={"error": str(exc)})
        _finalize_meta()
        return _gate_run_fail(
            gh_mod,
            repo,
            pr_label_target,
            head_sha,
            pr_number,
            run_id,
            f"CLAUDE.md missing in clone: {exc}",
            state=state,
        )

    gates = parse_gate_commands(claude_md)
    if not gates:
        _finalize_meta()
        return _gate_run_fail(
            gh_mod,
            repo,
            pr_label_target,
            head_sha,
            pr_number,
            run_id,
            "no gate commands parsed from CLAUDE.md `## Gate commands` section",
            state=state,
        )

    # Phase 1.6 P1 pre-flight: MISSION-named artifact check.
    #
    # Runs immediately AFTER governance read (CLAUDE.md above + MISSION.md
    # below) and BEFORE the gate-execution loop / runner_mod.run_role
    # subprocess. If MISSION names an artifact (e.g. "a dedicated test"
    # whose path is named in CLAUDE.md) and the PR head contains
    # neither the artifact in the diff nor in the pre-existing tree,
    # route to NEEDS_FIX without ever invoking the critic.
    #
    # Holdout-safe (KDD-2): the pre-flight runs OUTSIDE the critic
    # prompt. Nothing it computes is fed to ``holdout.build_critic_prompt``
    # below; the holdout's six keyword-only params are untouched.
    #
    # Fail-open philosophy: if MISSION.md is missing, ``tree_files``
    # fails, or ``merge_base``/``diff_name_only`` fails, we LOG and
    # SKIP the pre-flight (continue to gates + critic). The pre-flight
    # is a deterministic backstop, not a gate -- a target without
    # MISSION still validates via the critic.
    skip_preflight_reason: str | None = None
    try:
        mission_md = (clone_dir / "MISSION.md").read_text(encoding="utf-8")
    except OSError as exc:
        logger.warning("validator.mission_md_missing", extra={"error": str(exc)})
        skip_preflight_reason = "mission_md_missing"
        mission_md = ""
    if skip_preflight_reason is None:
        try:
            tree_paths = git_mod.tree_files(clone_dir)
        except git_mod.GitError as exc:
            logger.warning("validator.tree_files_failed", extra={"error": str(exc)})
            skip_preflight_reason = "tree_files_failed"
            tree_paths = []
    else:
        tree_paths = []
    if skip_preflight_reason is None:
        try:
            base_sha = git_mod.merge_base(clone_dir, "origin/master", "HEAD")
            diff_paths = git_mod.diff_name_only(clone_dir, base_sha)
        except git_mod.GitError as exc:
            logger.warning("validator.preflight_diff_failed", extra={"error": str(exc)})
            skip_preflight_reason = "preflight_diff_failed"
            diff_paths = []
    else:
        diff_paths = []
    if skip_preflight_reason is None:
        artifacts = mission_artifacts.parse_named_artifacts(mission_md, claude_md)
        # #152 fix: scope the required-artifact set to the HI(s) the
        # linked ISSUE (the spec) declares it targets. Without scoping,
        # EVERY MISSION artifact is demanded on EVERY PR -- so an HI-2
        # test-only task false-rejects for missing HI-3's
        # `st.session_state`, loops the coder, and escalates to
        # needs-human. The issue title + body are author-written spec
        # text (NOT coder artifacts), so using them for SCOPE is
        # holdout-safe: only `issue_body` ever feeds the critic prompt
        # below. `issue_body` is non-None here (checked at step 3b).
        scope_text = f"{issue_title or ''}\n{issue_body}"
        cited = mission_artifacts.cited_his(scope_text)
        scoped = mission_artifacts.scope_to_cited_his(artifacts, cited)
        missing = mission_artifacts.find_missing(scoped, diff_paths, tree_paths)
        if missing:
            _finalize_meta()
            return _missing_named_artifacts_fail(
                gh_mod,
                repo,
                pr_label_target,
                head_sha,
                pr_number,
                run_id,
                missing,
                state,
                linked_issue_number,
            )

    # 6. Run all gates (continue on failure -- critic needs full picture).
    # Each gate's exit code lands in exit_codes.json via the RunDir
    # contract; the validator's own subprocess call later adds a
    # "validator" key. cost.py owns cost.json; this writer never touches it.
    gate_outputs: list[GateOutput] = []
    for cmd in gates:
        gate_outputs.append(_run_gate(cmd, clone_dir, subprocess_mod=sp_mod))
    # Persist per-gate exit codes (one key per gate command string).
    try:
        handle.update_exit_codes({g.command: g.exit_code for g in gate_outputs})
    except OSError as exc:
        logger.warning("validator.run_dir_exit_codes_write_failed", extra={"error": str(exc)})

    pytest_output = _find_output(gate_outputs, "pytest")
    ui_smoke_output = _find_output(gate_outputs, "ui-smoke")

    # 7. Build the holdout prompt + invoke the critic. `issue_body` was
    # resolved up-front (step 3b) so we know we have a real spec.
    try:
        diff = gh_mod.get_pr_diff(repo, pr_number)
    except Exception as exc:  # noqa: BLE001
        logger.warning("validator.diff_fetch_failed", extra={"error": str(exc)})
        diff = f"(diff fetch failed: {exc})"
    ci_status = _ci_status_to_text(checks)

    prompt = holdout.build_critic_prompt(
        issue_body=issue_body,
        diff=diff,
        pytest_output=pytest_output,
        ui_smoke_output=ui_smoke_output,
        ci_status=ci_status,
        gates=list(gates),
    )

    # H1: persist the prompt under prompts/validator.txt BEFORE the
    # subprocess invocation so we have it durably even if claude crashes.
    try:
        handle.write_prompt("validator", prompt)
    except OSError as exc:
        logger.warning("validator.run_dir_prompt_write_failed", extra={"error": str(exc)})

    # Phase M Step M0: route through ModelClient. KDD-2 holdout
    # invariant unaffected -- ``prompt`` was constructed above via the
    # constitutionally-frozen ``build_prompt`` path; this just changes
    # how the subprocess is dispatched.
    #
    # Phase M Step M4: dual-critic dispatch. The primary slot runs
    # always; the adversarial slot runs ONLY when primary returned PASS
    # (short-circuit on non-PASS to save the DeepSeek round-trip cost on
    # PRs primary already rejected). Both invocations receive the SAME
    # ``prompt`` arg -- byte-identical input is the KDD-2 dispatch-seam
    # regression guard. Model identity is the ONLY variable that changes
    # between the two calls.
    #
    # Phase OSS Step 12.5 (M5 wiring): resolve both slots from the active
    # harness ``models.toml`` (``harness checkout v3`` routes both to open
    # ollama models) instead of hardcoding; the constants are the
    # CURRENT=v1 / fallback defaults (primary anthropic_cli, adversarial
    # deepseek).
    #
    # Iter-2 H1: see triage.py for the rationale -- ``runner_module``
    # was removed from the Protocol; tests that inject ``runner=`` get
    # threaded through by temporarily rebinding the module-level
    # ``anthropic_cli._default_runner`` for the duration of the call.
    # Resolve both critic slots, honoring a UNIFIED ``validator`` slot as
    # single-critic mode (``adversarial_assignment is None``). v0 ships the
    # unified slot and is the documented all-Claude DeepSeek-outage rollback;
    # resolving the split slots directly (the pre-fix M5 wiring) silently
    # missed it and ran the adversarial critic on the deepseek fallback
    # constant. See ``harness.resolve_validator_slots``.
    primary_assignment, adversarial_assignment = harness.resolve_validator_slots(
        _VALIDATOR_PRIMARY_ASSIGNMENT, _VALIDATOR_ADVERSARIAL_ASSIGNMENT
    )
    primary_client = get_client(primary_assignment)
    _saved_runner = _anthropic_cli._default_runner
    if runner is not None:
        _anthropic_cli._default_runner = runner_mod
    try:
        primary_result = primary_client.invoke(
            "validator_primary",
            prompt,
            assignment=primary_assignment,
            cwd=clone_dir,
            timeout_s=VALIDATOR_TIMEOUT_S,
            run_dir=handle,
            claude_bin=config.claude_bin,
        )
    finally:
        _anthropic_cli._default_runner = _saved_runner

    # Cost-record primary BEFORE the success/failure branch so we never
    # lose the row to a downstream short-circuit.
    if cost_ledger is not None and primary_result.token_usage is not None:
        try:
            cost_ledger.record(  # type: ignore[attr-defined]
                role="validator_primary",
                run_id=run_id,
                usage=primary_result.token_usage,
                iteration_id=iteration_id,
                provider=primary_assignment.provider,
                model_id=primary_assignment.model_id,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("validator.cost_record_failed", extra={"error": str(exc)})

    # Adversarial dispatch decision tree:
    #   (a) primary subprocess failed (exit!=0 / killed) -> skip adversarial,
    #       fall through to the existing SUBPROCESS_FAIL handler with
    #       ``result = primary_result``.
    #   (b) primary parsed PASS AND dual-critic enabled -> invoke
    #       adversarial with the SAME prompt. Adversarial NEEDS_FIX /
    #       REJECT blocks merge; adversarial PASS lets primary's PASS
    #       stand.
    #   (c) primary parsed non-PASS -> skip adversarial (short-circuit;
    #       primary already blocking the merge, no point spending the
    #       second-model call).
    result = primary_result
    result_provider = primary_assignment.provider
    adversarial_result: RoleResult | None = None
    adversarial_advisory: Verdict | None = None
    primary_verdict_outcome: str | None = None
    if primary_result.exit_code == 0 and not primary_result.killed:
        primary_verdict_outcome = parse_verdict(primary_result.stdout, run_id).outcome
        if (
            primary_verdict_outcome == "PASS"
            and adversarial_assignment is not None
            and _should_run_adversarial(adversarial_assignment)
        ):
            adversarial_client = get_client(adversarial_assignment)
            _saved_runner = _anthropic_cli._default_runner
            if runner is not None:
                _anthropic_cli._default_runner = runner_mod
            try:
                adversarial_result = adversarial_client.invoke(
                    "validator_adversarial",
                    prompt,
                    assignment=adversarial_assignment,
                    cwd=clone_dir,
                    timeout_s=VALIDATOR_TIMEOUT_S,
                    run_dir=handle,
                    claude_bin=config.claude_bin,
                )
            finally:
                _anthropic_cli._default_runner = _saved_runner

            if cost_ledger is not None and adversarial_result.token_usage is not None:
                try:
                    cost_ledger.record(  # type: ignore[attr-defined]
                        role="validator_adversarial",
                        run_id=run_id,
                        usage=adversarial_result.token_usage,
                        iteration_id=iteration_id,
                        provider=adversarial_assignment.provider,
                        model_id=adversarial_assignment.model_id,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "validator.cost_record_failed_adversarial",
                        extra={"error": str(exc)},
                    )

            # Adversarial-blocks-merge rule: if adversarial parses non-PASS,
            # its verdict normally OVERRIDES primary's PASS. T6 exception: when
            # the adversarial ran on an OPEN provider AND all gates passed, a
            # lone non-PASS is downgraded to advisory (see
            # _adversarial_override_suppressed) -- it does not override primary's
            # PASS. The subprocess-fail case is covered symmetrically: a failed
            # adversarial call falls back to primary's PASS (no infra flake on a
            # second model blocks a real PASS PR).
            if adversarial_result.exit_code == 0 and not adversarial_result.killed:
                adv_verdict = parse_verdict(adversarial_result.stdout, run_id)
                if adv_verdict.outcome != "PASS":
                    if _adversarial_override_suppressed(adversarial_assignment, gate_outputs):
                        adversarial_advisory = adv_verdict
                        logger.info(
                            "validator.adversarial_advisory_open",
                            extra={
                                "run_id": run_id,
                                "provider": adversarial_assignment.provider,
                                "model_id": adversarial_assignment.model_id,
                                "adversarial_outcome": adv_verdict.outcome,
                                "adversarial_reason": adv_verdict.reason,
                            },
                        )
                    else:
                        result = adversarial_result
                        result_provider = adversarial_assignment.provider

    _persist_run_artifacts(run_cwd, prompt, gate_outputs)

    if result.exit_code != 0 or result.killed:
        # Subprocess failure -- post a NEEDS_FIX comment so the loop
        # progresses (next tick may pick up the resulting fix-pr action).
        verdict = Verdict(
            outcome="NEEDS_FIX",
            reason=(
                f"validator subprocess failed (exit={result.exit_code}"
                + (", killed" if result.killed else "")
                + ")"
            ),
            raw_output=result.stdout,
            role="validator",
            run_id=run_id,
        )
        # H2: feed per-role DLQ. Bump role_attempts BEFORE comment/label
        # so the counter exists even if downstream gh calls raise.
        _bump_role_attempts(state, linked_issue_number, "validator")
        _post_comment_safe(
            gh_mod,
            repo,
            pr_label_target,
            _format_comment(verdict, head_sha, pr_number, gate_outputs=gate_outputs),
        )
        sf_label_ok = _apply_labels(
            gh_mod, repo, pr_label_target, verdict, state=state, run_id=run_id
        )
        _finalize_meta(
            exit_code=result.exit_code, killed=result.killed, duration_s=result.duration_s
        )
        return ValidatorResult(
            outcome="SUBPROCESS_FAIL",
            verdict=verdict,
            pr_number=pr_number,
            run_id=run_id,
            head_sha=head_sha,
            reason=verdict.reason,
            label_inconsistent=not sf_label_ok,
        )

    # 8. Parse + post + label.
    verdict = parse_verdict(result.stdout, run_id)
    # Spike Step 1 gate-red guard: a quality gate that exited non-zero is
    # objective ground truth -- the LLM PASS cannot override it. Evaluated
    # BEFORE the verdict is trusted; only ever makes the verdict more
    # conservative. Logs when it actually flips a PASS so the over-pass
    # hole is observable in the journal.
    pre_guard_outcome = verdict.outcome
    verdict = _gate_red_override(verdict, gate_outputs, run_id)
    if verdict.outcome != pre_guard_outcome:
        logger.warning(
            "validator.gate_red_overrides_pass",
            extra={
                "run_id": run_id,
                "pr": pr_number,
                "failed_gates": [g.command for g in gate_outputs if g.exit_code != 0],
            },
        )
    # C refute pass (the SOLE open-critic false-reject guard). For any non-PASS
    # from a lone OPEN critic on a gate-green PR, run a SECOND coder-30b pass that
    # FACT-CHECKS the claimed defect against the diff + passing gates. A confident
    # BOGUS drops the verdict; REAL / ambiguous / parse-fail / subprocess-fail keeps
    # it. This REPLACES an earlier deterministic "A'" regex downgrade that the PR
    # #240 pre-merge audit showed could auto-merge a genuine governance/design/
    # uncovered-behaviour REJECT whenever its reason merely named a test + a failure
    # verb (green gates do NOT disprove an uncovered/semantic claim). Every downgrade
    # now goes through the fact-check. Holdout preserved: the refute prompt takes
    # only the six held-out inputs + the first critic's own reason (a critic
    # artifact, never a coder artifact).
    #
    # Phase CV Step 3: the precondition is WIDENED. The refute pass runs when
    # gates are ALL green (unchanged) OR the critic's reason CONTRADICTS a green
    # gate (``_reason_contradicts_green_gate`` -- e.g. claims a test is failing
    # while the pytest gate is green), even if an UNRELATED gate is red. The
    # contradiction ONLY decides whether to INVOKE the fact-check; the refute
    # model remains the sole decider (PR #240 lesson -- no mechanical downgrade).
    # When the contradiction path fires with a gate still red and refute returns
    # BOGUS, the gate-red override is RE-APPLIED below so a still-red gate
    # re-forces NEEDS_FIX with the REAL reason (no bad merge).
    if (
        verdict.outcome in ("NEEDS_FIX", "REJECT")
        and result_provider in _OPEN_PROVIDERS
        and gate_outputs
        and (
            all(g.exit_code == 0 for g in gate_outputs)
            or _reason_contradicts_green_gate(verdict.reason, gate_outputs)
        )
    ):
        refute_prompt = holdout.build_refute_prompt(
            issue_body=issue_body,
            diff=diff,
            pytest_output=pytest_output,
            ui_smoke_output=ui_smoke_output,
            ci_status=ci_status,
            gates=list(gates),
            claimed_reason=verdict.reason,
        )
        _saved_runner = _anthropic_cli._default_runner
        if runner is not None:
            _anthropic_cli._default_runner = runner_mod
        try:
            refute_result = primary_client.invoke(
                "validator_refute",
                refute_prompt,
                assignment=primary_assignment,
                cwd=clone_dir,
                timeout_s=VALIDATOR_TIMEOUT_S,
                run_dir=handle,
                claude_bin=config.claude_bin,
            )
        finally:
            _anthropic_cli._default_runner = _saved_runner
        if cost_ledger is not None and refute_result.token_usage is not None:
            try:
                cost_ledger.record(  # type: ignore[attr-defined]
                    role="validator_refute",
                    run_id=run_id,
                    usage=refute_result.token_usage,
                    iteration_id=iteration_id,
                    provider=primary_assignment.provider,
                    model_id=primary_assignment.model_id,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("validator.cost_record_failed_refute", extra={"error": str(exc)})
        if (
            refute_result.exit_code == 0
            and not refute_result.killed
            and _refute_says_bogus(refute_result.stdout)
        ):
            logger.warning(
                "validator.refute_downgrade",
                extra={
                    "run_id": run_id,
                    "pr": pr_number,
                    "provider": result_provider,
                    "original_outcome": verdict.outcome,
                    "original_reason": verdict.reason,
                },
            )
            verdict = Verdict(
                outcome="PASS",
                reason=(
                    "LLM non-PASS downgraded (C: refute pass). A second "
                    f"{result_provider} pass fact-checked the claim against the diff "
                    "and passing gates and returned BOGUS. Original critic reason: "
                    f"{verdict.reason}"
                ),
                raw_output=verdict.raw_output,
                role="validator",
                run_id=run_id,
            )
    # Red-gate end-state guard (Phase CV Step 3): the widened refute
    # precondition above can now run the fact-check with an UNRELATED gate still
    # RED (the contradiction path -- the critic claimed a green gate was
    # failing). If refute returned BOGUS the verdict is now PASS, but a red gate
    # means the PR is NOT mergeable (auto_merge trusts this verdict and would
    # merge blind on a target with no GitHub CI). Re-apply the deterministic
    # gate-red override so a still-red gate re-forces NEEDS_FIX with the REAL
    # red-gate reason (surfaced to the coder via Step 2's gate evidence), never
    # the hallucinated claim and never a bad merge. No-op on the all-green refute
    # path (PASS + zero red gates) and on any surviving non-PASS verdict.
    post_refute_outcome = verdict.outcome
    verdict = _gate_red_override(verdict, gate_outputs, run_id)
    if verdict.outcome != post_refute_outcome:
        logger.warning(
            "validator.refute_downgrade_regated",
            extra={
                "run_id": run_id,
                "pr": pr_number,
                "failed_gates": [g.command for g in gate_outputs if g.exit_code != 0],
            },
        )
    # Reject-invariant (settled 2026-07-02): a model REJECT on a BUILT PR is
    # downgraded to NEEDS_FIX so the fix-pr loop continues (and escalates to
    # needs-human after the coder fix-budget cap). factory:rejected is
    # triage-only -- the validator never terminally rejects. Runs AFTER the C
    # refute pass so a gate-green false-REJECT still gets fact-checked (and may
    # drop to PASS); only a surviving REJECT is downgraded here. Covers BOTH
    # critics -- an adversarial override already funneled into this ``verdict``
    # via the single re-parse of ``result.stdout``. The gates-RED PR #181 case
    # (refute correctly does NOT fire on red gates) lands here as NEEDS_FIX.
    if verdict.outcome == "REJECT":
        logger.info(
            "validator.reject_downgraded",
            extra={"run_id": run_id, "pr": pr_number, "model_reason": verdict.reason},
        )
        verdict = _reject_to_needs_fix(verdict, run_id)
    # H2: feed per-role DLQ on parse-failure path -- the canonical
    # "could not parse validator output" reason is set by parse_verdict
    # exactly on the failure paths (KDD-6 reject-bias). A real
    # NEEDS_FIX with a model-provided reason does NOT bump.
    if verdict.reason == "could not parse validator output":
        _bump_role_attempts(state, linked_issue_number, "validator")
    _post_comment_safe(
        gh_mod,
        repo,
        pr_label_target,
        _format_comment(
            verdict,
            head_sha,
            pr_number,
            adversarial_advisory=adversarial_advisory,
            gate_outputs=gate_outputs,
        ),
    )
    label_ok = _apply_labels(gh_mod, repo, pr_label_target, verdict, state=state, run_id=run_id)

    _finalize_meta(exit_code=result.exit_code, killed=result.killed, duration_s=result.duration_s)
    return ValidatorResult(
        outcome="VERDICT_POSTED",
        verdict=verdict,
        pr_number=pr_number,
        run_id=run_id,
        head_sha=head_sha,
        reason=f"verdict {verdict.outcome} posted for head {_short_sha(head_sha)}",
        label_inconsistent=not label_ok,
    )


def _bump_role_attempts(
    state: State | None,
    issue_number: int | None,
    role: str,
) -> None:
    """Idempotent, no-op-safe wrapper around ``state.increment_role_attempts``.

    Skips silently when ``state`` is None (test paths that don't inject
    a State) or when the linked issue number couldn't be resolved
    (only reachable on the SUBPROCESS_FAIL path AFTER linked-issue
    resolution succeeded -- by construction the value should always be
    set here, but we defend against future refactors).
    """
    if state is None or issue_number is None:
        return
    try:
        state.increment_role_attempts(issue_number, role)
    except Exception as exc:  # noqa: BLE001 -- DLQ bookkeeping must not block the verdict
        logger.warning(
            "validator.role_attempts_increment_failed",
            extra={"issue": issue_number, "role": role, "error": str(exc)},
        )


# ----------------------------------------------------------------------
# gh helpers (thin -- centralized so the test stubs are uniform)
# ----------------------------------------------------------------------


def _gh_pr_view(gh: ModuleType, repo: str, pr_number: int) -> dict[str, Any]:
    """Get PR metadata. Uses `gh.get_pr_view` if available, falls back to
    `_gh_json` ad-hoc invocation otherwise (production wrapper has both).
    """
    fn = getattr(gh, "get_pr_view", None)
    if callable(fn):
        out = fn(repo, pr_number)
        if isinstance(out, dict):
            return out
    # Fallback: directly use `_gh_json` if exposed.
    gh_json = getattr(gh, "_gh_json", None)
    if callable(gh_json):
        out = gh_json(
            [
                "pr",
                "view",
                str(pr_number),
                "--repo",
                repo,
                "--json",
                "number,headRefOid,headRefName,body,title,closingIssuesReferences,labels",
            ]
        )
        if isinstance(out, dict):
            return out
    return {}


def _get_pr_comments(gh: ModuleType, repo: str, pr_number: int) -> list[dict[str, Any]]:
    """Fetch comments on the PR. Uses `gh.get_pr_comments` if available,
    falls back to `_gh_json` ad-hoc invocation."""
    fn = getattr(gh, "get_pr_comments", None)
    if callable(fn):
        out = fn(repo, pr_number)
        if isinstance(out, list):
            return [c for c in out if isinstance(c, dict)]
    gh_json = getattr(gh, "_gh_json", None)
    if callable(gh_json):
        out = gh_json(["pr", "view", str(pr_number), "--repo", repo, "--json", "comments"])
        if isinstance(out, dict):
            comments = out.get("comments")
            if isinstance(comments, list):
                return [c for c in comments if isinstance(c, dict)]
    return []


def _resolve_linked_issue(
    gh: ModuleType,
    repo: str,
    pr_view: dict[str, Any],
) -> tuple[str | None, int | None, str | None]:
    """Resolve the linked-issue ``(body, number, title)`` from the PR view.

    PRs reference issues via ``closingIssuesReferences``; we pick the
    first parseable reference and fetch its body. The ``title`` is
    returned alongside so the caller can use the full spec text (title +
    body) when scoping the MISSION-artifact pre-flight to the HI(s) the
    issue declares -- the title routinely carries the ``(HI-N)`` tag.
    Only ``body`` ever feeds ``holdout.build_critic_prompt``; the title
    is used for SCOPE classification only, so this stays holdout-safe.

    Returns ``(None, None, None)`` when:
      - ``closingIssuesReferences`` is absent / empty / not a list
      - No reference has an integer ``number``
      - Every ``gh.get_issue`` lookup raised
      - The fetched issue has no string ``body``

    NOTE: We never fall back to ``pr_view["body"]``. The PR description
    is a coder artifact; substituting it would silently violate the
    holdout invariant (KDD-2). The caller MUST treat ``None`` as "no
    spec available" and route to the NO_LINKED_ISSUE failure path --
    the critic does not run.

    The returned issue number powers H2 per-role DLQ tracking: the
    ``role_attempts`` table is keyed by the linked issue, not the PR,
    because that matches the case-3 (``fix_attempts``) and case-5
    label-on-issue semantics.
    """
    refs = pr_view.get("closingIssuesReferences") or []
    if not isinstance(refs, list):
        return (None, None, None)
    for ref in refs:
        if not isinstance(ref, dict):
            continue
        num = ref.get("number")
        if not isinstance(num, int):
            continue
        try:
            issue = gh.get_issue(repo, num)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "validator.linked_issue_fetch_failed",
                extra={"issue": num, "error": str(exc)},
            )
            continue
        body = issue.get("body")
        if isinstance(body, str):
            title = issue.get("title")
            return (body, num, title if isinstance(title, str) else None)
    return (None, None, None)


def _ci_status_to_text(checks: list[dict[str, Any]]) -> str:
    """Render the gh-fetched checks list into a deterministic text block.

    The critic reads this verbatim; we keep it simple and stable:
    one line per check.
    """
    if not checks:
        return "(no checks reported)"
    lines = []
    for c in checks:
        name = c.get("name", "?")
        status = c.get("status", "?")
        conclusion = c.get("conclusion", "?")
        lines.append(f"{name}: status={status} conclusion={conclusion}")
    return "\n".join(lines)


def _post_comment_safe(gh: ModuleType, repo: str, pr_number: int, body: str) -> None:
    try:
        gh.comment(repo, pr_number, body)
    except Exception as exc:  # noqa: BLE001
        logger.warning("validator.comment_failed", extra={"pr": pr_number, "error": str(exc)})


def _gate_run_fail(
    gh: ModuleType,
    repo: str,
    pr_label_target: int,
    head_sha: str,
    pr_number: int,
    run_id: str,
    reason: str,
    *,
    state: State | None,
) -> ValidatorResult:
    """Common GATE_RUN_FAIL exit: post a NEEDS_FIX comment, set labels, return."""
    body = _format_gate_fail_comment(reason, head_sha, pr_number, run_id)
    _post_comment_safe(gh, repo, pr_label_target, body)
    verdict = Verdict(
        outcome="NEEDS_FIX",
        reason=reason,
        raw_output="",
        role="validator",
        run_id=run_id,
    )
    label_ok = _apply_labels(gh, repo, pr_label_target, verdict, state=state, run_id=run_id)
    return ValidatorResult(
        outcome="GATE_RUN_FAIL",
        verdict=verdict,
        pr_number=pr_number,
        run_id=run_id,
        head_sha=head_sha,
        reason=reason,
        label_inconsistent=not label_ok,
    )


def _no_linked_issue_fail(
    gh: ModuleType,
    repo: str,
    pr_label_target: int,
    head_sha: str,
    pr_number: int,
    run_id: str,
    *,
    state: State | None,
) -> ValidatorResult:
    """NO_LINKED_ISSUE exit: holdout invariant forbids PR-body fallback.

    Posts a Dark Factory marker comment (idempotency on head SHA still
    works), labels the PR `factory:needs-human`, and returns without
    invoking the critic. The critic prompt is NEVER constructed on this
    path -- that is the whole point.
    """
    body = _format_no_linked_issue_comment(head_sha, pr_number, run_id)
    _post_comment_safe(gh, repo, pr_label_target, body)
    label_ok = _apply_needs_human_label(gh, repo, pr_label_target, state=state, run_id=run_id)
    reason = (
        "no linked issue found -- validator refuses to substitute PR body "
        "for spec; manual triage required"
    )
    logger.warning(
        "validator.no_linked_issue",
        extra={"pr": pr_number, "head_sha": _short_sha(head_sha)},
    )
    return ValidatorResult(
        outcome="NO_LINKED_ISSUE",
        verdict=None,
        pr_number=pr_number,
        run_id=run_id,
        head_sha=head_sha,
        reason=reason,
        label_inconsistent=not label_ok,
    )


def _missing_named_artifacts_fail(
    gh: ModuleType,
    repo: str,
    pr_label_target: int,
    head_sha: str,
    pr_number: int,
    run_id: str,
    missing: tuple[NamedArtifact, ...],
    state: State | None,
    linked_issue_number: int | None,
) -> ValidatorResult:
    """MISSING_NAMED_ARTIFACT exit: Phase 1.6 P1 pre-flight rejection.

    MISSION names a required artifact (e.g. "a dedicated test"); the
    PR diff and pre-existing tree both lack it. Routes to NEEDS_FIX
    per Phase 1.6 D1: the coder gets one more attempt under the
    existing ``fix_attempts`` budget (cap=2, escalates to
    ``factory:needs-human`` on second failure). REJECT is reserved for
    verdicts the critic deliberately produces, not for deterministic
    validator pre-flights.

    Crucially: the critic is NEVER invoked on this path. Returning
    before the gate loop AND before ``runner_mod.run_role("validator",
    ...)`` keeps the holdout invariant intact (no new critic input) AND
    saves substrate time (no ``uv sync`` + pytest + ui-smoke + 10-min
    critic subprocess on a path that's deterministically rejected).
    """
    reason_values = ", ".join(a.value for a in missing)
    reason = f"missing MISSION-named artifact(s): {reason_values}"
    verdict = Verdict(
        outcome="NEEDS_FIX",
        reason=reason,
        raw_output="",
        role="validator",
        run_id=run_id,
    )
    # H2 per-role DLQ: bump role_attempts BEFORE comment/label so the
    # counter exists even if downstream gh calls raise. Matches the
    # parse-failure-path behavior; recovery sweep case 5 escalates
    # after 2 misses.
    _bump_role_attempts(state, linked_issue_number, "validator")
    body = _format_missing_artifacts_comment(missing, head_sha, pr_number, run_id)
    _post_comment_safe(gh, repo, pr_label_target, body)
    label_ok = _apply_labels(gh, repo, pr_label_target, verdict, state=state, run_id=run_id)
    logger.info(
        "validator.missing_named_artifact",
        extra={
            "pr": pr_number,
            "head_sha": _short_sha(head_sha),
            "missing": [a.value for a in missing],
        },
    )
    return ValidatorResult(
        outcome="MISSING_NAMED_ARTIFACT",
        verdict=verdict,
        pr_number=pr_number,
        run_id=run_id,
        head_sha=head_sha,
        reason=reason,
        label_inconsistent=not label_ok,
    )
