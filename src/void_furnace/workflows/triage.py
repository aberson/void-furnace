"""Triage workflow.

Reads a single `factory:triaging` issue from the target repo, builds a triage
prompt that wraps the issue body in `<untrusted_user_content>` delimiters,
invokes the `claude` subprocess via `subprocess_runner.run_role` with a
3-minute cap, parses stdout into a `TriageVerdict`, posts a structured comment
to the issue, and updates labels per the state machine:

    factory:triaging -> factory:accepted | factory:rejected | factory:needs-human

Reject-bias (KDD-6): on parse failure, fall back to NEEDS_CLARIFICATION rather
than guessing the model's intent. The first `VERDICT:` line wins -- by prompt
construction this is the model's actual answer, not anything that may have
been injected inside the `<untrusted_user_content>` wrapper.

Security boundary: the wrapper string is hard-coded. V1 known limitation -- an
issue body that itself contains a literal `</untrusted_user_content>` tag
could "escape" the wrapper. The reject-bias parser still defaults to
NEEDS_CLARIFICATION on garbled output, so the worst-case is human triage, not
silent acceptance. V2 may switch to a uniquely-tagged delimiter.
"""

from __future__ import annotations

import logging
import re
from types import ModuleType
from typing import Literal

from void_furnace import github as github_module
from void_furnace import harness, labels, subprocess_runner
from void_furnace import run_dir as run_dir_module
from void_furnace.config import Config
from void_furnace.models import RoleAssignment, get_client
from void_furnace.models import anthropic_cli as _anthropic_cli
from void_furnace.policy import PR_SIZE_CAP_LINES
from void_furnace.state import State
from void_furnace.types import TriageVerdict

# Phase OSS Step 12.5 (M5 model-routing wiring): this is now the
# FALLBACK for ``harness.resolve_assignment("triage", ...)``. The live
# tick reads the active harness's ``models.toml`` row for triage; this
# constant is returned when CURRENT=v1 (byte-identical -- v1 pins the
# same anthropic_cli/claude-sonnet-4-6), when a ``models.toml`` omits the
# triage slot, or on the R8 catastrophe path. ``harness checkout v3``
# routes triage to its open model instead.
_TRIAGE_ASSIGNMENT = RoleAssignment(
    provider="anthropic_cli", model_id="claude-sonnet-4-6", params={}
)

TriageDecision = Literal["ACCEPT", "REJECT", "NEEDS_CLARIFICATION"]

logger = logging.getLogger(__name__)


# Hard-coded security boundary (see module docstring).
WRAPPER_OPEN = "<untrusted_user_content>"
WRAPPER_CLOSE = "</untrusted_user_content>"

TRIAGE_TIMEOUT_S = 180

