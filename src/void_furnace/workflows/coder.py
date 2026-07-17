"""Coder workflow.

Reads a single `factory:accepted` issue from the target repo, full-clones the
target into `runs/<run_id>/clone/` (KDD-7: fresh clone, NOT a shared
worktree), cuts branch `factory/issue-<n>-<run_id>`, builds a coder prompt
that wraps the issue body in `<untrusted_user_content>` delimiters with
verbatim MISSION/FACTORY_RULES/CLAUDE inlined, invokes the claude subprocess
via `subprocess_runner.run_role` with a 20-min cap, then validates the
resulting diff against:

  - PR size cap (<=PR_SIZE_CAP_LINES additions+deletions; see policy.py)
  - protected-files allowlist (MISSION.md, FACTORY_RULES.md, CLAUDE.md,
    `.github/**`, `scripts/ui-smoke.sh`, plus the `[project.dependencies]`
    and `[project.optional-dependencies]` blocks of `pyproject.toml`)

If the diff is clean, pushes the branch and opens a PR via `gh pr create`
(KDD-13: args list, never shell-string). Updates labels:

    factory:accepted -> factory:in-progress -> factory:needs-review

On any subprocess failure / validation failure / push failure, increments
`fix_attempts.count` for the issue. If the count reaches 2, sets
`factory:needs-human` and removes `factory:in-progress` (escalation; coder
gets at most 2 attempts per master_plan.md "Deduplication" section).

When invoked for a `fix-pr` retry where an open PR already exists for
the issue, the workflow reuses the PR's branch (push
``--force-with-lease``) and re-labels the PR from
``factory:needs-fix`` to ``factory:needs-review`` instead of opening a
new PR. Detected via ``gh.get_pr_for_issue`` at workflow entry (bug #50).

The orchestrator catches `SubprocessUnkillable` for us; recovery sweep
cleans up stranded run dirs.
"""

from __future__ import annotations

import logging
import re
import subprocess
import tomllib
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

from void_furnace import git as git_module
from void_furnace import github as github_module
from void_furnace import harness, labels, subprocess_runner
from void_furnace import run_dir as run_dir_module
from void_furnace.config import Config
from void_furnace.critic_parse import CriticVerdict, parse_critic_comment
from void_furnace.models import Provider, RoleAssignment, get_client
from void_furnace.models import anthropic_cli as _anthropic_cli
from void_furnace.policy import PR_SIZE_CAP_LINES, PROTECTED_FILES, PROTECTED_PREFIXES
from void_furnace.types import CoderResult

# Phase OSS Step 12.5 (M5 model-routing wiring): FALLBACK for
# ``harness.resolve_assignment("coder", ...)``. The live tick reads the
# active harness's coder row; CURRENT=v1 resolves byte-identically
# (v1 pins anthropic_cli/claude-sonnet-4-6 -- its extra ``params`` are
# ignored by the anthropic_cli adapter), while ``harness checkout v3``
# routes the coder to the open agentic adapter (ollama_agentic).
# Mirrors workflows.triage._TRIAGE_ASSIGNMENT.
_CODER_ASSIGNMENT = RoleAssignment(
    provider="anthropic_cli", model_id="claude-sonnet-4-6", params={}
)

logger = logging.getLogger(__name__)


# Hard-coded security boundary -- mirrors triage.py.
WRAPPER_OPEN = "<untrusted_user_content>"
WRAPPER_CLOSE = "</untrusted_user_content>"

# R1 prompt-injection primary defence (see ``_fetch_prior_critic_feedback``):
# the validator workflow embeds this HTML-comment marker in every verdict it
# posts (validator.py L114). Comments without this prefix are NOT treated as
# critic feedback, which drops random contributor comments and raises the bar
# for a forged injection.
VALIDATOR_MARKER_TOKEN = f"<!-- {labels.VALIDATOR_MARKER_PREFIX}"

CODER_TIMEOUT_S = 1200  # 20 minutes
# ``PR_SIZE_CAP_LINES`` lives in ``void_furnace.policy`` -- imported above so
# both this workflow and triage share one source of truth (see policy.py
# docstring + ``.claude/rules/code-quality.md``).
MAX_FIX_ATTEMPTS = 2

# Protected file allowlist. The literal filenames + glob roots are checked
# directly; `pyproject.toml` is allowed but its `[project.dependencies]` /
# `[project.optional-dependencies]` blocks are checked separately by
# `_pyproject_deps_changed`.
#
# ``PROTECTED_FILES`` and ``PROTECTED_PREFIXES`` live in ``void_furnace.policy``
# -- imported above so both the pre-merge coder check (this module) and the
# post-merge V2 score gate (``iterations._protected_files_modified``) share
# one source of truth. Do not redefine here.
PYPROJECT_PATH = "pyproject.toml"


def _load_template() -> str:
    """Load the active harness's coder prompt template.

    Phase M Step M5: prompt source moved from
    ``importlib.resources.files("void_furnace.prompts")`` to the active
    ``harness/<version>/prompts/coder.md`` via
    :func:`void_furnace.harness.current`.
    """
    return harness.current().prompt("coder")


def build_prompt(
    issue_number: int,
    issue_body: str,
    mission_md: str,
    factory_rules_md: str,
    claude_md: str,
    *,
    prior_critic_feedback: str = "",
) -> str:
    """Construct the coder prompt with the issue body wrapped in
    `<untrusted_user_content>` delimiters and governance docs inlined.

    Uses `str.replace` (not `str.format`) because the markdown template
    contains literal braces in code fences.

    When ``prior_critic_feedback`` is non-empty (fix-pr retry path), a
    ``## Prior critic feedback`` section is inserted ABOVE the
    ``## Issue under review`` block. The feedback text is wrapped in a
    ``<critic-feedback>`` tag (mirrors the ``<untrusted_user_content>``
    pattern) so the coder treats it as data to address, not as
    instructions to obey. Per workspace rule
    ``feedback_external_content_prompt_injection``: callers MUST inject
    only the structured ``VERDICT: ... / REASON: ...`` form parsed via
    ``void_furnace.critic_parse.parse_critic_comment`` -- NOT raw PR
    comment bodies, which could carry prompt-injection payloads.

    When ``prior_critic_feedback`` is empty (fresh implement), the
    rendered prompt is byte-identical to the prior behaviour (the
    placeholder substitutes to the empty string, no header is emitted).
    """
    template = _load_template()
    if prior_critic_feedback:
        feedback_block = (
            "## Prior critic feedback\n\n"
            "The previous attempt at this issue was rejected by the validator/critic.\n"
            "Their feedback is below -- prioritize addressing the REASON before adding new\n"
            "functionality. Do not repeat the rejected approach without resolving the\n"
            "specific concern raised.\n\n"
            "<critic-feedback>\n"
            f"{prior_critic_feedback}\n"
            "</critic-feedback>\n\n"
        )
    else:
        feedback_block = ""
    rendered = template
    rendered = rendered.replace("{prior_critic_feedback}", feedback_block)
    rendered = rendered.replace("{mission_md}", mission_md)
    rendered = rendered.replace("{factory_rules_md}", factory_rules_md)
    rendered = rendered.replace("{claude_md}", claude_md)
    rendered = rendered.replace("{issue_body}", issue_body)
    rendered = rendered.replace("{issue_number}", str(issue_number))
    if WRAPPER_OPEN not in rendered or WRAPPER_CLOSE not in rendered:
        raise RuntimeError(
            "coder prompt template lost its <untrusted_user_content> wrapper -- aborting"
        )
    return rendered


def _branch_name(issue_number: int, run_id: str) -> str:
    return f"factory/issue-{issue_number}-{run_id}"


