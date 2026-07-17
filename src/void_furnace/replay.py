"""Offline critic replay framework (Phase 1.8 Step R7).

Iterating on the critic prompt today requires shipping a change and
running a full factory iteration -- $5+ Claude credits per cycle. R7
collapses that into one CLI call: fetch a captured PR's diff + linked
issue body via ``gh``, invoke the critic role with a (possibly modified)
prompt template against the captured inputs, and print the new verdict
alongside whatever the validator already posted to the PR.

Holdout invariant (KDD-2 -- LOAD-BEARING):

  - Replay invokes the critic with the SAME six-input shape that
    :func:`holdout.build_critic_prompt` enforces structurally (issue
    body, diff, pytest output, ui-smoke output, ci status, gates). The
    operator-supplied prompt template path is treated as the new
    critic.md candidate; only the six slot names are substituted. Other
    fields (pytest/ui-smoke/ci status/gates) come from the captured PR
    metadata where available, else empty strings -- replay is offline
    and does NOT re-run the target's gate commands.
  - Replay NEVER posts a comment, NEVER applies a label, NEVER mutates
    ``prompts/critic.md``. The on-disk template lives wherever the
    operator points ``--prompt`` at; replay reads it but does not write.
  - The replayed critic invocation IS recorded in
    ``cost_ledger.jsonl`` so the operator can audit replay spend via
    the R2 forensics CLI. Rows are tagged ``role="critic-replay"`` so
    aggregator queries can exclude them from per-iteration aggregates
    (replays are out-of-band experimentation, not iteration work).

No PR-write side effects: the read-only contract is the whole point.
A replay that mutated the PR would force the operator to clean up and
defeat the iteration-cost reduction.
"""

from __future__ import annotations

import argparse
import logging
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

from ulid import ULID

from void_furnace import github as github_module
from void_furnace import harness, subprocess_runner
from void_furnace.config import Config
from void_furnace.cost import CostLedger
from void_furnace.critic_parse import CriticVerdict, parse_critic_comment
from void_furnace.holdout import _GATES_SLOT, _render_gates
from void_furnace.models import RoleAssignment, get_client
from void_furnace.models import anthropic_cli as _anthropic_cli

# Phase OSS Step 12.5 (M5 model-routing wiring): FALLBACK for
# ``harness.resolve_assignment("replay", ...)``. The replay path reads
# the active harness's replay row (CURRENT=v1 pins
# anthropic_cli/claude-sonnet-4-6 -- this constant exactly); ``harness
# checkout v3`` routes replay to its open model. The replay role is
# distinct from validator (out-of-band experimentation, not an iteration
# step).
_REPLAY_ASSIGNMENT = RoleAssignment(
    provider="anthropic_cli", model_id="claude-sonnet-4-6", params={}
)

logger = logging.getLogger(__name__)


# Mirrors validator.VALIDATOR_TIMEOUT_S; replay invokes the same critic
# subprocess shape, so the cap is identical.
REPLAY_TIMEOUT_S = 600

# Role tag used in the cost-ledger row so downstream aggregators can
# distinguish replay invocations from production critic invocations.
# Keep this constant in one place so test assertions key off the same
# string the CLI emits.
REPLAY_ROLE = "critic-replay"


# ----------------------------------------------------------------------
# Prompt construction
# ----------------------------------------------------------------------


def _default_prompt_path() -> Path:
    """Return the absolute path to the bundled ``prompts/critic.md``.

    Resolves relative to ``replay.py``'s own location so the path is
    stable regardless of cwd. Used when ``--prompt`` is omitted.
    """
    return Path(__file__).parent / "prompts" / "critic.md"


def build_prompt_from_template(
    template_path: Path,
    *,
    issue_body: str,
    diff: str,
    pytest_output: str = "",
    ui_smoke_output: str = "",
    ci_status: str = "",
    gates: list[str] | None = None,
) -> str:
    """Substitute the six critic-prompt slots into ``template_path``.

    Mirrors :func:`holdout.build_critic_prompt` but reads the template
    from an arbitrary path on disk so the operator can A/B a candidate
    critic.md without modifying the in-tree copy. The same six (and
    only six) slot names are substituted:

        {issue_body}, {diff}, {pytest_output}, {ui_smoke_output},
        {ci_status}, {gates_listed}

    Keyword-only so call sites stay unambiguous; the validator's hold-
    out signature works the same way. Note that this function does NOT
    enforce the holdout invariant structurally -- a hand-edited template
    that introduces a new ``{coder_transcript}`` slot would substitute
    nothing (the slot is undefined) but also wouldn't raise. The
    contract is: only the six slots above are substituted; any other
    ``{xxx}`` text in the template is left literal in the rendered
    prompt.
    """
    if not template_path.exists():
        raise FileNotFoundError(f"replay prompt template not found: {template_path}")
    template = template_path.read_text(encoding="utf-8")
    gates_list = gates if gates is not None else []
    rendered = template
    rendered = rendered.replace("{issue_body}", issue_body)
    rendered = rendered.replace("{diff}", diff)
    rendered = rendered.replace("{pytest_output}", pytest_output)
    rendered = rendered.replace("{ui_smoke_output}", ui_smoke_output)
    rendered = rendered.replace("{ci_status}", ci_status)
    rendered = rendered.replace(_GATES_SLOT, _render_gates(gates_list))
    return rendered


