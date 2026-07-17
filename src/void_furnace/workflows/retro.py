"""Phase 1.8 R6: automated retro role.

Fires automatically at iteration end (via ``main.cmd_iteration_end``)
after the aggregate + score have been computed. Reads:

  - Iteration aggregate row (from :class:`IterationsLedger`)
  - Seed-issue list (from ``State.iteration_get``)
  - Per-issue ``label_transitions`` rows (loop history)
  - Per-issue ``cost_ledger.jsonl`` rows
  - Per-issue parsed critic verdicts (from PR conversation comments,
    via R2's ``critic_parse.parse_critic_comment``)
  - Per-issue ``escalation_reasons`` rows (from R4)

... and synthesizes a structured ``iteration-aggregates/<id>/retro.md``
via R5's :func:`subprocess_runner.run_role_local` (Ollama, free model).

Failure semantics -- the retro is BEST-EFFORT observability around an
already-sealed iteration:

  - ``LocalModelUnavailable`` (Ollama missing / model not pulled) ->
    write a minimal ``retro_skipped.md`` artifact + log WARNING +
    append a SKIPPED row to ``telemetry/retros.jsonl``. Return
    ``RetroResult(outcome="SKIPPED_OLLAMA_UNAVAILABLE", ...)`` -- the
    caller (``cmd_iteration_end``) MUST NOT raise on this path.
  - Subprocess exits non-zero or returns empty -> write the partial
    transcript-shaped ``retro.md`` we got back so the operator at
    least sees what happened, append a FAILED row, return
    ``RetroResult(outcome="FAILED", ...)``.

Security: per workspace rule ``feedback_external_content_prompt_injection``,
PR comment bodies are external content. We render ONLY the parsed
``CriticVerdict.verdict`` + a sanitized ``CriticVerdict.reason`` into
the prompt -- never raw comment bodies. The same HTML-bracket-escape
defence-in-depth used by ``workflows.coder._sanitize_reason`` applies
here.

Holdout: this module never reads the critic prompt template and never
constructs a critic input. Parsing already-posted PR verdict comments
post-facto is safe (KDD-2).
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any, Literal

from void_furnace import github as github_module
from void_furnace import harness, labels, subprocess_runner
from void_furnace.config import Config
from void_furnace.critic_parse import CriticVerdict, parse_critic_comment
from void_furnace.iterations import IterationAggregates, IterationsLedger
from void_furnace.models import RoleAssignment, get_client
from void_furnace.models import ollama as _ollama
from void_furnace.state import State
from void_furnace.subprocess_runner import LocalModelUnavailable
from void_furnace.types import RoleResult

logger = logging.getLogger(__name__)


RetroOutcome = Literal["COMPLETE", "SKIPPED_OLLAMA_UNAVAILABLE", "FAILED"]


# Mirror of ``workflows.coder.VALIDATOR_MARKER_TOKEN`` -- only comments
# bearing the validator's HTML marker are treated as critic verdicts
# (primary defence per R1's iter-2 hardening). Random contributor
# comments + forged ``VERDICT:`` payloads are dropped.
VALIDATOR_MARKER_TOKEN = f"<!-- {labels.VALIDATOR_MARKER_PREFIX}"

# Ollama defaults -- R5's contract. Operator can override the model
# (e.g. for an emergency provider swap during an outage) via the env var
# ``VF_OVERRIDE_RETRO_MODEL`` per Phase M D7. The override value MAY
# include a ``provider:model_id`` form (e.g.
# ``"anthropic_cli:claude-sonnet-4-6"``); when present, this workflow
# parses the prefix and dispatches via :func:`get_client`. When only a
# bare model_id is set (legacy / single-token form), the provider is
# assumed to be ``"ollama"`` and the local-model path is preserved.
#
# Hard rename from the legacy ``VOID_FURNACE_RETRO_MODEL`` env var per
# D7's ``VF_OVERRIDE_<ROLE>_MODEL`` convention (M3, 2026-05-27). No
# backward-compat read of the old name; the override is operator-facing
# config that hadn't been documented externally yet.
DEFAULT_RETRO_MODEL: str = "llama3.1:8b"
_RETRO_OVERRIDE_ENV: str = "VF_OVERRIDE_RETRO_MODEL"

# Phase OSS Step 12.5 (M5 model-routing wiring): FALLBACK for
# ``harness.resolve_assignment("retro", ...)``. The live tick reads the
# active harness's retro row (CURRENT=v1 pins ollama/llama3.1:8b -- this
# constant exactly); ``harness checkout v3`` keeps retro on an open
# ollama model. The ``VF_OVERRIDE_RETRO_MODEL`` env var (below) still
# takes precedence over the harness for emergency provider swaps, and
# the R8 catastrophe path falls back to this constant (the resolver's
# fallback-snapshot guard keeps retro on ollama there rather than the
# fallback ``models.toml``'s anthropic_cli row).
_RETRO_ASSIGNMENT = RoleAssignment(provider="ollama", model_id=DEFAULT_RETRO_MODEL, params={})

# Retro is a short focused summary -- 60s is plenty of head-room for
# llama3.1:8b on operator hardware. Configurable via the keyword in
# case a slower local model is wired in.
DEFAULT_RETRO_TIMEOUT_S: int = 120

# Governance surfaces the model MUST NOT propose changes to. Rendered
# into the prompt's ``{governance_reminders}`` placeholder. Sourced
# from KDD-2 + the Phase 1.8 plan's "Retro proposal NEVER auto-applies"
# section. Adding a new banned surface = add a bullet here.
_GOVERNANCE_REMINDERS: tuple[str, ...] = (
    "`prompts/critic.md` (holdout / KDD-2 -- the critic prompt is "
    "off-limits to autonomous mutation by design)",
    "`src/void_furnace/holdout.py` (the build_critic_prompt signature "
    "is the structural enforcement of KDD-2; any change drifts the "
    "holdout fingerprint test)",
    "any KDD-2 critic-path safety surface (the subprocess_runner's "
    "envelope parser, the validator's reject-bias fallback, the "
    "cost ledger's $0-for-ollama short-circuit)",
    "auto-applying changes (every proposal is operator-reviewed; the "
    "factory may suggest, the operator authorizes)",
)


@dataclass(frozen=True)
class RetroResult:
    """Outcome of one retro workflow invocation.

    ``retro_path`` is the path of the markdown artifact written --
    ``retro.md`` on COMPLETE, ``retro_skipped.md`` on
    SKIPPED_OLLAMA_UNAVAILABLE, ``retro.md`` (best-effort partial)
    on FAILED. Always populated so callers can surface it in a log
    line or a runlog entry.

    ``model`` is the model name we attempted to invoke (``llama3.1:8b``
    by default). Carries through to the telemetry row regardless of
    outcome so an operator scanning retros.jsonl can see which model
    was tried even on the SKIPPED path.

    ``tokens_in`` / ``tokens_out`` come from the parsed Ollama stats
    footer (when present) via :class:`RoleResult.token_usage`. Both
    are ``0`` on the SKIPPED path (no model invocation happened).
    """

    outcome: RetroOutcome
    retro_path: Path
    model: str
    tokens_in: int
    tokens_out: int
    reason: str = ""


def _load_template() -> str:
    """Load the active harness's retro prompt template.

    Phase M Step M5: prompt source moved from
    ``importlib.resources.files("void_furnace.prompts")`` to the active
    ``harness/<version>/prompts/retro.md`` via
    :func:`void_furnace.harness.current`.
    """
    return harness.current().prompt("retro")


def _sanitize_reason(reason: str) -> str:
    """HTML-escape angle brackets in a critic REASON.

    Mirror of ``workflows.coder._sanitize_reason``. The model reads the
    escaped form fine; this is defence-in-depth against a payload that
    forged a validator marker (the marker filter is the primary
    defence) and tries to inject ``<system-reminder>`` tags via the
    REASON field.
    """
    return reason.replace("<", "&lt;").replace(">", "&gt;")


def _summarise_aggregate(
    aggregates: IterationAggregates,
    iteration_row: dict[str, Any],
) -> str:
    """Render the iteration aggregate row as a human-readable bullet list."""
    seed_issues = iteration_row.get("seed_issues") or []
    seed_count = len(seed_issues) if isinstance(seed_issues, list) else 0
    lines = [
        f"- iteration_id: {aggregates.iteration_id}",
        f"- started_at: {iteration_row.get('started_at') or '(unknown)'}",
        f"- ended_at: {iteration_row.get('ended_at') or '(open)'}",
        f"- seed issues ({seed_count}): {seed_issues}",
        f"- wall_clock_s: {aggregates.wall_clock_s:.0f}",
        f"- total_usd_signal: ${aggregates.total_usd_signal:.4f}",
        f"- input_tokens: {aggregates.total_input_tokens}",
        f"- output_tokens: {aggregates.total_output_tokens}",
        f"- cache_read_tokens: {aggregates.total_cache_read_tokens}",
        f"- runs: triage={aggregates.runs_triage} "
        f"coder={aggregates.runs_coder} validator={aggregates.runs_validator}",
        f"- coder_fix_retries_consumed: {aggregates.coder_fix_retries_consumed}",
        f"- role_attempt_dlq_hits: {aggregates.role_attempt_dlq_hits}",
        f"- escalations_needs_human: {aggregates.escalations_needs_human}",
        f"- unkillable_subprocesses: {aggregates.unkillable_subprocesses}",
        f"- tick_count: {aggregates.tick_count} (noop_tick_count={aggregates.noop_tick_count})",
    ]
    return "\n".join(lines)


def _gather_issue_cost(
    cost_rows: list[dict[str, Any]],
    run_to_issue: dict[str, int],
    issue_number: int,
) -> tuple[float, int]:
    """Sum ``usd_signal`` + count rows attributable to ``issue_number``.

    Joins cost-ledger rows with ``runs/<id>/meta.json`` issue_number
    stamps. Returns ``(total_usd, row_count)``.
    """
    total = 0.0
    count = 0
    for row in cost_rows:
        run_id = row.get("run_id")
        if not isinstance(run_id, str):
            continue
        if run_to_issue.get(run_id) != issue_number:
            continue
        signal = row.get("usd_signal")
        if isinstance(signal, int | float) and not isinstance(signal, bool):
            total += float(signal)
        count += 1
    return (total, count)


def _build_run_to_issue_map(runs_dir: Path) -> dict[str, int]:
    """Scan ``runs/<id>/meta.json`` files for the run_id -> issue_number
    mapping. Defensive on partial files; empty dict on missing
    ``runs_dir``.
    """
    out: dict[str, int] = {}
    if not runs_dir.exists():
        return out
    for child in runs_dir.iterdir():
        if not child.is_dir():
            continue
        meta = child / "meta.json"
        if not meta.exists():
            continue
        try:
            data = json.loads(meta.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        issue_number = data.get("issue_number")
        if isinstance(issue_number, int) and not isinstance(issue_number, bool):
            out[child.name] = issue_number
    return out


def _read_cost_ledger(path: Path) -> list[dict[str, Any]]:
    """Tolerant JSONL reader -- matches the cost.py + iterations.py
    convention of skipping malformed lines so a torn write never
    crashes a downstream consumer.
    """
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                rows.append(obj)
    return rows


def _fetch_verdicts_for_issue(
    gh_mod: ModuleType,
    repo: str,
    issue_number: int,
) -> list[CriticVerdict]:
    """Fetch the validator-marked critic verdicts for ``issue_number``.

    Resolves the PR via ``gh.get_pr_for_issue``; if none is open we
    fall back to nothing (the issue may have been escalated before a
    PR was filed, or merged + closed pre-retro). Walks the PR's
    conversation comments in chronological order and keeps every
    comment that:

      - has the validator HTML marker (primary injection defence), AND
      - parses cleanly via :func:`parse_critic_comment` (NOT a
        ``parse_failure`` sentinel).

    Returns the list newest-first so the prompt highlights the most
    recent verdict. On any gh failure we log + return an empty list
    (retro continues with whatever issues did parse).
    """
    try:
        pr = gh_mod.get_pr_for_issue(repo, issue_number)
    except Exception as exc:  # noqa: BLE001 -- gh layer is best-effort
        logger.warning(
            "retro.gh_pr_for_issue_failed",
            extra={"issue_number": issue_number, "error": str(exc)},
        )
        return []
    if not isinstance(pr, dict):
        return []
    pr_number = pr.get("number")
    if not isinstance(pr_number, int) or isinstance(pr_number, bool):
        return []
    try:
        comments = gh_mod.get_pr_comments(repo, pr_number)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "retro.gh_pr_comments_failed",
            extra={"issue_number": issue_number, "pr_number": pr_number, "error": str(exc)},
        )
        return []
    out: list[CriticVerdict] = []
    for comment in comments:
        if not isinstance(comment, dict):
            continue
        body = comment.get("body")
        if not isinstance(body, str):
            continue
        # Primary defence: only validator-posted comments count.
        if VALIDATOR_MARKER_TOKEN not in body:
            continue
        created_at_raw = comment.get("createdAt", "")
        posted_at = created_at_raw if isinstance(created_at_raw, str) else ""
        verdict = parse_critic_comment(body, posted_at=posted_at)
        if verdict.reason == "parse_failure":
            continue
        out.append(verdict)
    out.sort(key=lambda v: v.posted_at, reverse=True)
    return out


def _format_transition(row: dict[str, Any]) -> str:
    """Render one label_transitions row as ``op label by role @ ts``."""
    op = row.get("op", "?")
    label = row.get("label", "?")
    role = row.get("role") or "?"
    ts = row.get("transitioned_at") or "?"
    return f"{op} {label} by {role} @ {ts}"


def _summarise_per_issue(
    *,
    state: State,
    gh_mod: ModuleType,
    config: Config,
    iteration_row: dict[str, Any],
) -> str:
    """Render per-issue blocks: transitions + cost + retries + verdicts + escalations.

    One ``### Issue #<N>`` block per seed issue. Each block carries
    only structured / parsed data; raw comment bodies are NEVER
    embedded (see workspace rule
    ``feedback_external_content_prompt_injection``).
    """
    seed_issues_raw = iteration_row.get("seed_issues") or []
    if not isinstance(seed_issues_raw, list):
        return "(no seed issues recorded)"
    seed_issues: list[int] = [int(i) for i in seed_issues_raw if isinstance(i, int)]
    if not seed_issues:
        return "(no seed issues recorded)"

    cost_rows = _read_cost_ledger(config.cost_ledger_path)
    run_to_issue = _build_run_to_issue_map(config.runs_dir)
    repo = config.target_repo

    blocks: list[str] = []
    for issue_number in seed_issues:
        lines: list[str] = [f"### Issue #{issue_number}"]

        # Label transitions (newest-first, capped so the prompt stays
        # short; a deeply-stuck issue can rack up 20+ rows).
        transitions = state.list_label_transitions(issue_number)
        if transitions:
            lines.append("")
            lines.append("Label history (newest first):")
            for row in transitions[:10]:
                lines.append(f"- {_format_transition(row)}")
            if len(transitions) > 10:
                lines.append(f"- ... ({len(transitions) - 10} older transitions omitted)")
        else:
            lines.append("")
            lines.append("Label history: (no transitions recorded)")

        # Cost attribution.
        cost_usd, role_runs = _gather_issue_cost(cost_rows, run_to_issue, issue_number)
        lines.append("")
        lines.append(f"Cost-to-date: ${cost_usd:.4f} across {role_runs} role runs")

        # Fix attempts (coder retry counter).
        fix_attempts = state.get_fix_attempts(issue_number)
        lines.append(f"Coder fix_attempts: {fix_attempts}")

        # Critic verdicts (structured-only -- never raw bodies).
        verdicts = _fetch_verdicts_for_issue(gh_mod, repo, issue_number)
        if verdicts:
            lines.append("")
            lines.append("Critic verdicts (newest first, structured form only):")
            for v in verdicts[:5]:
                sanitized = _sanitize_reason(v.reason)
                lines.append(f"- VERDICT: {v.verdict} -- REASON: {sanitized}")
            if len(verdicts) > 5:
                lines.append(f"- ... ({len(verdicts) - 5} older verdicts omitted)")
        else:
            lines.append("")
            lines.append("Critic verdicts: (none parsed)")

        # Escalation reasons (R4).
        escalations = state.list_escalation_reasons(issue_number)
        if escalations:
            lines.append("")
            lines.append("Escalation reasons (newest first):")
            for row in escalations[:10]:
                reason = row.get("reason") or "(empty)"
                ts = row.get("recorded_at") or "?"
                lines.append(f"- {reason} @ {ts}")
        else:
            lines.append("")
            lines.append("Escalation reasons: (none recorded)")

        blocks.append("\n".join(lines))

    return "\n\n".join(blocks)


def build_prompt(
    *,
    aggregates: IterationAggregates,
    iteration_row: dict[str, Any],
    per_issue_summary: str,
) -> str:
    """Render the retro prompt with the three placeholder substitutions.

    Uses ``str.replace`` to mirror :func:`workflows.coder.build_prompt`
    -- the template can carry literal braces inside code fences without
    breaking the substitution.
    """
    template = _load_template()
    iteration_summary = _summarise_aggregate(aggregates, iteration_row)
    governance_reminders = "\n".join(f"- {item}" for item in _GOVERNANCE_REMINDERS)
    rendered = template
    rendered = rendered.replace("{iteration_summary}", iteration_summary)
    rendered = rendered.replace("{per_issue_summary}", per_issue_summary)
    rendered = rendered.replace("{governance_reminders}", governance_reminders)
    return rendered


def _append_telemetry(
    retros_path: Path,
    *,
    iteration_id: int,
    outcome: RetroOutcome,
    model: str,
    tokens_in: int,
    tokens_out: int,
) -> None:
    """Append one row to ``telemetry/retros.jsonl``.

    Best-effort: a disk-full failure is logged + swallowed -- the retro
    artifact itself is the load-bearing output and we've already done
    everything we can to produce it.
    """
    row = {
        "iteration_id": iteration_id,
        "ran_at": datetime.now(UTC).isoformat(),
        "outcome": outcome,
        "model": model,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
    }
    try:
        retros_path.parent.mkdir(parents=True, exist_ok=True)
        with retros_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    except OSError as exc:
        logger.warning(
            "retro.telemetry_append_failed",
            extra={"iteration_id": iteration_id, "error": str(exc)},
        )


def _write_retro_md(retro_path: Path, body: str) -> None:
    """Atomic-ish write of the retro markdown.

    Parent dir is created if missing. Caller has already validated the
    body is non-empty when this is called for the COMPLETE path; the
    FAILED path may write a header + whatever partial stdout we got.
    """
    retro_path.parent.mkdir(parents=True, exist_ok=True)
    retro_path.write_text(body, encoding="utf-8")


def _render_skipped_md(
    *,
    iteration_id: int,
    aggregates: IterationAggregates,
    iteration_row: dict[str, Any],
    error_text: str,
) -> str:
    """Render the fallback ``retro_skipped.md`` body when Ollama is missing.

    Includes the install hint verbatim from the
    :class:`LocalModelUnavailable` exception so the operator can run
    the suggested command without leaving the artifact. Also embeds a
    short summary of what WOULD have been retrod -- enough context for
    a human to write the retro by hand if Ollama isn't installable in
    the foreseeable future.
    """
    summary = _summarise_aggregate(aggregates, iteration_row)
    return (
        f"# Retrospective skipped -- Iteration {iteration_id}\n\n"
        "The local-model invocation for the auto-retro was skipped because\n"
        "Ollama is unavailable on this substrate. The iteration itself\n"
        "completed normally; this artifact exists so the missing retro is\n"
        "visible rather than silent.\n\n"
        "## Install hint\n\n"
        f"```\n{error_text}\n```\n\n"
        "See `documentation/runbook.md` § Ollama setup for the full install\n"
        "+ verification steps.\n\n"
        "## What would have been retrod\n\n"
        f"{summary}\n\n"
        "Run `void_furnace iteration aggregate "
        f"{iteration_id}` for the full structured aggregate; rerun this retro\n"
        "manually after installing Ollama via:\n\n"
        "```\n"
        f"ollama run llama3.1:8b < <(void_furnace iteration aggregate {iteration_id})\n"
        "```\n"
    )


def _render_failed_md(
    *,
    iteration_id: int,
    partial_stdout: str,
    stderr: str,
    exit_code: int,
) -> str:
    """Render a best-effort ``retro.md`` body when the model invocation
    failed (non-zero exit, empty output, etc.). Preserves whatever
    partial output we got so the operator can see what went wrong.
    """
    return (
        f"# Retrospective -- Iteration {iteration_id} (FAILED)\n\n"
        "The retro local-model invocation completed but did not produce a\n"
        "usable structured retrospective. The partial output is preserved\n"
        "below for diagnostic purposes; rerun manually or investigate the\n"
        "model state.\n\n"
        f"**exit_code:** {exit_code}\n\n"
        "## Partial stdout\n\n"
        "```\n"
        f"{partial_stdout or '(empty)'}\n"
        "```\n\n"
        "## stderr\n\n"
        "```\n"
        f"{stderr or '(empty)'}\n"
        "```\n"
    )


def run(
    config: Config,
    iteration_id: int,
    *,
    state: State | None = None,
    gh: ModuleType | None = None,
    runner: ModuleType | None = None,
    model_name: str = DEFAULT_RETRO_MODEL,
    model_bin: str = "ollama",
    timeout_s: int = DEFAULT_RETRO_TIMEOUT_S,
) -> RetroResult:
    """Run the retro workflow against ``iteration_id`` end-to-end.

    Dependency injection mirrors :func:`workflows.coder.run`:
    production callers pass ``None`` and we resolve to the real
    modules; tests pass stubs (fake gh, fake subprocess_runner) to
    pin behaviour deterministically.

    ``state`` MUST be supplied by the caller -- the workflow needs a
    live :class:`State` handle to read transitions / escalations /
    fix_attempts AND to load the iteration aggregate row via
    :class:`IterationsLedger`. Reusing the caller's open connection
    avoids a second sqlite open against the same DB.

    Returns a :class:`RetroResult` on every code path. Raises only on
    programmer error (missing iteration_id, broken state handle) --
    never on Ollama / gh / disk failures.
    """
    if state is None:
        raise ValueError("state is required (no default; caller passes one)")
    gh_mod = gh or github_module
    runner_mod = runner or subprocess_runner

    # Resolve the active assignment for this invocation. Precedence:
    #
    #   1. ``model_name`` kwarg explicitly passed by the caller (tests
    #      pin a model; legacy main.cmd_iteration_end did not pass one).
    #   2. ``VF_OVERRIDE_RETRO_MODEL`` env var (D7 emergency override).
    #      Supports either bare ``model_id`` (preserves ollama provider)
    #      or ``provider:model_id`` form to swap providers entirely.
    #      Stays ABOVE the harness so an operator can force a model during
    #      an outage without editing/checking-out a harness version.
    #   3. The active harness ``models.toml`` retro row (Phase OSS Step
    #      12.5 M5 wiring) via ``harness.resolve_assignment`` -- falls back
    #      to :data:`_RETRO_ASSIGNMENT` (ollama / llama3.1:8b) when CURRENT
    #      lacks a retro row or is the R8 catastrophe snapshot. CURRENT=v1
    #      resolves byte-identically to ``_RETRO_ASSIGNMENT``.
    #
    # Override is logged loudly per D7 so journalctl shows the swap.
    override = os.environ.get(_RETRO_OVERRIDE_ENV)
    if model_name != DEFAULT_RETRO_MODEL:
        # Caller explicitly pinned a non-default model -- preserve the
        # ollama-provider M3 default and respect their choice.
        assignment = RoleAssignment(provider="ollama", model_id=model_name, params={})
    elif override:
        if ":" in override:
            override_provider, override_model = override.split(":", 1)
        else:
            override_provider, override_model = "ollama", override
        logger.warning(
            "retro.model_override_applied",
            extra={
                "env": _RETRO_OVERRIDE_ENV,
                "provider": override_provider,
                "model_id": override_model,
                "iteration_id": iteration_id,
            },
        )
        assignment = RoleAssignment(provider=override_provider, model_id=override_model, params={})
        # Update model_name so downstream telemetry rows surface the
        # effective model (not the default).
        model_name = override_model
    else:
        assignment = harness.resolve_assignment("retro", _RETRO_ASSIGNMENT)
        model_name = assignment.model_id

    # Allow models.toml to push the timeout higher (e.g. cold-swap on llamacpp).
    timeout_s = int(assignment.params.get("timeout_s", timeout_s))

    iteration_row = state.iteration_get(iteration_id)
    if iteration_row is None:
        raise KeyError(iteration_id)

    iteration_dir = config.iteration_aggregates_dir / str(iteration_id)
    retro_path = iteration_dir / "retro.md"
    skipped_path = iteration_dir / "retro_skipped.md"

    # Recompute aggregates fresh (cheap; pure read). compute_aggregates
    # is the same call iteration_end made -- we re-run rather than
    # threading the value through the cmd_iteration_end -> run boundary
    # so this entrypoint is self-contained for manual reruns too.
    ledger = IterationsLedger(config.iterations_path, state)
    aggregates = ledger.compute_aggregates(
        iteration_id,
        config.cost_ledger_path,
        config.ticks_path,
    )

    per_issue_summary = _summarise_per_issue(
        state=state,
        gh_mod=gh_mod,
        config=config,
        iteration_row=iteration_row,
    )

    prompt = build_prompt(
        aggregates=aggregates,
        iteration_row=iteration_row,
        per_issue_summary=per_issue_summary,
    )

    # Invoke the local model via the ModelClient layer (Phase M Step
    # M3). LocalModelUnavailable is the structured contract from R5 for
    # "Ollama isn't installed or the model isn't pulled" -- the only
    # failure mode the brief promises to handle via the
    # retro_skipped.md fallback. The OllamaAdapter wraps
    # ``subprocess_runner.run_role_local`` 1:1 so the source tag
    # (``"ollama-token-count"`` / ``"ollama-unreported"``) and
    # cost-ledger zero-cost pinning at cost.py:91 are preserved
    # end-to-end.
    #
    # Iter-2 H1 / M0 pattern: ``runner_mod`` is NOT passed to invoke()
    # -- the Protocol does not accept it. When the caller injected a
    # stub via ``runner=``, temporarily rebind the adapter's module-
    # level runner binding for the duration of the call so the stub
    # reaches the underlying ``run_role_local`` shell-out. Production
    # never enters this branch (``runner is None``).
    #
    # ``params={"model_bin": ...}`` is honored by the OllamaAdapter so
    # tests + operator overrides can swap the Ollama binary name (e.g.
    # for a non-default install location).
    model_client = get_client(assignment)
    invoke_assignment = (
        assignment
        if model_bin == "ollama"
        else RoleAssignment(
            provider=assignment.provider,
            model_id=assignment.model_id,
            params={"model_bin": model_bin},
        )
    )
    _saved_runner = _ollama._default_runner
    if runner is not None:
        _ollama._default_runner = runner_mod
    try:
        try:
            result: RoleResult = model_client.invoke(
                "retro",
                prompt,
                assignment=invoke_assignment,
                cwd=config.repo_root,
                timeout_s=timeout_s,
            )
        finally:
            _ollama._default_runner = _saved_runner
    except LocalModelUnavailable as exc:
        logger.warning(
            "retro.local_model_unavailable",
            extra={"iteration_id": iteration_id, "error": str(exc)},
        )
        skipped_body = _render_skipped_md(
            iteration_id=iteration_id,
            aggregates=aggregates,
            iteration_row=iteration_row,
            error_text=str(exc),
        )
        _write_retro_md(skipped_path, skipped_body)
        _append_telemetry(
            config.retros_path,
            iteration_id=iteration_id,
            outcome="SKIPPED_OLLAMA_UNAVAILABLE",
            model=model_name,
            tokens_in=0,
            tokens_out=0,
        )
        return RetroResult(
            outcome="SKIPPED_OLLAMA_UNAVAILABLE",
            retro_path=skipped_path,
            model=model_name,
            tokens_in=0,
            tokens_out=0,
            reason=str(exc),
        )

    usage = result.token_usage or {}
    tokens_in_raw = usage.get("input_tokens", 0)
    tokens_out_raw = usage.get("output_tokens", 0)
    tokens_in = int(tokens_in_raw) if isinstance(tokens_in_raw, int) else 0
    tokens_out = int(tokens_out_raw) if isinstance(tokens_out_raw, int) else 0

    # Treat empty stdout OR non-zero exit as a FAILED outcome -- the
    # operator gets a best-effort artifact preserving whatever we did
    # get back, but the telemetry row marks the run as not-usable so a
    # later script (analyzer, audit) can filter for clean retros.
    stdout_body = result.stdout.strip()
    if result.exit_code != 0 or not stdout_body:
        logger.warning(
            "retro.model_invocation_failed",
            extra={
                "iteration_id": iteration_id,
                "exit_code": result.exit_code,
                "killed": result.killed,
                "stdout_len": len(result.stdout),
            },
        )
        failed_body = _render_failed_md(
            iteration_id=iteration_id,
            partial_stdout=result.stdout,
            stderr=result.stderr,
            exit_code=result.exit_code,
        )
        _write_retro_md(retro_path, failed_body)
        _append_telemetry(
            config.retros_path,
            iteration_id=iteration_id,
            outcome="FAILED",
            model=model_name,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
        )
        return RetroResult(
            outcome="FAILED",
            retro_path=retro_path,
            model=model_name,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            reason=(
                f"model returned exit_code={result.exit_code} with stdout_len={len(result.stdout)}"
            ),
        )

    _write_retro_md(retro_path, result.stdout)
    _append_telemetry(
        config.retros_path,
        iteration_id=iteration_id,
        outcome="COMPLETE",
        model=model_name,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
    )
    return RetroResult(
        outcome="COMPLETE",
        retro_path=retro_path,
        model=model_name,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
    )