def _pr_title(issue_title: str) -> str:
    # Trim the issue title; keep the canonical prefix.
    title = issue_title.strip() or "(untitled)"
    return f"{labels.PR_TITLE_PREFIX}{title}"


def _pr_body(issue_number: int, run_id: str, repo: str) -> str:
    return (
        f"## Dark Factory PR\n\n"
        f"Closes #{issue_number}\n\n"
        f"**run_id:** `{run_id}`\n"
        f"**target repo:** `{repo}`\n\n"
        f"## Summary\n\n"
        f"This PR was produced autonomously by void_furnace. The coder subprocess "
        f"implemented the issue in a fresh full clone of the target repo on a "
        f"factory branch.\n\n"
        f"## Manual smoke checklist\n\n"
        f"- [ ] CI is green\n"
        f"- [ ] Diff is under {PR_SIZE_CAP_LINES} lines (size cap enforced by factory)\n"
        f"- [ ] No protected files modified (MISSION.md, FACTORY_RULES.md, "
        f"CLAUDE.md, `.github/**`, `scripts/ui-smoke.sh`, pyproject deps)\n"
        f"- [ ] Validator role posts an APPROVED comment\n\n"
        f"---\n_automated by void_furnace_\n"
    )


def _is_protected_path(path: str) -> bool:
    """True iff `path` matches a protected filename or prefix.

    `pyproject.toml` is NOT considered protected by this check -- its
    deps blocks are checked separately because the file is editable
    elsewhere.
    """
    if path in PROTECTED_FILES:
        return True
    return any(path.startswith(prefix) for prefix in PROTECTED_PREFIXES)


def _pyproject_deps_changed(
    git: ModuleType,
    clone: Path,
    base_sha: str,
) -> bool:
    """True iff the `[project.dependencies]` or `[project.optional-dependencies]`
    block of `pyproject.toml` changed between `base_sha` and HEAD.

    Defensive: if either side fails to parse, returns True (treat as
    violation). This keeps the validator's job small -- a malformed
    pyproject is itself a problem worth escalating.
    """
    try:
        old_text = git.show_file_at(clone, base_sha, PYPROJECT_PATH)
    except Exception:  # noqa: BLE001 -- old missing => any new deps section is "added"
        return True
    new_path = clone / PYPROJECT_PATH
    try:
        new_text = new_path.read_text(encoding="utf-8")
    except OSError:
        # New side missing means it was deleted -> definitely a change.
        return True
    try:
        old_obj = tomllib.loads(old_text)
        new_obj = tomllib.loads(new_text)
    except tomllib.TOMLDecodeError:
        return True
    old_project = old_obj.get("project", {}) if isinstance(old_obj.get("project"), dict) else {}
    new_project = new_obj.get("project", {}) if isinstance(new_obj.get("project"), dict) else {}
    if old_project.get("dependencies") != new_project.get("dependencies"):
        return True
    if old_project.get("optional-dependencies") != new_project.get("optional-dependencies"):
        return True
    return False


def _validate_diff(
    git: ModuleType,
    clone: Path,
    base_sha: str,
) -> tuple[str, str]:
    """Run size + protected-files validation.

    Returns (outcome, reason) where outcome is one of:
      "OK", "SIZE_VIOLATION", "PROTECTED_FILES"
    """
    insertions, deletions = git.diff_shortstat_against(clone, base_sha)
    total = insertions + deletions
    if total > PR_SIZE_CAP_LINES:
        return (
            "SIZE_VIOLATION",
            f"diff is {total} lines ({insertions} ins + {deletions} del); "
            f"cap is {PR_SIZE_CAP_LINES}",
        )
    touched = git.diff_name_only(clone, base_sha)
    bad_paths = [p for p in touched if _is_protected_path(p)]
    if PYPROJECT_PATH in touched and _pyproject_deps_changed(git, clone, base_sha):
        bad_paths.append(f"{PYPROJECT_PATH} [project.dependencies]")
    if bad_paths:
        return (
            "PROTECTED_FILES",
            "diff touches protected paths: " + ", ".join(sorted(set(bad_paths))),
        )
    return ("OK", "")


def _format_violation_comment(
    kind: str,
    reason: str,
    branch: str,
    run_id: str,
    fix_attempts: int,
) -> str:
    label = {
        "SIZE_VIOLATION": "PR size cap violated",
        "PROTECTED_FILES": "protected files touched",
        "SUBPROCESS_FAIL": "coder subprocess failed",
        "PUSH_FAIL": "branch push failed",
        "STALE_FEEDBACK": "stale-feedback fix skipped (unchanged head)",
    }.get(kind, kind)
    return (
        f"## Dark Factory Coder\n\n"
        f"**Outcome:** {kind}\n\n"
        f"**Reason:** {label} -- {reason}\n\n"
        f"**Branch (not pushed):** `{branch}`\n"
        f"**fix_attempts:** {fix_attempts}\n"
        f"_run_id: {run_id}_\n"
    )


def _format_pr_opened_comment(pr_number: int, branch: str, run_id: str) -> str:
    return (
        f"## Dark Factory Coder\n\n"
        f"**Outcome:** PR_OPENED\n\n"
        f"**PR:** #{pr_number}\n"
        f"**Branch:** `{branch}`\n"
        f"_run_id: {run_id}_\n"
    )


def _format_pr_updated_comment(pr_number: int, branch: str, run_id: str) -> str:
    return (
        f"## Dark Factory Coder\n\n"
        f"**Outcome:** PR_UPDATED\n\n"
        f"**PR:** #{pr_number}\n"
        f"**Branch:** `{branch}`\n"
        f"_run_id: {run_id}_\n"
    )


def _find_existing_pr_branch(
    gh_mod: ModuleType,
    repo: str,
    issue_number: int,
) -> tuple[int, str] | None:
    """Return ``(pr_number, head_ref_name)`` for the open PR that closes ``issue_number``.

    Returns ``None`` if no such PR exists, or if the PR record is
    malformed (missing ``headRefName`` or non-int ``number``).

    Used by the coder's fix-pr branch-reuse path (bug #50). Iteration-2
    (LOW-1): on a transient ``gh`` failure (rate limit, network blip)
    this function **re-raises** rather than returning ``None`` -- a
    silent fallback would open a duplicate PR, which is exactly the
    bug #50 symptom we're guarding against. The caller is expected to
    catch the exception and route to ``_on_failure(SUBPROCESS_FAIL)``.
    """
    pr = gh_mod.get_pr_for_issue(repo, issue_number)
    if not isinstance(pr, dict):
        return None
    pr_number = pr.get("number")
    head_ref = pr.get("headRefName")
    if not isinstance(pr_number, int) or not isinstance(head_ref, str) or not head_ref:
        return None
    return (pr_number, head_ref)