# ----------------------------------------------------------------------
# Linked-issue resolution
# ----------------------------------------------------------------------


def _resolve_linked_issue_body(
    gh: ModuleType,
    repo: str,
    pr_view: dict[str, Any],
) -> tuple[str | None, int | None]:
    """Resolve ``(issue_body, issue_number)`` from a PR view's closing refs.

    Mirrors :func:`workflows.validator._resolve_linked_issue` -- on
    replay we want the SAME spec the production critic would have seen,
    which means the linked issue body, NOT the PR description. If no
    linked issue can be resolved, the caller must fall back to a
    placeholder string (we print a warning rather than crash; the
    operator may want to replay an orphan PR for debug).
    """
    refs = pr_view.get("closingIssuesReferences") or []
    if not isinstance(refs, list):
        return (None, None)
    for ref in refs:
        if not isinstance(ref, dict):
            continue
        num = ref.get("number")
        if not isinstance(num, int) or isinstance(num, bool):
            continue
        try:
            issue = gh.get_issue(repo, num)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "replay.linked_issue_fetch_failed",
                extra={"issue": num, "error": str(exc)},
            )
            continue
        body = issue.get("body")
        if isinstance(body, str):
            return (body, num)
    return (None, None)


# ----------------------------------------------------------------------
# Original verdict extraction
# ----------------------------------------------------------------------


def _original_verdict_for_pr(
    comments: list[dict[str, Any]],
    head_sha: str,
) -> CriticVerdict | None:
    """Find the most recent validator-posted verdict comment.

    Iterates comments newest-first (by ``createdAt``) and returns the
    first one whose body parses as a non-failure ``CriticVerdict``.
    Pure parse failures (no ``VERDICT:`` marker) are silently skipped
    -- they're almost certainly non-validator chatter (GitHub-Actions
    status, human review, etc.).

    Returns ``None`` if no parseable verdict comment exists.
    """
    sorted_comments = sorted(
        (c for c in comments if isinstance(c, dict)),
        key=lambda c: c.get("createdAt") or "",
        reverse=True,
    )
    for c in sorted_comments:
        body = c.get("body")
        if not isinstance(body, str) or "VERDICT" not in body.upper():
            continue
        created = c.get("createdAt") or ""
        if not isinstance(created, str):
            created = ""
        verdict = parse_critic_comment(body, head_sha=head_sha, posted_at=created)
        if verdict.reason == "parse_failure":
            continue
        return verdict
    return None


# ----------------------------------------------------------------------
# Comparison rendering
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class ReplayComparison:
    """Side-by-side comparison of the original verdict + the replay verdict.

    Fields surfaced verbatim in the CLI's stdout (the operator reads
    this; downstream parsing is not a goal). ``agreement`` is a short
    human label (``"AGREE"`` / ``"OUTCOME CHANGED"`` / etc.) so a quick
    grep can spot replays where the new prompt diverged from the
    production verdict.
    """

    original: CriticVerdict | None
    replay: CriticVerdict
    agreement: str  # AGREE | OUTCOME CHANGED | NO ORIGINAL


def _classify_agreement(
    original: CriticVerdict | None,
    replay: CriticVerdict,
) -> str:
    if original is None:
        return "NO ORIGINAL"
    if original.verdict == replay.verdict:
        return "AGREE"
    return f"OUTCOME CHANGED ({original.verdict} -> {replay.verdict})"