_VERDICT_LINE_RE = re.compile(r"^\s*VERDICT\s*:\s*(\S+)\s*$", re.IGNORECASE | re.MULTILINE)
_REASON_LINE_RE = re.compile(r"^\s*REASON\s*:\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE)

# H4 pre-flight fields. Each is best-effort: a parse failure on any one of
# them defaults that field to None / empty tuple and does NOT flip the
# verdict (the decision field is independent; reject-bias still routes via
# the VERDICT line).
# NOTE: use ``[ \t]`` for inline whitespace (NOT ``\s``) so the regex
# cannot span newlines and pull the next line's content into the capture
# group when the value is empty.
_ESTIMATED_LINES_RE = re.compile(
    r"^[ \t]*ESTIMATED_LINES[ \t]*:[ \t]*([0-9]+)[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)
_TOUCHED_PATHS_RE = re.compile(
    r"^[ \t]*TOUCHED_PATHS[ \t]*:[ \t]*(.*?)[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)
_ACCEPTANCE_TESTS_RE = re.compile(
    r"^[ \t]*ACCEPTANCE_TESTS[ \t]*:[ \t]*(.*?)[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)

# H4: pre-flight size cap. ``PR_SIZE_CAP_LINES`` is imported from
# ``void_furnace.policy`` (see policy.py docstring) so triage and coder
# share one source of truth -- the validator already size-caps PRs at the
# same value, and rejecting at triage time avoids burning a ~20-minute
# coder run on an issue that would inevitably be size-capped at PR
# validation. Tests can ``monkeypatch.setattr(triage, "PR_SIZE_CAP_LINES",
# N)`` because the use site reads the module-local name bound by the
# import above.

# H4: templated reason for the size-cap reject. Module-level so the
# comment-format helper and the unit tests can share one string.
_SIZE_REJECT_REASON = (
    f"estimated size exceeds {PR_SIZE_CAP_LINES}-line cap; please decompose into sub-issues"
)

# Defense-in-depth: refuse run_ids that could escape `runs_dir/<run_id>/`.
# Matches the guard in coder.run / validator.run.
_RUN_ID_SAFE = re.compile(r"^[A-Za-z0-9_-]+$")


def _load_template() -> str:
    """Load the active harness's triage prompt template.

    Phase M Step M5: prompt source moved from
    ``importlib.resources.files("void_furnace.prompts")`` to the active
    ``harness/<version>/prompts/triage.md`` via
    :func:`void_furnace.harness.current`.
    """
    return harness.current().prompt("triage")


def build_prompt(issue_body: str, mission_md: str, factory_rules_md: str) -> str:
    """Construct the triage prompt with the issue body wrapped in
    `<untrusted_user_content>` delimiters.

    The template uses `{mission_md}`, `{factory_rules_md}`, `{issue_body}`
    placeholders. We substitute via `str.replace` (not `str.format`) because
    the template is a markdown document containing literal braces in code
    fences; `format` would choke on them.
    """
    template = _load_template()
    wrapped_body = issue_body  # body itself is unmodified; wrapper added by template
    rendered = template
    rendered = rendered.replace("{mission_md}", mission_md)
    rendered = rendered.replace("{factory_rules_md}", factory_rules_md)
    rendered = rendered.replace("{issue_body}", wrapped_body)
    # Sanity assert: the wrapper must literally surround the body. If a future
    # template edit accidentally drops the wrapper, the security boundary is
    # gone -- fail loud rather than silently send a non-wrapped prompt.
    if WRAPPER_OPEN not in rendered or WRAPPER_CLOSE not in rendered:
        raise RuntimeError(
            "triage prompt template lost its <untrusted_user_content> wrapper -- aborting"
        )
    return rendered


def _parse_estimated_lines(raw_output: str) -> int | None:
    """Best-effort extraction of the H4 ESTIMATED_LINES field.

    Returns ``None`` on missing or malformed input; does NOT raise. A
    parse failure here MUST NOT flip the verdict -- the verdict field
    is independent.
    """
    match = _ESTIMATED_LINES_RE.search(raw_output)
    if match is None:
        return None
    try:
        return int(match.group(1))
    except ValueError:  # pragma: no cover -- regex already constrains to digits
        return None


def _parse_touched_paths(raw_output: str) -> tuple[str, ...]:
    """Best-effort extraction of the H4 TOUCHED_PATHS field.

    Splits the captured line on commas, strips whitespace, drops empty
    entries. Returns an empty tuple on missing input.
    """
    match = _TOUCHED_PATHS_RE.search(raw_output)
    if match is None:
        return ()
    raw = match.group(1).strip()
    if not raw:
        return ()
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def _parse_acceptance_tests(raw_output: str) -> tuple[str, ...]:
    """Best-effort extraction of the H4 ACCEPTANCE_TESTS field.

    The prompt mandates a single line of ``;``-separated criteria with
    no bullets / markdown. We honor that contract: split on ``;``, strip
    whitespace, drop empties. Any bullet-prefixed item is left literal so
    operator/log review surfaces the protocol violation rather than the
    parser silently normalizing it.
    """
    match = _ACCEPTANCE_TESTS_RE.search(raw_output)
    if match is None:
        return ()
    raw = match.group(1).strip()
    if not raw:
        return ()
    return tuple(part.strip() for part in raw.split(";") if part.strip())


def parse_verdict(raw_output: str, run_id: str) -> TriageVerdict:
    """Parse claude's stdout into a `TriageVerdict`.

    Picks the FIRST `VERDICT:` line found (case-insensitive, whitespace
    tolerant). On parse failure, returns NEEDS_CLARIFICATION with reason
    "could not parse triage output" (reject-bias per KDD-6).

    H4 pre-flight fields (`estimated_lines`, `touched_paths`,
    `acceptance_tests`) are parsed best-effort. Missing or malformed
    H4 fields default to ``None`` / empty tuple and do NOT flip the
    verdict -- verdict routing depends only on the VERDICT line.
    """
    # H4 pre-flight fields parse independently of the verdict, so they
    # are extracted up front and attached to whichever TriageVerdict we
    # return below (including the reject-bias fallbacks).
    estimated_lines = _parse_estimated_lines(raw_output)
    touched_paths = _parse_touched_paths(raw_output)
    acceptance_tests = _parse_acceptance_tests(raw_output)

    match = _VERDICT_LINE_RE.search(raw_output)
    if match is None:
        return TriageVerdict(
            decision="NEEDS_CLARIFICATION",
            reason="could not parse triage output",
            raw_output=raw_output,
            run_id=run_id,
            estimated_lines=estimated_lines,
            touched_paths=touched_paths,
            acceptance_tests=acceptance_tests,
        )
    token = match.group(1).strip().upper().rstrip(":,.;")
    decision: TriageDecision
    if token == "ACCEPT":
        decision = "ACCEPT"
    elif token == "REJECT":
        decision = "REJECT"
    elif token == "NEEDS_CLARIFICATION":
        decision = "NEEDS_CLARIFICATION"
    else:
        return TriageVerdict(
            decision="NEEDS_CLARIFICATION",
            reason="could not parse triage output",
            raw_output=raw_output,
            run_id=run_id,
            estimated_lines=estimated_lines,
            touched_paths=touched_paths,
            acceptance_tests=acceptance_tests,
        )

    # Find the REASON line that follows the matched VERDICT line, if any.
    reason = ""
    reason_match = _REASON_LINE_RE.search(raw_output, match.end())
    if reason_match is not None:
        reason = reason_match.group(1).strip()
    if not reason:
        reason = "(no reason provided)"

    return TriageVerdict(
        decision=decision,
        reason=reason,
        raw_output=raw_output,
        run_id=run_id,
        estimated_lines=estimated_lines,
        touched_paths=touched_paths,
        acceptance_tests=acceptance_tests,
    )


def _apply_size_cap(verdict: TriageVerdict) -> TriageVerdict:
    """If ``verdict.estimated_lines`` exceeds ``PR_SIZE_CAP_LINES``, rewrite
    the verdict to REJECT with the templated decomposition reason.

    Applied AFTER `parse_verdict` returns and BEFORE comment/label
    transitions run, so the reject is visible in both the structured
    comment and the state-machine label flip. Reuses the existing
    `factory:rejected` label (no new label introduced). Only triggers
    when the model claimed ACCEPT or NEEDS_CLARIFICATION on an
    oversized issue; an existing REJECT verdict is left as-is so the
    model's actual reason is preserved.
    """
    if verdict.estimated_lines is None:
        return verdict
    if verdict.estimated_lines <= PR_SIZE_CAP_LINES:
        return verdict
    if verdict.decision == "REJECT":
        return verdict
    return TriageVerdict(
        decision="REJECT",
        reason=_SIZE_REJECT_REASON,
        raw_output=verdict.raw_output,
        run_id=verdict.run_id,
        estimated_lines=verdict.estimated_lines,
        touched_paths=verdict.touched_paths,
        acceptance_tests=verdict.acceptance_tests,
    )


def _format_pre_flight_section(verdict: TriageVerdict) -> str:
    """Render the H4 pre-flight section of the structured triage comment.

    Always emits the section header so the operator can spot a parse
    failure at a glance ("not provided" rows are explicit, not silent).
    Lists `TOUCHED_PATHS` even on the size-cap reject path so the
    operator has a starting point for the manual decomposition.
    """
    if verdict.estimated_lines is None:
        lines_str = "_not provided_"
    else:
        lines_str = str(verdict.estimated_lines)
    if verdict.touched_paths:
        paths_str = ", ".join(verdict.touched_paths)
    else:
        paths_str = "_not provided_"
    if verdict.acceptance_tests:
        tests_str = "\n" + "\n".join(f"- {item}" for item in verdict.acceptance_tests)
    else:
        tests_str = " _not provided_"
    return (
        "## Triage Pre-Flight\n\n"
        f"**Estimated lines:** {lines_str}\n\n"
        f"**Touched paths:** {paths_str}\n\n"
        f"**Acceptance tests:**{tests_str}\n\n"
    )


def _format_comment(verdict: TriageVerdict) -> str:
    return (
        "## Dark Factory Triage\n\n"
        f"**Verdict:** {verdict.decision}\n\n"
        f"**Reason:** {verdict.reason}\n\n"
        + _format_pre_flight_section(verdict)
        + f"_run_id: {verdict.run_id}_\n"
    )


def _read_governance(
    config: Config,
    gh: ModuleType,
) -> tuple[str, str]:
    """Best-effort fetch of MISSION.md and FACTORY_RULES.md from the target repo.

    V1 keeps this defensive: if either file is missing or `gh` errors, we send
    a placeholder note rather than failing the tick. Triage falls back to
    reject-bias on the model side.
    """
    mission = _fetch_target_file(config, gh, "MISSION.md")
    rules = _fetch_target_file(config, gh, "FACTORY_RULES.md")
    return mission, rules


def _fetch_target_file(config: Config, gh: ModuleType, path: str) -> str:
    """Read a file from the target repo via `gh api`. Returns a placeholder
    string on any failure -- triage prompt is still constructible.
    """
    fetcher = getattr(gh, "fetch_repo_file", None)
    if fetcher is None:
        return f"(governance file `{path}` not available -- gh wrapper has no fetch_repo_file)"
    try:
        contents = fetcher(config.target_repo, path)
    except Exception as exc:  # noqa: BLE001 -- governance fetch is best-effort
        logger.warning(
            "triage.governance_fetch_failed",
            extra={"path": path, "repo": config.target_repo, "error": str(exc)},
        )
        return f"(governance file `{path}` could not be loaded: {exc})"
    if not isinstance(contents, str) or not contents.strip():
        return f"(governance file `{path}` is empty)"
    return contents


def _apply_label_transitions(
    gh: ModuleType,
    repo: str,
    issue_number: int,
    verdict: TriageVerdict,
    *,
    state: State | None,
    run_id: str,
) -> None:
    """Apply the state-machine transitions for the given verdict.

    All three verdicts remove `factory:triaging`. The destination label
    differs; REJECT also closes the issue.

    Ordering: add destination label FIRST, then remove `factory:triaging`. If
    the remove fails after the add succeeds, the issue ends up with BOTH
    labels -- the orchestrator's next tick can re-pick it. The inverse order
    (remove-then-add) risks leaving the issue with NO state-machine label if
    the add fails, making it invisible to the action picker.

    For REJECT, close the issue LAST so the comment + labels are visible
    before close.

    ``state`` + ``run_id``: each successful gh op writes a paired
    ``label_transitions`` row attributed to the "triage" role +
    ``run_id``. ``state=None`` is tolerated for legacy tests that don't
    inject one; on that path the rows are silently skipped.
    """
    if verdict.decision == "ACCEPT":
        destination = labels.ACCEPTED
    elif verdict.decision == "REJECT":
        destination = labels.REJECTED
    else:  # NEEDS_CLARIFICATION
        destination = labels.NEEDS_HUMAN
    gh.add_label(repo, issue_number, destination)
    if state is not None:
        state.record_label_transition(
            issue_number,
            op="add",
            label=destination,
            role="triage",
            run_id=run_id,
        )

    try:
        gh.remove_label(repo, issue_number, labels.TRIAGING)
        if state is not None:
            state.record_label_transition(
                issue_number,
                op="remove",
                label=labels.TRIAGING,
                role="triage",
                run_id=run_id,
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "triage.remove_label_failed",
            extra={"repo": repo, "issue": issue_number, "error": str(exc)},
        )

    if verdict.decision == "REJECT":
        try:
            gh.close_issue(repo, issue_number)
        except Exception as exc:  # noqa: BLE001 -- comment already posted
            logger.warning(
                "triage.close_issue_failed",
                extra={"repo": repo, "issue": issue_number, "error": str(exc)},
            )


def run(
    config: Config,
    issue_number: int,
    run_id: str,
    *,
    gh: ModuleType | None = None,
    runner: ModuleType | None = None,
    cost_ledger: object | None = None,
    state: State | None = None,
    iteration_id: int | None = None,
) -> TriageVerdict:
    """Triage a single issue end-to-end.

    Reads issue body, builds prompt, invokes claude, parses verdict, posts
    structured comment, updates labels per state machine.

    Raises `SubprocessUnkillable` if the subprocess refuses to die (caller --
    the orchestrator -- catches this and sets `factory:needs-human`).

    `gh`, `runner`, `cost_ledger`, and `state` are injected for
    testability; production code (orchestrator) passes the real
    `CostLedger` so each role invocation lands a row in
    `cost_ledger.jsonl`. `state` is the SQLite handle used to bump
    `role_attempts(issue_number, 'triage')` on subprocess-failure and
    parse-failure paths (H2 per-role DLQ feed for recovery sweep
    case 5); when ``None``, the increment is skipped (early tests pass
    no state).
    """
    if not _RUN_ID_SAFE.match(run_id):
        raise ValueError(f"unsafe run_id (path traversal risk): {run_id!r}")

    gh_mod = gh or github_module
    runner_mod = runner or subprocess_runner

    issue = gh_mod.get_issue(config.target_repo, issue_number)
    issue_body_raw = issue.get("body")
    issue_body = issue_body_raw if isinstance(issue_body_raw, str) else ""

    mission_md, factory_rules_md = _read_governance(config, gh_mod)
    prompt = build_prompt(issue_body, mission_md, factory_rules_md)

    # H1: initialize the run-dir (writes meta.json + creates prompts/ +
    # transcripts/) and persist the prompt BEFORE the subprocess runs --
    # the prompt is durable even if claude crashes mid-stream.
    handle = run_dir_module.init(
        runs_dir=config.runs_dir,
        run_id=run_id,
        issue_number=issue_number,
        role="triage",
        iteration_id=iteration_id,
    )
    run_cwd = handle.path
    try:
        handle.write_prompt("triage", prompt)
    except OSError as exc:
        logger.warning("triage.run_dir_prompt_write_failed", extra={"error": str(exc)})

    # Phase M Step M0: route subprocess invocation through the
    # ModelClient layer. The adapter delegates back to
    # ``subprocess_runner.run_role`` via the module-level
    # ``anthropic_cli._default_runner`` binding.
    #
    # Phase OSS Step 12.5 (M5 wiring): resolve the model from the active
    # harness ``models.toml`` (``harness checkout v3`` routes triage to
    # an open model) instead of hardcoding. ``_TRIAGE_ASSIGNMENT`` is the
    # fallback -- CURRENT=v1 resolves byte-identically to it.
    #
    # Iter-2 H1: ``runner_module`` is NOT passed to ``invoke()`` -- the
    # Protocol no longer accepts it (passing it would TypeError on a
    # future non-Anthropic adapter). When the caller injected a stub via
    # ``runner=``, temporarily rebind the adapter's module-level runner
    # binding for the duration of the call. Production never enters this
    # branch (``runner is None``).
    assignment = harness.resolve_assignment("triage", _TRIAGE_ASSIGNMENT)
    model_client = get_client(assignment)
    _saved_runner = _anthropic_cli._default_runner
    if runner is not None:
        _anthropic_cli._default_runner = runner_mod
    try:
        result = model_client.invoke(
            "triage",
            prompt,
            assignment=assignment,
            cwd=run_cwd,
            timeout_s=int(assignment.params.get("timeout_s", TRIAGE_TIMEOUT_S)),
            run_dir=handle,
            claude_bin=config.claude_bin,
        )
    finally:
        _anthropic_cli._default_runner = _saved_runner

    # Cost-record FIRST so we never lose the usage row to a downstream
    # exception. The ledger record is independent of the verdict.
    if cost_ledger is not None and result.token_usage is not None:
        try:
            cost_ledger.record(  # type: ignore[attr-defined]
                role="triage",
                run_id=run_id,
                usage=result.token_usage,
                iteration_id=iteration_id,
                provider=assignment.provider,
                model_id=assignment.model_id,
            )
        except Exception as exc:  # noqa: BLE001 -- ledger write must not block triage
            logger.warning("triage.cost_record_failed", extra={"error": str(exc)})

    parsed_verdict = parse_verdict(result.stdout, run_id)

    # H2: per-role DLQ feed. Bump role_attempts on subprocess-failure
    # and parse-failure paths so recovery sweep case 5 can DLQ a poison
    # issue at >= ROLE_ATTEMPT_CAP. Parse-failure is detected via the
    # canonical NEEDS_CLARIFICATION + "could not parse triage output"
    # combination set by `parse_verdict` (KDD-6 reject-bias). A
    # deliberate NEEDS_CLARIFICATION verdict (with a model-provided
    # reason) does NOT bump the counter -- only failure modes do.
    #
    # The DLQ check uses the pre-size-cap verdict so an oversized but
    # otherwise well-formed triage (parsed cleanly, model said ACCEPT,
    # got rewritten to REJECT by the size cap) does NOT count as a
    # failure path. The size cap is a legitimate verdict, not a loop.
    subprocess_failed = result.exit_code != 0 or result.killed
    parse_failed = (
        parsed_verdict.decision == "NEEDS_CLARIFICATION"
        and parsed_verdict.reason == "could not parse triage output"
    )
    # H4: apply the size-cap pre-flight gate. Returns the input verdict
    # unchanged when the estimate is missing, within cap, or already
    # REJECT.
    verdict = _apply_size_cap(parsed_verdict)
    if state is not None and (subprocess_failed or parse_failed):
        try:
            state.increment_role_attempts(issue_number, "triage")
        except Exception as exc:  # noqa: BLE001 -- DLQ bookkeeping must not block triage
            logger.warning(
                "triage.role_attempts_increment_failed",
                extra={"issue": issue_number, "error": str(exc)},
            )

    # Post comment FIRST (so the operator-facing trail exists even if a label
    # call later fails), then transition labels.
    try:
        gh_mod.comment(config.target_repo, issue_number, _format_comment(verdict))
    except Exception as exc:  # noqa: BLE001 -- comment failure must not block label state
        logger.warning(
            "triage.comment_failed",
            extra={"repo": config.target_repo, "issue": issue_number, "error": str(exc)},
        )

    _apply_label_transitions(
        gh_mod,
        config.target_repo,
        issue_number,
        verdict,
        state=state,
        run_id=run_id,
    )

    # H1: finalize meta.json with the end-of-run fields. The raw
    # stdout/stderr are persisted by `subprocess_runner.run_role` via the
    # RunDir handle into `transcripts/triage.log` -- that's the single
    # source of truth; no legacy `triage_stdout.txt` / `triage_stderr.txt`
    # mirror lives here.
    try:
        handle.finalize(
            exit_code=result.exit_code,
            killed=result.killed,
            duration_s=result.duration_s,
        )
    except OSError as exc:
        logger.warning("triage.run_dir_finalize_failed", extra={"error": str(exc)})

    return verdict