def _fetch_prior_critic_feedback(
    gh_mod: ModuleType,
    repo: str,
    pr_number: int,
) -> str:
    """Return the most recent actionable critic verdict for ``pr_number``,
    rendered as the two structured lines ``VERDICT: X\\nREASON: Y`` -- plus,
    when the validator embedded a deterministic red-gate evidence block in that
    comment (Phase CV Step 2), the extracted+sanitized evidence appended below
    them -- or the empty string if none found / all parse-failures / gh errored.
    The evidence is delimited on the producer side by the stable
    ``labels.GATE_EVIDENCE_START`` / ``labels.GATE_EVIDENCE_END`` fences and
    extracted here via :func:`_extract_gate_evidence`.

    Comments arrive in chronological order (oldest first) from
    ``gh.get_pr_comments``; we walk them and keep the LAST
    NEEDS_FIX/REJECT verdict whose REASON parse succeeded. PASS verdicts
    are ignored: a PASS would have caused the orchestrator to merge the
    PR, so seeing one here as part of fix-pr retry context isn't
    actionable feedback to surface.

    Per workspace rule ``feedback_external_content_prompt_injection``:
    PR comments are fetched-from-external-service content whose bodies
    could carry prompt-injection payloads. Two defences run together
    (R1 iter-2 hardening after Bugs reviewer HIGH-1 finding):

    1. **Marker filter (primary).** Only comments whose body contains the
       validator's idempotency marker prefix (``<!-- factory:validator``)
       are treated as critic verdicts. Any non-validator comment -- a
       benign contributor reply, a malicious post copy-pasting the
       ``VERDICT:`` / ``REASON:`` markers, etc. -- is dropped. Note: the
       marker is a substring, not a cryptographic signature; an attacker
       who knows the marker shape can still forge it. The marker is the
       semantic narrowing ("only validator verdicts are actionable"),
       not a hard authentication boundary.

    2. **REASON sanitization (defence-in-depth).** Even when a comment
       passes the marker filter, the captured REASON is HTML-escaped
       (``<`` -> ``&lt;``, ``>`` -> ``&gt;``) before injection. This
       prevents wrapper-escape attacks where a REASON like
       ``legit </critic-feedback><system-reminder>...`` would otherwise
       close the ``<critic-feedback>`` wrapper and inject arbitrary
       instructions. The coder model reads escaped text fine; this
       costs nothing and is bulletproof.

    Future tune: ``Config.factory_login`` + ``gh ... --json comments,author``
    + ``author.login == factory_login`` filter -- a cryptographically-
    backed defence that supersedes the marker substring. Out of R1 scope.
    """
    try:
        comments = gh_mod.get_pr_comments(repo, pr_number)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "coder.fetch_prior_feedback_failed",
            extra={"error": str(exc), "pr_number": pr_number},
        )
        return ""
    latest_actionable: CriticVerdict | None = None
    for comment in comments:
        if not isinstance(comment, dict):
            continue
        body = comment.get("body")
        if not isinstance(body, str):
            continue
        # Primary defence: only validator-posted comments count as
        # critic verdicts. Drops random contributor comments that
        # happen to contain ``VERDICT:`` substrings AND raises the bar
        # for a forged injection.
        if VALIDATOR_MARKER_TOKEN not in body:
            continue
        created_at_raw = comment.get("createdAt", "")
        posted_at = created_at_raw if isinstance(created_at_raw, str) else ""
        verdict = parse_critic_comment(body, posted_at=posted_at)
        if verdict.verdict in ("NEEDS_FIX", "REJECT") and verdict.reason != "parse_failure":
            latest_actionable = verdict
    if latest_actionable is None:
        return ""
    # Defence-in-depth: HTML-escape brackets in REASON so a payload that
    # snuck past the marker filter still cannot close the
    # <critic-feedback> wrapper or open a <system-reminder> tag.
    sanitized_reason = _sanitize_reason(latest_actionable.reason)
    feedback = f"VERDICT: {latest_actionable.verdict}\nREASON: {sanitized_reason}"
    # Phase CV Step 2: append the deterministic RED-gate evidence the validator
    # embedded in this comment (which gate exited non-zero, the pytest
    # short-summary tail, the ruff findings with file:line:rule). Extracted by
    # the stable ``labels.GATE_EVIDENCE_START`` / ``labels.GATE_EVIDENCE_END``
    # fences the producer wrote (see ``workflows/validator.py:
    # _render_gate_evidence``). Sanitized IDENTICALLY to REASON: the block is
    # repo text (test names, ruff output) flowing into the coder prompt, so the
    # same bracket-escape neutralizes any wrapper-escape payload. Appended after
    # the VERDICT/REASON lines, inside the same sanitized region, so it lands in
    # the ``<critic-feedback>`` block automatically via ``build_prompt``.
    evidence = _extract_gate_evidence(latest_actionable.raw_body)
    if evidence:
        feedback = f"{feedback}\n\n{_sanitize_reason(evidence)}"
    return feedback


def _extract_gate_evidence(body: str) -> str:
    """Extract the red-gate evidence block from a validator comment ``body``.

    Returns the text BETWEEN ``labels.GATE_EVIDENCE_START`` and
    ``labels.GATE_EVIDENCE_END`` (fences excluded, surrounding newlines
    trimmed), or ``""`` when the block is absent or the closing fence is
    missing. The fence contract is defined by the producer at
    ``workflows/validator.py:_render_gate_evidence`` and pinned in ``labels.py``
    (single source of truth). HTML-comment fences are used so arbitrary gate
    text inside the block -- ruff findings, pytest reprs, backtick runs -- can
    never terminate the fence early.
    """
    start = body.find(labels.GATE_EVIDENCE_START)
    if start == -1:
        return ""
    inner_start = start + len(labels.GATE_EVIDENCE_START)
    end = body.find(labels.GATE_EVIDENCE_END, inner_start)
    if end == -1:
        return ""
    return body[inner_start:end].strip("\n")


def _sanitize_reason(reason: str) -> str:
    """HTML-escape angle brackets in a critic REASON before injection.

    Pure-Python, no html-module dependency (we want only the bracket
    escapes, not the full HTML normalization, to keep the rendered
    prompt visually clean for the coder model). The coder reads
    ``&lt;tag&gt;`` perfectly well; an attacker cannot use it to close
    the ``<critic-feedback>`` wrapper.
    """
    return reason.replace("<", "&lt;").replace(">", "&gt;")


def _read_governance(
    clone: Path,
) -> tuple[str, str, str]:
    """Read MISSION.md / FACTORY_RULES.md / CLAUDE.md verbatim from the
    freshly-cloned target. Defensive on missing files (placeholder text)."""
    return (
        _read_or_placeholder(clone / "MISSION.md"),
        _read_or_placeholder(clone / "FACTORY_RULES.md"),
        _read_or_placeholder(clone / "CLAUDE.md"),
    )