def _render_comparison(
    pr_number: int,
    head_sha: str,
    diff_stats_line: str,
    comparison: ReplayComparison,
    prompt_path: Path,
    cost_usd: float,
) -> str:
    """Render the side-by-side report printed to stdout.

    Stable text format -- the operator reads it directly; we don't
    parse it elsewhere. Keep it short (the operator iterates fast).
    """
    out: list[str] = []
    out.append(f"REPLAY PR #{pr_number}")
    out.append(f"  head SHA: {head_sha[:12] if head_sha else '(unknown)'}")
    out.append(f"  diff: {diff_stats_line}")
    out.append(f"  prompt template: {prompt_path}")
    out.append(f"  replay cost (usd_signal): ${cost_usd:.4f}")
    out.append("")

    if comparison.original is None:
        out.append("ORIGINAL VERDICT: <no validator comment found on PR>")
    else:
        orig = comparison.original
        out.append(f"ORIGINAL VERDICT: {orig.verdict}")
        out.append(f"  posted_at: {orig.posted_at or '(unknown)'}")
        out.append(f'  reason: "{orig.reason}"')
    out.append("")

    rep = comparison.replay
    out.append(f"REPLAY VERDICT:   {rep.verdict}")
    out.append(f'  reason: "{rep.reason}"')
    out.append("")

    out.append(f"AGREEMENT: {comparison.agreement}")
    if (
        comparison.original is not None
        and comparison.original.verdict == comparison.replay.verdict
        and comparison.original.reason != comparison.replay.reason
    ):
        out.append("REASON DIFF (original -> replay):")
        out.append(f"  - {comparison.original.reason}")
        out.append(f"  + {comparison.replay.reason}")
    return "\n".join(out) + "\n"


def _count_diff_lines(diff_text: str) -> tuple[int, int, int]:
    """Return ``(insertions, deletions, files)`` from a unified-diff body.

    Duplicated from :mod:`forensics` to keep replay free of a back-
    coupling to a CLI peer. Trivial enough that the small drift surface
    isn't worth a new shared module.
    """
    insertions = 0
    deletions = 0
    files = 0
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            files += 1
            continue
        if line.startswith("+++") or line.startswith("---"):
            continue
        if line.startswith("+"):
            insertions += 1
        elif line.startswith("-"):
            deletions += 1
    return (insertions, deletions, files)


# ----------------------------------------------------------------------
# Public entry points
# ----------------------------------------------------------------------


def run_replay(
    config: Config,
    pr_number: int,
    *,
    prompt_path: Path | None = None,
    repo: str | None = None,
    gh: ModuleType | None = None,
    runner: ModuleType | None = None,
    cost_ledger: CostLedger | None = None,
) -> tuple[str, ReplayComparison]:
    """Run one replay end-to-end. Returns ``(report_text, comparison)``.

    Pure function over its kwargs (modulo cost-ledger side effects):
    the CLI wrapper calls this and prints the report. Tests inject
    ``gh`` / ``runner`` / ``cost_ledger`` to keep network + claude
    subprocess out of the picture.

    Read-only contract (LOAD-BEARING): NO ``gh.comment``, NO
    ``gh.add_label``, NO ``gh.remove_label`` calls anywhere on this
    code path. Test
    :func:`tests.test_replay.test_replay_does_not_post_comment`
    enforces the invariant via a recording fake-gh.
    """
    gh_mod = gh or github_module
    runner_mod = runner or subprocess_runner
    effective_repo = repo if isinstance(repo, str) and repo else config.target_repo
    effective_prompt = prompt_path if prompt_path is not None else _default_prompt_path()

    # 1. PR metadata.
    pr_view = gh_mod.get_pr_view(effective_repo, pr_number)
    head_sha_raw = pr_view.get("headRefOid")
    head_sha = head_sha_raw if isinstance(head_sha_raw, str) else ""

    # 2. Linked-issue spec.
    issue_body, linked_issue_number = _resolve_linked_issue_body(gh_mod, effective_repo, pr_view)
    if issue_body is None:
        logger.warning(
            "replay.no_linked_issue",
            extra={"pr": pr_number},
        )
        issue_body = (
            "(no linked issue resolved; replay running with empty spec -- "
            "the operator is iterating on prompt mechanics, not on a real "
            "PASS/NEEDS_FIX/REJECT signal)"
        )

    # 3. Diff.
    diff = gh_mod.get_pr_diff(effective_repo, pr_number)

    # 4. Existing comments + original verdict.
    comments = gh_mod.get_pr_comments(effective_repo, pr_number)
    original_verdict = _original_verdict_for_pr(comments, head_sha)

    # 5. Build prompt + invoke critic.
    prompt = build_prompt_from_template(
        effective_prompt,
        issue_body=issue_body,
        diff=diff,
        # Replay is offline: we do NOT re-run the target's gate commands.
        # These slots stay empty so the critic sees the same shape but
        # without stale gate output. Operators iterating on coder.md /
        # critic.md typically care about the issue+diff axis anyway.
        pytest_output="",
        ui_smoke_output="",
        ci_status="(replay: ci status not re-fetched)",
        gates=[],
    )
    run_id = str(ULID())
    cwd = config.runs_dir / run_id
    cwd.mkdir(parents=True, exist_ok=True)
    # Phase M Step M0: route through ModelClient.
    # Phase OSS Step 12.5 (M5 wiring): resolve the replay model from the
    # active harness ``models.toml`` replay row instead of hardcoding;
    # ``_REPLAY_ASSIGNMENT`` is the CURRENT=v1 / fallback default.
    # Iter-2 H1: see workflows/triage.py for the rationale -- runner_module
    # was removed from the Protocol; the ``runner=`` kwarg gets threaded
    # through by temporarily rebinding ``anthropic_cli._default_runner``.
    assignment = harness.resolve_assignment("replay", _REPLAY_ASSIGNMENT)
    model_client = get_client(assignment)
    _saved_runner = _anthropic_cli._default_runner
    if runner is not None:
        _anthropic_cli._default_runner = runner_mod
    try:
        result = model_client.invoke(
            REPLAY_ROLE,
            prompt,
            assignment=assignment,
            cwd=cwd,
            timeout_s=REPLAY_TIMEOUT_S,
            claude_bin=config.claude_bin,
        )
    finally:
        _anthropic_cli._default_runner = _saved_runner

    # 6. Record cost (tagged "critic-replay" so aggregator queries can
    # exclude replays from per-iteration aggregates -- replay is out-
    # of-band experimentation, not iteration work).
    cost_row: dict[str, Any] | None = None
    if result.token_usage is not None:
        if cost_ledger is None:
            cost_ledger = CostLedger(
                config.cost_ledger_path,
                config.runs_dir,
                config.daily_budget_usd,
            )
        try:
            cost_row = cost_ledger.record(
                role=REPLAY_ROLE,
                run_id=run_id,
                usage=result.token_usage,
                provider=assignment.provider,
                model_id=assignment.model_id,
            )
        except Exception as exc:  # noqa: BLE001 -- cost record is bookkeeping
            logger.warning("replay.cost_record_failed", extra={"error": str(exc)})

    cost_usd = float(cost_row.get("usd_signal", 0.0)) if isinstance(cost_row, dict) else 0.0

    # 7. Parse the replay verdict. Use parse_critic_comment so the
    # parser is byte-identical to the production-side parser the
    # original verdict came from -- no asymmetric parsing between
    # ORIGINAL + REPLAY columns of the comparison.
    replay_verdict = parse_critic_comment(
        result.stdout,
        head_sha=head_sha,
        posted_at="(replay)",
    )

    # 8. Compare + render.
    comparison = ReplayComparison(
        original=original_verdict,
        replay=replay_verdict,
        agreement=_classify_agreement(original_verdict, replay_verdict),
    )
    insertions, deletions, files = _count_diff_lines(diff)
    diff_stats_line = f"+{insertions}/-{deletions} across {files} files"
    if linked_issue_number is not None:
        diff_stats_line += f"  (linked issue #{linked_issue_number})"
    report = _render_comparison(
        pr_number=pr_number,
        head_sha=head_sha,
        diff_stats_line=diff_stats_line,
        comparison=comparison,
        prompt_path=effective_prompt,
        cost_usd=cost_usd,
    )
    return (report, comparison)


def cmd_replay(args: argparse.Namespace) -> int:
    """``void_furnace replay <pr-number> [--prompt PATH] [--repo OWNER/NAME]``.

    Exit codes:
      - 0 on success (report printed; the replay verdict itself may be
        PASS or NEEDS_FIX or REJECT -- the CLI is a tool for the
        operator, not a CI gate).
      - 1 on a configuration / fetch error (e.g. prompt file missing,
        ``gh`` unreachable, PR not found). Stderr carries the reason.
    """
    config = Config.from_env()
    config.ensure_dirs()
    prompt_path: Path | None = (
        Path(args.prompt) if isinstance(args.prompt, str) and args.prompt else None
    )
    repo: str | None = args.repo if isinstance(args.repo, str) and args.repo else None
    try:
        report, _comparison = run_replay(
            config,
            int(args.pr_number),
            prompt_path=prompt_path,
            repo=repo,
        )
    except FileNotFoundError as exc:
        print(f"replay error: {exc}", flush=True)
        return 1
    except Exception as exc:  # noqa: BLE001 -- top-level CLI safety net
        print(f"replay error: {exc}", flush=True)
        return 1
    print(report, end="")
    return 0