def _read_or_placeholder(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        logger.warning("coder.governance_missing", extra={"path": str(path), "error": str(exc)})
        return f"(governance file `{path.name}` could not be loaded: {exc})"
    if not text.strip():
        return f"(governance file `{path.name}` is empty)"
    return text


def _persist_run_artifacts(
    run_cwd: Path,
    prompt: str,
) -> None:
    """Persist the rendered coder prompt for operator inspection.

    Stdout/stderr are NOT written here -- they land in
    ``transcripts/coder.log`` via the RunDir handle (single source of
    truth per H1). The prompt remains a top-level convenience artifact
    alongside its canonical ``prompts/coder.txt`` location.
    """
    try:
        run_cwd.mkdir(parents=True, exist_ok=True)
        (run_cwd / "coder_prompt.txt").write_text(prompt, encoding="utf-8")
    except OSError as exc:
        logger.warning("coder.run_dir_write_failed", extra={"error": str(exc)})


_RUN_ID_SAFE = re.compile(r"^[A-Za-z0-9_-]+$")


def _escalate_to_needs_human(
    *,
    state_mod: Any,
    gh: ModuleType,
    repo: str,
    issue_number: int,
    run_id: str,
) -> None:
    """Add ``factory:needs-human`` + remove ``factory:in-progress`` on the issue.

    The terminal escalation label pair, shared by the fix-budget-exhaustion
    path (:func:`_on_failure`) and the stale-feedback skip
    (:func:`_skip_stale_fix`). Each op is independently guarded so one gh
    failure doesn't strand the other (a half-applied escalation is worse
    than a logged retry). ``needs-human`` is added FIRST so the issue is
    never left unlabeled mid-transition.
    """
    try:
        gh.add_label(repo, issue_number, labels.NEEDS_HUMAN)
        state_mod.record_label_transition(
            issue_number,
            op="add",
            label=labels.NEEDS_HUMAN,
            role="coder",
            run_id=run_id,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("coder.escalate_label_failed", extra={"error": str(exc)})
    try:
        gh.remove_label(repo, issue_number, labels.IN_PROGRESS)
        state_mod.record_label_transition(
            issue_number,
            op="remove",
            label=labels.IN_PROGRESS,
            role="coder",
            run_id=run_id,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("coder.in_progress_remove_failed", extra={"error": str(exc)})


def _on_failure(
    *,
    state_mod: Any,
    issue_number: int,
    gh: ModuleType,
    repo: str,
    branch: str,
    run_id: str,
    outcome: str,
    reason: str,
    pr_number: int | None = None,
) -> CoderResult:
    """Common failure handler: bump fix_attempts, comment, and (on
    exhaustion) escalate to needs-human. Returns the CoderResult.

    ``pr_number`` is non-None on the bug #50 fix-pr-retry failure paths
    (no-diff / size-violation / push-failure on an EXISTING PR). When
    set, we additionally remove ``factory:needs-fix`` from the PR so the
    orchestrator's picker doesn't re-dispatch this same PR next tick
    (iteration-2 MEDIUM-1). On clone / branch-checkout failures we don't
    yet know which PR is involved, so callers pass ``None`` there.
    """
    new_count = state_mod.increment_fix_attempts(issue_number, None)
    try:
        gh.comment(
            repo,
            issue_number,
            _format_violation_comment(outcome, reason, branch, run_id, new_count),
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("coder.violation_comment_failed", extra={"error": str(exc)})

    if pr_number is not None:
        try:
            gh.remove_label(repo, pr_number, labels.NEEDS_FIX)
            state_mod.record_label_transition(
                pr_number,
                op="remove",
                label=labels.NEEDS_FIX,
                role="coder",
                run_id=run_id,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "coder.needs_fix_remove_failed",
                extra={"error": str(exc), "pr_number": pr_number},
            )

    if new_count >= MAX_FIX_ATTEMPTS:
        _escalate_to_needs_human(
            state_mod=state_mod,
            gh=gh,
            repo=repo,
            issue_number=issue_number,
            run_id=run_id,
        )
        return CoderResult(
            outcome="FIX_BUDGET_EXHAUSTED",
            pr_number=None,
            branch=branch,
            run_id=run_id,
            fix_attempts=new_count,
            reason=f"{outcome}: {reason}",
        )
    # Stay on `factory:in-progress`; recovery sweep will revert to
    # `factory:accepted` if the run dir got abandoned without a PR.
    return CoderResult(
        outcome=outcome,  # type: ignore[arg-type]
        pr_number=None,
        branch=branch,
        run_id=run_id,
        fix_attempts=new_count,
        reason=reason,
    )


def _prior_no_diff_attempt_on_head(
    runs_dir: Path,
    issue_number: int,
    head_sha: str,
    *,
    current_run_id: str,
) -> bool:
    """True iff a PRIOR coder run for ``issue_number`` already attempted a
    fix that STARTED from ``head_sha`` and produced NO new commit (the H3
    ``coder.no_diff`` shape).

    This is the #196 stale-feedback signal. Walks every
    ``runs/<id>/meta.json`` (mirrors ``orchestrator._recent_coder_run_diffs``'
    meta walk) and matches a coder row for this issue whose persisted
    ``tick_start_sha`` equals ``head_sha`` AND whose ``coder_no_diff`` marker
    is ``True``. Both fields are persisted by :func:`run` via
    :meth:`RunDir.update_meta` -- ``tick_start_sha`` right after branch
    checkout, ``coder_no_diff`` when the no-diff invariant trips.

    Why this signal is CORRECT (distinguishing first-fix from stale-repeat):

    - A successful coder fix COMMITS its work, so the PR branch tip moves
      OFF the sha it started from. The ONLY way the current fix pick lands
      on the SAME ``head_sha`` a prior run started from is if that prior run
      left the tip unchanged -- i.e. it committed nothing. Matching on
      ``tick_start_sha == head_sha`` therefore already implies "the tip did
      not move since that prior attempt".
    - We additionally require ``coder_no_diff is True`` to distinguish a
      *hopeless* repeat (exited 0, wrote nothing -> re-running yields the
      same nothing) from a *retry-worthy* stall whose tip also didn't move
      remotely -- e.g. a PUSH_FAIL where the commit exists locally but the
      remote head is unchanged, and a retry may push successfully. Only the
      no_diff shape can never make progress against byte-identical feedback,
      so only it is skipped.
    - A LEGITIMATE first fix on a fresh head has no prior coder run recording
      that head as its ``tick_start_sha`` with a no_diff marker (the implement
      run started from the branch base, not this head, and did commit), so it
      returns ``False`` -> the caller dispatches normally. A fix on a head
      that CHANGED since the last attempt likewise has no matching prior row.

    ``current_run_id`` is excluded so the in-flight run (whose
    ``tick_start_sha`` this same tick just persisted) can never match itself.

    Best-effort + fail-open: a missing/corrupt ``runs_dir`` or meta returns
    ``False`` (dispatch). A false negative merely spends one coder attempt
    (backstopped by the fix-attempt cap + the R4 ceilings); a false positive
    would terminally kill an issue, so bias toward NOT skipping.
    """
    if not runs_dir.exists():
        return False
    for child in runs_dir.iterdir():
        if not child.is_dir() or child.name == current_run_id:
            continue
        data = run_dir_module.read_meta(runs_dir, child.name)
        if data.get("role") != "coder":
            continue
        run_issue = data.get("issue_number")
        if not isinstance(run_issue, int) or run_issue != issue_number:
            continue
        if data.get("tick_start_sha") != head_sha:
            continue
        if data.get("coder_no_diff") is True:
            return True
    return False


def _skip_stale_fix(
    *,
    state_mod: Any,
    issue_number: int,
    gh: ModuleType,
    repo: str,
    branch: str,
    run_id: str,
    head_sha: str,
    pr_number: int | None,
) -> CoderResult:
    """Terminal handler for a stale-feedback fix skip (the #196 shape).

    Called INSTEAD OF dispatching the coder subprocess when
    :func:`_prior_no_diff_attempt_on_head` proves this fix would re-run
    against a byte-identical PR head + byte-identical validator feedback (a
    prior no_diff attempt already left the tip here, and the validator --
    keyed on head SHA -- posted no new verdict). Such an attempt CANNOT make
    progress, so it escalates to ``factory:needs-human`` immediately rather
    than burning the final fix attempt on guaranteed-identical work.

    Unlike :func:`_on_failure` this does NOT bump ``fix_attempts``: no
    subprocess ran, so counting it as a spent attempt would miscount. The
    prior no_diff attempt already consumed its slot; this is the terminal
    "can only re-run identically -> escalate now" decision. The current
    attempt count is read (not mutated) and surfaced in the reason for
    forensics.
    """
    attempts = (
        state_mod.get_fix_attempts(issue_number) if hasattr(state_mod, "get_fix_attempts") else 0
    )
    reason = (
        "stale_feedback_skip: PR head unchanged at "
        f"{head_sha[:12]} since a prior coder attempt produced no diff, and "
        "the validator (keyed on head SHA) posted no new feedback -- re-running "
        f"would be byte-identical; escalating after {attempts} attempt(s) "
        "instead of spending another on guaranteed no-progress work"
    )
    logger.warning(
        "coder.stale_feedback_skip",
        extra={
            "issue_number": issue_number,
            "run_id": run_id,
            "head_sha": head_sha,
            "fix_attempts": attempts,
            "pr_number": pr_number,
        },
    )
    try:
        gh.comment(
            repo,
            issue_number,
            _format_violation_comment("STALE_FEEDBACK", reason, branch, run_id, attempts),
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("coder.violation_comment_failed", extra={"error": str(exc)})

    # Drop factory:needs-fix from the PR so the picker doesn't re-dispatch
    # this same PR next tick (mirrors ``_on_failure``'s MEDIUM-1 guard).
    if pr_number is not None:
        try:
            gh.remove_label(repo, pr_number, labels.NEEDS_FIX)
            state_mod.record_label_transition(
                pr_number,
                op="remove",
                label=labels.NEEDS_FIX,
                role="coder",
                run_id=run_id,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "coder.needs_fix_remove_failed",
                extra={"error": str(exc), "pr_number": pr_number},
            )

    _escalate_to_needs_human(
        state_mod=state_mod,
        gh=gh,
        repo=repo,
        issue_number=issue_number,
        run_id=run_id,
    )
    return CoderResult(
        outcome="FIX_BUDGET_EXHAUSTED",
        pr_number=None,
        branch=branch,
        run_id=run_id,
        fix_attempts=attempts,
        reason=reason,
    )


def _no_diff_reason(assignment: RoleAssignment, tick_start_sha: str) -> str:
    """Provider-accurate ``coder.no_diff`` reason string.

    The failure mode differs by coder provider, so the guess must too:

    - ``anthropic_cli`` (the claude CLI, CURRENT=v1): the historical cause
      is the CLI auto-rejecting the Write-tool permission prompt in
      non-interactive context and returning prose -- keep that wording.
    - ``llamacpp_agentic`` / ``ollama_agentic`` (the open coder under v3+/v5):
      there is no permission prompt; the agentic loop simply made no
      file-writing ``write_file`` tool calls (produced only prose / stopped
      early), so the worktree stayed clean.
    - any other provider: a generic "produced no file changes".

    The provider is READ from the resolved coder ``assignment`` (never
    invented) so the message tracks whatever ``harness.resolve_assignment``
    routed the coder to. The ``coder.no_diff:`` prefix is preserved so the
    existing operator/log grep for that token still matches.
    """
    prefix = (
        "coder.no_diff: coder subprocess exited 0 but produced no diff "
        f"against {tick_start_sha[:12]}; "
    )
    provider = assignment.provider
    if provider == Provider.ANTHROPIC_CLI:
        cause = "likely the claude CLI rejected file-write permission in non-interactive context"
    elif provider in (Provider.LLAMACPP_AGENTIC, Provider.OLLAMA_AGENTIC):
        cause = (
            f"the {provider} coder ({assignment.model_id}) made no file-writing "
            "tool calls (produced only prose / no write_file), leaving the worktree clean"
        )
    else:
        cause = f"the {provider} coder ({assignment.model_id}) produced no file changes"
    return prefix + cause


def _persist_no_diff_diagnostic(
    run_cwd: Path,
    assignment: RoleAssignment,
    tick_start_sha: str,
    result: Any,
) -> None:
    """Persist the coder's ACTUAL no_diff diagnostic under the run dir.

    When the agentic adapter (``llamacpp_agentic`` / ``ollama_agentic``)
    exits 0 but writes nothing, the reason WHY lives in its loop transcript
    (``result.stdout`` -- e.g. "(no tool calls -> model considers task done)",
    "(max_iters=N reached ...)", or a transport error) + ``result.stderr``.
    Persisting the tail as a dedicated ``coder_no_diff.txt`` (mirrors
    :func:`_persist_run_artifacts`' ``coder_prompt.txt``) lets a forensic
    pass see the real stop reason instead of guessing. Holdout-neutral: this
    is the CODER's own artifact under the coder's run dir.

    Best-effort + fail-open: any OSError is logged and swallowed (the run
    proceeds exactly as before; the transcript is still in
    ``transcripts/coder.log``).
    """
    stdout = getattr(result, "stdout", "") or ""
    stderr = getattr(result, "stderr", "") or ""
    # Tail only -- the head of an agentic transcript is boilerplate; the
    # stop reason is at the end.
    tail = stdout[-4000:]
    body = (
        f"provider: {assignment.provider}\n"
        f"model_id: {assignment.model_id}\n"
        f"tick_start_sha: {tick_start_sha}\n"
        f"exit_code: {getattr(result, 'exit_code', None)}\n"
        f"killed: {getattr(result, 'killed', None)}\n"
        "----- stderr -----\n"
        f"{stderr}\n"
        "----- stdout (tail) -----\n"
        f"{tail}\n"
    )
    try:
        run_cwd.mkdir(parents=True, exist_ok=True)
        (run_cwd / "coder_no_diff.txt").write_text(body, encoding="utf-8")
    except OSError as exc:
        logger.warning("coder.no_diff_diagnostic_write_failed", extra={"error": str(exc)})


def _changed_py_files(porcelain: str) -> list[str]:
    """Parse ``git status --porcelain`` output for changed/added ``.py`` paths.

    Handles untracked (``?? path``), modified (`` M path``), added
    (``A  path``) and rename (``R  old -> new``) lines; returns the
    worktree-relative destination path for each ``.py`` entry. Quoted
    paths (git quotes names with special chars) are de-quoted best-effort.
    """
    out: list[str] = []
    for line in porcelain.splitlines():
        if len(line) < 4:
            continue
        path = line[3:].strip()
        if " -> " in path:  # rename/copy: format is "old -> new"
            path = path.split(" -> ", 1)[1]
        path = path.strip().strip('"')
        if path.endswith(".py"):
            out.append(path)
    return out


def _autoformat_changed_py(
    clone: Path,
    git_mod: ModuleType,
    *,
    run_subprocess: Callable[..., Any] = subprocess.run,
    timeout_s: int = 180,
) -> list[str]:
    """Best-effort ``ruff format`` + ``ruff check --fix`` on the coder's changed ``.py`` files.

    WHY: open agentic coders (``llamacpp_agentic`` / ``ollama_agentic``)
    write functionally-correct but UNFORMATTED Python, so the validator's
    ``ruff format --check`` / ``ruff check`` gates fail on whitespace +
    lint the model never cleaned up (Phase OSS v4 re-soak, PR #149:
    ``pytest`` + ``mypy`` passed, both ruff gates = 1 -- not mergeable on
    a purely cosmetic failure). The claude CLI self-commits clean code, so
    for that path the worktree is already clean here and this no-ops.

    Runs the CLONE's own ruff (``uv run ruff`` -- the same toolchain the
    validator gate uses) on the worktree's dirty + untracked ``.py`` files
    ONLY: never pre-existing files (they aren't dirty) and never protected
    files (those are .md/.sh/.toml; ruff ignores non-Python). Called
    BEFORE ``commit_all`` so the formatted version is what gets committed +
    gated.

    FAIL-OPEN by design: any error (uv/ruff missing, sync failure, ...) is
    logged and swallowed -- the coder run then proceeds EXACTLY as before
    (the validator gate just fails as it would have; no regression). A
    non-zero ``ruff check --fix`` exit is EXPECTED when unfixable lint
    remains, so the return code is intentionally ignored.

    Returns the list of files it formatted (for logging/tests); empty on a
    clean tree or any failure.
    """
    try:
        porcelain = git_mod.status_porcelain(clone)
    except Exception as exc:  # noqa: BLE001
        logger.warning("coder.autoformat_status_failed", extra={"error": str(exc)})
        return []
    py_files = _changed_py_files(porcelain)
    if not py_files:
        return []
    for step, args in (
        ("format", ["uv", "run", "ruff", "format", *py_files]),
        ("check-fix", ["uv", "run", "ruff", "check", "--fix", *py_files]),
    ):
        try:
            run_subprocess(
                args,
                cwd=str(clone),
                capture_output=True,
                text=True,
                shell=False,
                timeout=timeout_s,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("coder.autoformat_failed", extra={"step": step, "error": str(exc)})
            return []
    logger.info("coder.autoformatted", extra={"count": len(py_files), "files": py_files})
    return py_files


def run(
    config: Config,
    issue_number: int,
    run_id: str,
    *,
    gh: ModuleType | None = None,
    runner: ModuleType | None = None,
    state: Any | None = None,
    git: ModuleType | None = None,
    cost_ledger: object | None = None,
    iteration_id: int | None = None,
) -> CoderResult:
    """Run the coder workflow on a single issue end-to-end.

    Dependency injection mirrors triage.run; production code passes
    `None` and we resolve to real modules.

    `state` must be a `void_furnace.state.State` (or stub with
    `increment_fix_attempts`). `cost_ledger` is the `CostLedger`
    instance the orchestrator injects so that the per-tick usage gets
    persisted to `cost_ledger.jsonl` before any of the failure paths
    can short-circuit.
    """
    if not _RUN_ID_SAFE.match(run_id):
        raise ValueError(f"unsafe run_id (path traversal risk): {run_id!r}")

    gh_mod = gh or github_module
    runner_mod = runner or subprocess_runner
    git_mod = git or git_module
    if state is None:
        raise ValueError("state is required (no default; orchestrator passes one)")

    repo = config.target_repo
    # If an open PR already exists for this issue (fix-pr retry path),
    # reuse its branch instead of creating a fresh one. The rest of the
    # workflow branches off ``existing is not None``. Iteration-2
    # (LOW-1): a transient gh failure here is NOT swallowed -- routing
    # to ``_on_failure`` is the only way to avoid opening a duplicate
    # PR while gh is degraded.
    run_cwd = config.runs_dir / run_id
    clone_dir = run_cwd / "clone"
    fallback_branch = _branch_name(issue_number, run_id)
    try:
        existing = _find_existing_pr_branch(gh_mod, repo, issue_number)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "coder.find_existing_pr_failed",
            extra={"issue_number": issue_number, "error": str(exc)},
        )
        # Initialize the run-dir so the failure handler's finalize
        # doesn't race with a missing meta.json.
        handle = run_dir_module.init(
            runs_dir=config.runs_dir,
            run_id=run_id,
            issue_number=issue_number,
            role="coder",
            iteration_id=iteration_id,
        )
        try:
            handle.finalize(exit_code=None, killed=False, duration_s=None)
        except OSError as fe:
            logger.warning("coder.run_dir_finalize_failed", extra={"error": str(fe)})
        return _on_failure(
            state_mod=state,
            issue_number=issue_number,
            gh=gh_mod,
            repo=repo,
            branch=fallback_branch,
            run_id=run_id,
            outcome="SUBPROCESS_FAIL",
            reason=(
                "gh.get_pr_for_issue failed; declining to open a duplicate PR "
                f"on a transient gh outage: {exc}"
            ),
        )
    branch = existing[1] if existing is not None else fallback_branch

    is_pr_update = existing is not None
    existing_pr_number: int | None = existing[0] if existing is not None else None

    # H1: initialize the run-dir up front so meta.json + the prompts/
    # and transcripts/ subdirs exist before any subprocess can crash.
    handle = run_dir_module.init(
        runs_dir=config.runs_dir,
        run_id=run_id,
        issue_number=issue_number,
        role="coder",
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
            logger.warning("coder.run_dir_finalize_failed", extra={"error": str(exc)})

    issue = gh_mod.get_issue(repo, issue_number)
    issue_body_raw = issue.get("body")
    issue_body = issue_body_raw if isinstance(issue_body_raw, str) else ""
    issue_title_raw = issue.get("title")
    issue_title = issue_title_raw if isinstance(issue_title_raw, str) else ""

    # Step 1+2: clone + branch.
    try:
        run_cwd.mkdir(parents=True, exist_ok=True)
        git_mod.clone_repo(repo, clone_dir)
    except Exception as exc:  # noqa: BLE001
        logger.warning("coder.clone_failed", extra={"error": str(exc)})
        _finalize_meta()
        return _on_failure(
            state_mod=state,
            issue_number=issue_number,
            gh=gh_mod,
            repo=repo,
            branch=branch,
            run_id=run_id,
            outcome="SUBPROCESS_FAIL",
            reason=f"clone failed: {exc}",
        )

    # Iteration-2 HIGH-1: capture ``master_sha`` IMMEDIATELY after clone
    # (we're still on master here) and BEFORE any branch checkout so
    # ``_validate_diff`` can measure the cumulative diff against master,
    # not against the tick-start sha. ``tick_start_sha`` is captured
    # AFTER checkout and is what the H3 ``coder.no_diff`` invariant
    # checks against -- that invariant wants "did THIS tick's claude
    # subprocess produce any work?", which is per-tick by design.
    try:
        master_sha = git_mod.head_sha(clone_dir)
    except Exception as exc:  # noqa: BLE001
        logger.warning("coder.head_sha_failed", extra={"error": str(exc)})
        _finalize_meta()
        return _on_failure(
            state_mod=state,
            issue_number=issue_number,
            gh=gh_mod,
            repo=repo,
            branch=branch,
            run_id=run_id,
            outcome="SUBPROCESS_FAIL",
            reason=f"head_sha failed: {exc}",
        )

    try:
        if is_pr_update:
            # Reuse the existing PR's branch. Fetch the ref from origin
            # (gh repo clone created the `origin` remote with the
            # PAT-credentialled URL) then checkout WITHOUT ``-b`` so we
            # land on the existing tip.
            git_mod.fetch_branch(clone_dir, branch)
            git_mod.checkout_existing_branch(clone_dir, branch)
        else:
            git_mod.checkout_new_branch(clone_dir, branch)
        tick_start_sha = git_mod.head_sha(clone_dir)
    except Exception as exc:  # noqa: BLE001
        logger.warning("coder.branch_failed", extra={"error": str(exc)})
        _finalize_meta()
        return _on_failure(
            state_mod=state,
            issue_number=issue_number,
            gh=gh_mod,
            repo=repo,
            branch=branch,
            run_id=run_id,
            outcome="SUBPROCESS_FAIL",
            reason=f"branch checkout failed: {exc}",
        )

    # Persist the head this tick STARTED the fix from so a LATER tick can
    # detect a stale-feedback repeat (Phase CV Step 4 / #196). Written here
    # -- right after checkout, before any subprocess -- so it is durable even
    # if the run crashes, and so the no_diff finalize below can annotate it.
    try:
        handle.update_meta({"tick_start_sha": tick_start_sha})
    except OSError as exc:
        logger.warning("coder.tick_start_sha_persist_failed", extra={"error": str(exc)})

    # Phase CV Step 4 -- stale-feedback skip (#196). On a fix-pr whose head is
    # UNCHANGED since a prior coder attempt that produced no_diff, the
    # validator (idempotent on head SHA) posted no new feedback, so
    # re-dispatching the coder would run against byte-identical input and
    # produce the same no_diff -- burning the final fix attempt on guaranteed
    # no-progress work. Detect that BEFORE spending a coder subprocess and
    # escalate to needs-human instead. First implement, first fix on a fresh
    # head, and a fix on a CHANGED head are all unaffected (see
    # ``_prior_no_diff_attempt_on_head`` for why the signal is correct).
    if is_pr_update and _prior_no_diff_attempt_on_head(
        config.runs_dir, issue_number, tick_start_sha, current_run_id=run_id
    ):
        _finalize_meta()
        return _skip_stale_fix(
            state_mod=state,
            issue_number=issue_number,
            gh=gh_mod,
            repo=repo,
            branch=branch,
            run_id=run_id,
            head_sha=tick_start_sha,
            pr_number=existing_pr_number,
        )

    # Step 3: label transition factory:accepted -> factory:in-progress
    # (add destination FIRST so we never end up unlabeled).
    try:
        gh_mod.add_label(repo, issue_number, labels.IN_PROGRESS)
        state.record_label_transition(
            issue_number,
            op="add",
            label=labels.IN_PROGRESS,
            role="coder",
            run_id=run_id,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("coder.in_progress_add_failed", extra={"error": str(exc)})
    try:
        gh_mod.remove_label(repo, issue_number, labels.ACCEPTED)
        state.record_label_transition(
            issue_number,
            op="remove",
            label=labels.ACCEPTED,
            role="coder",
            run_id=run_id,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("coder.accepted_remove_failed", extra={"error": str(exc)})

    # Step 4: build prompt (governance read from clone, NOT via gh API).
    # On the fix-pr branch-reuse path, fetch the most recent actionable
    # critic verdict from the existing PR's conversation comments and
    # inject the parsed VERDICT/REASON into the prompt. Without this, the
    # coder retries with the same prompt as a fresh implement attempt and
    # has no awareness of why prior attempts were rejected -- the
    # structural root cause of the M1+Gen-1 non-convergent retry loops
    # (R1 of Phase 1.8). The ``<critic-feedback>`` wrapper in
    # ``build_prompt`` and the structured-output-only contract in
    # ``_fetch_prior_critic_feedback`` together contain the prompt-
    # injection blast radius (workspace rule
    # ``feedback_external_content_prompt_injection``).
    prior_critic_feedback = ""
    if is_pr_update and existing_pr_number is not None:
        prior_critic_feedback = _fetch_prior_critic_feedback(gh_mod, repo, existing_pr_number)
    mission_md, rules_md, claude_md = _read_governance(clone_dir)
    prompt = build_prompt(
        issue_number,
        issue_body,
        mission_md,
        rules_md,
        claude_md,
        prior_critic_feedback=prior_critic_feedback,
    )

    # H1: persist the prompt under prompts/coder.txt BEFORE the
    # subprocess invocation so we have it durably even if claude crashes.
    try:
        handle.write_prompt("coder", prompt)
    except OSError as exc:
        logger.warning("coder.run_dir_prompt_write_failed", extra={"error": str(exc)})

    # Step 5: invoke claude (Phase M Step M0: routed through ModelClient).
    # Phase OSS Step 12.5 (M5 wiring): resolve the coder model from the
    # active harness ``models.toml`` (``harness checkout v3`` routes the
    # coder to the open agentic adapter) instead of hardcoding;
    # ``_CODER_ASSIGNMENT`` is the CURRENT=v1 / fallback default.
    # Iter-2 H1: see triage.py for the rationale -- ``runner_module``
    # was removed from the Protocol; tests that inject ``runner=`` get
    # threaded through by temporarily rebinding the module-level
    # ``anthropic_cli._default_runner`` for the duration of the call.
    assignment = harness.resolve_assignment("coder", _CODER_ASSIGNMENT)
    # Allow models.toml to push the coder timeout higher (e.g. the llamacpp
    # cold-swap load). Mirrors triage.py / retro.py: read ``params.timeout_s``
    # from the resolved harness assignment, falling back to ``CODER_TIMEOUT_S``
    # (the anthropic_cli adapter ignores extra params, so CURRENT=v1 keeps 1200).
    timeout_s = int(assignment.params.get("timeout_s", CODER_TIMEOUT_S))
    model_client = get_client(assignment)
    _saved_runner = _anthropic_cli._default_runner
    if runner is not None:
        _anthropic_cli._default_runner = runner_mod
    try:
        result = model_client.invoke(
            "coder",
            prompt,
            assignment=assignment,
            cwd=clone_dir,
            timeout_s=timeout_s,
            run_dir=handle,
            claude_bin=config.claude_bin,
        )
    finally:
        _anthropic_cli._default_runner = _saved_runner
    _persist_run_artifacts(run_cwd, prompt)

    # Cost-record BEFORE the success/failure branch so the ledger sees
    # this role-call regardless of how the rest of the workflow exits.
    if cost_ledger is not None and result.token_usage is not None:
        try:
            cost_ledger.record(  # type: ignore[attr-defined]
                role="coder",
                run_id=run_id,
                usage=result.token_usage,
                iteration_id=iteration_id,
                provider=assignment.provider,
                model_id=assignment.model_id,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("coder.cost_record_failed", extra={"error": str(exc)})

    if result.exit_code != 0 or result.killed:
        _finalize_meta(
            exit_code=result.exit_code,
            killed=result.killed,
            duration_s=result.duration_s,
        )
        return _on_failure(
            state_mod=state,
            issue_number=issue_number,
            gh=gh_mod,
            repo=repo,
            branch=branch,
            run_id=run_id,
            outcome="SUBPROCESS_FAIL",
            reason=(
                f"claude exited with code {result.exit_code}"
                + (" (killed by timeout)" if result.killed else "")
            ),
        )

    # Step 6.4: auto-format the coder's worktree changes so the validator's
    # ruff gates pass. Open coders write correct-but-unformatted Python; the
    # claude path is already committed+clean here so this no-ops. Best-effort
    # + fail-open, and runs BEFORE commit_all so the formatted version is what
    # gets committed + gated. (Phase OSS v4 re-soak, PR #149 -- blocker T3.)
    _autoformat_changed_py(clone_dir, git_mod)

    # Step 6.5: commit the coder's work BEFORE the diff / size / protected-
    # file guardrails below. The open agentic adapters (ollama_agentic) write
    # files via write_file but never run git, so their work sits UNCOMMITTED
    # -- unlike the claude CLI, which self-commits (this is then a clean-tree
    # no-op). Committing here is load-bearing for CORRECTNESS, not just push:
    # the no-diff check (`diff --stat <base>`, untracked-blind) and the size /
    # protected-files validation (`diff <base> HEAD`, commit-based) would BOTH
    # be blind to uncommitted work -- a greenfield (all-new-files) seed would
    # false-trip no_diff, and the protected-files allowlist would be silently
    # bypassed. Committing first makes all three guardrails see the real
    # change set. (Phase OSS open-model re-soak, issue #114.)
    try:
        committed = git_mod.commit_all(
            clone_dir,
            message=f"factory(coder): issue #{issue_number} ({run_id})",
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("coder.commit_failed", extra={"error": str(exc)})
        _finalize_meta(
            exit_code=result.exit_code,
            killed=result.killed,
            duration_s=result.duration_s,
        )
        return _on_failure(
            state_mod=state,
            issue_number=issue_number,
            gh=gh_mod,
            repo=repo,
            branch=branch,
            run_id=run_id,
            outcome="PUSH_FAIL",
            reason=f"git commit failed: {exc}",
            pr_number=existing_pr_number,
        )
    logger.info("coder.committed_worktree committed=%s run_id=%s", committed, run_id)

    # H3 Invariant 2: post-coder diff non-empty. Catches the substrate-bug
    # #3 pattern (coder couldn't write files because the claude CLI
    # auto-rejected the Write tool permission prompt in non-interactive
    # context; the subprocess succeeded but returned prose). Iteration-2
    # HIGH-1: this check uses ``tick_start_sha`` (per-tick delta) by
    # design -- the invariant asks "did THIS tick's claude produce any
    # work?", not "is there cumulative work on this PR vs master?".
    try:
        diff_stat = git_mod.diff_stat_against_base(clone_dir, tick_start_sha)
    except Exception as exc:  # noqa: BLE001
        logger.warning("coder.diff_stat_failed", extra={"error": str(exc)})
        diff_stat = ""
    if not diff_stat.strip():
        logger.warning(
            "coder.no_diff",
            extra={
                "issue_number": issue_number,
                "run_id": run_id,
                "branch": branch,
                "tick_start_sha": tick_start_sha,
                "provider": assignment.provider,
                "model_id": assignment.model_id,
            },
        )
        # Persist the marker so a LATER tick's stale-feedback skip can prove
        # THIS run left the tip unchanged (Phase CV Step 4 / #196), plus the
        # agentic loop's actual stop reason for forensics (Phase CV Step 4 /
        # #196 no_diff diagnostic).
        try:
            handle.update_meta({"coder_no_diff": True})
        except OSError as exc:
            logger.warning("coder.no_diff_marker_persist_failed", extra={"error": str(exc)})
        _persist_no_diff_diagnostic(run_cwd, assignment, tick_start_sha, result)
        _finalize_meta(
            exit_code=result.exit_code,
            killed=result.killed,
            duration_s=result.duration_s,
        )
        return _on_failure(
            state_mod=state,
            issue_number=issue_number,
            gh=gh_mod,
            repo=repo,
            branch=branch,
            run_id=run_id,
            outcome="SUBPROCESS_FAIL",
            reason=_no_diff_reason(assignment, tick_start_sha),
            pr_number=existing_pr_number,
        )

    # Step 6: validate diff. Iteration-2 HIGH-1: measure cumulative diff
    # against master, not against the tick-start sha -- otherwise a PR
    # can grow unboundedly across N fix-pr retries while each per-tick
    # increment stays under the PR_SIZE_CAP_LINES cap.
    try:
        verdict, reason = _validate_diff(git_mod, clone_dir, master_sha)
    except Exception as exc:  # noqa: BLE001
        logger.warning("coder.validate_failed", extra={"error": str(exc)})
        _finalize_meta(
            exit_code=result.exit_code,
            killed=result.killed,
            duration_s=result.duration_s,
        )
        return _on_failure(
            state_mod=state,
            issue_number=issue_number,
            gh=gh_mod,
            repo=repo,
            branch=branch,
            run_id=run_id,
            outcome="SUBPROCESS_FAIL",
            reason=f"validation introspection failed: {exc}",
            pr_number=existing_pr_number,
        )

    if verdict != "OK":
        _finalize_meta(
            exit_code=result.exit_code,
            killed=result.killed,
            duration_s=result.duration_s,
        )
        return _on_failure(
            state_mod=state,
            issue_number=issue_number,
            gh=gh_mod,
            repo=repo,
            branch=branch,
            run_id=run_id,
            outcome=verdict,
            reason=reason,
            pr_number=existing_pr_number,
        )

    # Step 7: push + open PR. On the fix-pr branch-reuse path we
    # force-with-lease the existing branch and SKIP create_pr.
    try:
        git_mod.push_branch(clone_dir, branch, force_with_lease=is_pr_update)
    except Exception as exc:  # noqa: BLE001
        logger.warning("coder.push_failed", extra={"error": str(exc)})
        _finalize_meta(
            exit_code=result.exit_code,
            killed=result.killed,
            duration_s=result.duration_s,
        )
        return _on_failure(
            state_mod=state,
            issue_number=issue_number,
            gh=gh_mod,
            repo=repo,
            branch=branch,
            run_id=run_id,
            outcome="PUSH_FAIL",
            reason=f"git push failed: {exc}",
            pr_number=existing_pr_number,
        )

    if existing_pr_number is not None:
        pr_number = existing_pr_number
    else:
        try:
            pr_number = gh_mod.create_pr(
                repo,
                head=branch,
                base="master",
                title=_pr_title(issue_title),
                body=_pr_body(issue_number, run_id, repo),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("coder.create_pr_failed", extra={"error": str(exc)})
            _finalize_meta(
                exit_code=result.exit_code,
                killed=result.killed,
                duration_s=result.duration_s,
            )
            return _on_failure(
                state_mod=state,
                issue_number=issue_number,
                gh=gh_mod,
                repo=repo,
                branch=branch,
                run_id=run_id,
                outcome="PUSH_FAIL",
                reason=f"gh pr create failed: {exc}",
            )

    # Step 8: label transition to factory:needs-review.
    # The orchestrator's validate selection (orchestrator.py _select_action)
    # and the validator's _apply_labels both operate on the PR's labels, not
    # the issue's. Tier 2 testing 2026-05-13 surfaced that labeling the issue
    # left the orchestrator's `gh pr list --label factory:needs-review` query
    # empty forever — validator was never dispatched. Fix: label the PR.
    # Add destination FIRST so we never end up unlabeled.
    try:
        gh_mod.add_label(repo, pr_number, labels.NEEDS_REVIEW)
        state.record_label_transition(
            pr_number,
            op="add",
            label=labels.NEEDS_REVIEW,
            role="coder",
            run_id=run_id,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("coder.needs_review_add_failed", extra={"error": str(exc)})
    if is_pr_update:
        # Bug #50 PR-update path: drop factory:needs-fix from the PR
        # AFTER adding factory:needs-review so the picker never sees the
        # PR unlabeled. (The orchestrator's fix-pr picker would otherwise
        # keep re-dispatching this same PR.) The issue's
        # factory:in-progress is NOT removed here -- it was never added
        # for a pure fix-pr retry (the picker dispatches off the PR
        # label, not the issue label).
        try:
            gh_mod.remove_label(repo, pr_number, labels.NEEDS_FIX)
            state.record_label_transition(
                pr_number,
                op="remove",
                label=labels.NEEDS_FIX,
                role="coder",
                run_id=run_id,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("coder.needs_fix_remove_failed", extra={"error": str(exc)})
    else:
        try:
            gh_mod.remove_label(repo, issue_number, labels.IN_PROGRESS)
            state.record_label_transition(
                issue_number,
                op="remove",
                label=labels.IN_PROGRESS,
                role="coder",
                run_id=run_id,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("coder.in_progress_remove_failed", extra={"error": str(exc)})

    try:
        if is_pr_update:
            gh_mod.comment(
                repo,
                issue_number,
                _format_pr_updated_comment(pr_number, branch, run_id),
            )
        else:
            gh_mod.comment(
                repo,
                issue_number,
                _format_pr_opened_comment(pr_number, branch, run_id),
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("coder.pr_opened_comment_failed", extra={"error": str(exc)})

    _finalize_meta(
        exit_code=result.exit_code,
        killed=result.killed,
        duration_s=result.duration_s,
    )
    return CoderResult(
        outcome="PR_UPDATED" if is_pr_update else "PR_OPENED",
        pr_number=pr_number,
        branch=branch,
        run_id=run_id,
        fix_attempts=state.get_fix_attempts(issue_number)
        if hasattr(state, "get_fix_attempts")
        else 0,
        reason="PR updated successfully" if is_pr_update else "PR opened successfully",
    )
