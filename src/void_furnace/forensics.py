"""Diagnose a single issue's coder -> critic loop progression.

Phase 1.8 Step R2. Before this module, diagnosing one stuck issue
required reading ``runs/<run_id>/transcripts/*.log`` + correlating with
``cost_ledger.jsonl`` + manually reading PR comments via ``gh pr view``
in three terminals. ``void_furnace forensics <issue> [--iteration N]``
collapses that into one 30-second exercise.

Data sources (all already exist; this module only reads):
  - ``state.db`` -- ``label_transitions`` for the "time-in-state"
    field via :meth:`State.list_label_transitions`.
  - ``telemetry/cost_ledger.jsonl`` -- per-issue cost-to-date.
  - ``gh issue view`` -- issue title + filed-at.
  - ``gh pr list`` -- PRs whose head ref matches the
    ``factory/issue-<N>-*`` convention from
    ``workflows/coder.py:_branch_name``.
  - ``gh pr view --json comments`` -- critic verdicts parsed via
    :mod:`void_furnace.critic_parse`.

Holdout principle (KDD-2): this module reads telemetry + gh metadata
only. It NEVER reads the critic prompt or constructs a critic input. The
parsed critic verdicts are already-posted comments -- consuming them
post-facto is safe.

External-binary boundary: every ``gh`` invocation is wrapped so a
non-zero exit, network failure, or parse error degrades to a
``forensics: <data point unavailable: <reason>>`` line. The CLI's
contract is "never fails hard, always prints what local state allows"
-- forensics is a read-only diagnostic.

Per-issue ceilings: R4 will land
``policy.PER_ISSUE_COST_CEILING_USD`` / ``PER_ISSUE_TIME_CEILING_S``;
until then this module owns local defaults and documents the
dependency. The same pattern applies to the time ceiling.
"""

from __future__ import annotations

import argparse
import difflib
import json
import logging
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from void_furnace import labels as labels_module
from void_furnace.config import Config
from void_furnace.critic_parse import CriticVerdict, parse_critic_comment
from void_furnace.policy import (
    CONVERGENCE_SIMILARITY_THRESHOLD,
    PER_ISSUE_COST_CEILING_USD,
    PER_ISSUE_TIME_CEILING_S,
)
from void_furnace.state import State

logger = logging.getLogger(__name__)


# R4 SSOT: the cost / time / convergence ceilings live in policy.py so
# both the orchestrator's escalation gates AND the forensics CLI agree
# byte-for-byte on what's "over budget". Re-exposed here under the
# pre-R4 names to keep call-sites stable; the binding is `is`-identical
# to policy.* (asserted by test_forensics + test_policy regression tests).
# Per ``.claude/rules/code-quality.md`` § "One source of truth for
# data-shape constants" -- duplicate values drift silently.
_DEFAULT_COST_BUDGET_USD: float = PER_ISSUE_COST_CEILING_USD
_DEFAULT_TIME_BUDGET_S: float = PER_ISSUE_TIME_CEILING_S
_CONVERGENCE_THRESHOLD: float = CONVERGENCE_SIMILARITY_THRESHOLD


# ----------------------------------------------------------------------
# Data shapes
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class PrSnapshot:
    """One coder PR (or one of its retried head commits).

    The Phase 1.8 R2 brief notes that bug #50's fix consolidated
    multiple retries onto a single PR (push-to-existing-branch). A PR
    may therefore carry several coder run ids in its commit history;
    this snapshot represents one logical "coder attempt" (the PR's
    current head SHA + the verdict the critic posted for THAT SHA).
    """

    pr_number: int
    head_sha: str
    branch: str
    created_at: str
    diff_text: str  # raw unified diff (used for similarity); "" if unavailable
    diff_insertions: int
    diff_deletions: int
    diff_files: int
    verdicts: tuple[CriticVerdict, ...]  # newest-first


# ----------------------------------------------------------------------
# gh shim (one place to mock from tests)
# ----------------------------------------------------------------------


def _run_gh(args: list[str], *, timeout_s: int = 30) -> tuple[int, str, str]:
    """Run ``gh`` with args. Returns ``(rc, stdout, stderr)``.

    Never raises -- subprocess errors are folded into a non-zero ``rc``
    + ``stderr`` describing the failure. This is the single gh boundary
    forensics has; the CLI degrades gracefully on every non-zero rc.
    """
    full = ["gh", *args]
    try:
        result = subprocess.run(  # KDD-13 -- caller branches on rc; check=False intentional
            full,
            capture_output=True,
            text=True,
            shell=False,
            timeout=timeout_s,
        )
    except FileNotFoundError as exc:
        return (-1, "", f"gh not found: {exc}")
    except subprocess.TimeoutExpired as exc:
        return (-1, "", f"gh timed out after {timeout_s}s: {exc}")
    except OSError as exc:
        return (-1, "", f"gh OSError: {exc}")
    return (result.returncode, result.stdout, result.stderr)


def _gh_json(args: list[str], *, timeout_s: int = 30) -> tuple[Any | None, str]:
    """Run a JSON-mode ``gh`` invocation. Returns ``(parsed, error)``.

    On success ``parsed`` is the decoded JSON and ``error`` is empty.
    On failure ``parsed`` is ``None`` and ``error`` describes what went
    wrong (suitable for inclusion in a forensics ``unavailable`` line).
    """
    rc, stdout, stderr = _run_gh(args, timeout_s=timeout_s)
    if rc != 0:
        return (None, stderr.strip() or f"gh exited {rc}")
    if not stdout.strip():
        return (None, "empty gh stdout")
    try:
        return (json.loads(stdout), "")
    except json.JSONDecodeError as exc:
        return (None, f"gh stdout was not JSON: {exc}")


# ----------------------------------------------------------------------
# Local-state collectors
# ----------------------------------------------------------------------


def _build_run_to_issue_map(runs_dir: Path) -> dict[str, int]:
    """Scan ``runs/<id>/meta.json`` files and return ``{run_id: issue_number}``.

    Cheap enough at the ~10s-of-runs-per-iteration scale we operate at.
    Robust to missing / partial / malformed meta.json files (silently
    skipped). Empty dict when ``runs_dir`` is missing.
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


def _cost_for_issue(
    ledger_path: Path,
    runs_dir: Path,
    issue_number: int,
    iteration_id: int | None,
) -> float:
    """Sum ``usd_signal`` from cost-ledger rows belonging to ``issue_number``.

    Joins ``cost_ledger.jsonl`` rows with the ``runs/<id>/meta.json``
    issue_number stamp. Optionally narrowed by ``iteration_id``.
    """
    if not ledger_path.exists():
        return 0.0
    run_to_issue = _build_run_to_issue_map(runs_dir)
    total = 0.0
    for row in _read_jsonl(ledger_path):
        run_id = row.get("run_id")
        if not isinstance(run_id, str):
            continue
        if run_to_issue.get(run_id) != issue_number:
            continue
        if iteration_id is not None and not _is_int_eq(row.get("iteration_id"), iteration_id):
            continue
        signal = row.get("usd_signal")
        if isinstance(signal, int | float) and not isinstance(signal, bool):
            total += float(signal)
    return total


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    """Read a JSONL file into a list, tolerating partial trailing lines."""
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


def _is_int_eq(value: Any, target: int) -> bool:
    """``value`` is a non-bool int equal to ``target``."""
    return isinstance(value, int) and not isinstance(value, bool) and value == target


# ----------------------------------------------------------------------
# gh-backed collectors
# ----------------------------------------------------------------------


def _fetch_issue(repo: str, issue_number: int) -> tuple[dict[str, Any] | None, str]:
    """Fetch the issue. Returns ``(issue_dict, error_text)``."""
    args = [
        "issue",
        "view",
        str(issue_number),
        "--repo",
        repo,
        "--json",
        "number,title,labels,createdAt",
    ]
    parsed, err = _gh_json(args)
    if err:
        return (None, err)
    if not isinstance(parsed, dict):
        return (None, "gh returned non-dict issue view")
    return (parsed, "")


def _fetch_prs_for_issue(repo: str, issue_number: int) -> tuple[list[dict[str, Any]], str]:
    """Find every PR whose head ref matches ``factory/issue-<N>-*``.

    Uses ``gh pr list --search "head:factory/issue-<N>-"`` plus
    ``--state all`` so closed retries are included. Returns the list of
    PR dicts (may be empty) + a non-empty error string on gh failure.
    """
    branch_prefix = f"factory/issue-{issue_number}-"
    args = [
        "pr",
        "list",
        "--repo",
        repo,
        "--state",
        "all",
        "--search",
        f"head:{branch_prefix}",
        "--json",
        "number,headRefName,headRefOid,createdAt,state",
        "--limit",
        "50",
    ]
    parsed, err = _gh_json(args)
    if err:
        return ([], err)
    if not isinstance(parsed, list):
        return ([], "gh returned non-list pr list")
    out: list[dict[str, Any]] = []
    for pr in parsed:
        if not isinstance(pr, dict):
            continue
        head = pr.get("headRefName")
        if isinstance(head, str) and head.startswith(branch_prefix):
            out.append(pr)
    # Sort by createdAt ascending so older PRs come first (PR #1 retry 1
    # then PR #1 retry 2; OR PR #1 then PR #2 if bug-#50's
    # push-to-existing-branch fix is not yet in effect for that issue).
    out.sort(key=lambda p: p.get("createdAt") or "")
    return (out, "")


def _fetch_pr_diff(repo: str, pr_number: int) -> tuple[str, str]:
    """Fetch the unified diff for ``pr_number``. Returns ``(diff, error)``."""
    args = ["pr", "diff", str(pr_number), "--repo", repo]
    rc, stdout, stderr = _run_gh(args)
    if rc != 0:
        return ("", stderr.strip() or f"gh exited {rc}")
    return (stdout, "")


def _fetch_pr_comments(repo: str, pr_number: int) -> tuple[list[dict[str, Any]], str]:
    """Fetch all comments on ``pr_number``. Returns ``(comments, error)``."""
    args = [
        "pr",
        "view",
        str(pr_number),
        "--repo",
        repo,
        "--json",
        "comments",
    ]
    parsed, err = _gh_json(args)
    if err:
        return ([], err)
    if not isinstance(parsed, dict):
        return ([], "gh returned non-dict pr view")
    raw = parsed.get("comments")
    if not isinstance(raw, list):
        return ([], "")
    return ([c for c in raw if isinstance(c, dict)], "")


# ----------------------------------------------------------------------
# Diff stat helpers
# ----------------------------------------------------------------------


def _count_diff_lines(diff_text: str) -> tuple[int, int, int]:
    """Return ``(insertions, deletions, files)`` from a unified-diff string.

    Counts ``+`` and ``-`` lines, excluding the ``+++``/``---`` file
    headers. ``files`` is the number of ``diff --git`` headers (zero
    when ``diff_text`` is empty).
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


def _diff_similarity(prev: str, curr: str) -> float:
    """Return the difflib ratio between two unified-diff bodies.

    ``1.0`` means identical; ``0.0`` means nothing in common. Empty
    inputs return ``0.0`` (we have no signal to compute similarity).
    """
    if not prev or not curr:
        return 0.0
    return difflib.SequenceMatcher(None, prev, curr).ratio()


# ----------------------------------------------------------------------
# Verdict extraction
# ----------------------------------------------------------------------


def _verdicts_for_pr(
    comments: list[dict[str, Any]],
    head_sha: str,
) -> tuple[CriticVerdict, ...]:
    """Parse every comment as a critic verdict.

    Comments that don't contain ``VERDICT:`` produce a
    ``CriticVerdict(verdict="NEEDS_FIX", reason="parse_failure", ...)``
    via :func:`parse_critic_comment` -- but we filter those out here
    since they're almost certainly non-validator comments (e.g. a
    GitHub-Actions status comment, a human reviewer note). A
    ``parse_failure`` on an actual validator comment IS a real signal
    of validator drift, but we have no way to distinguish those at the
    forensics layer without coupling to the validator's HTML marker
    format; for R2 we trade off completeness for noise.

    Returned tuple is newest-first.
    """
    out: list[CriticVerdict] = []
    for c in comments:
        body = c.get("body")
        if not isinstance(body, str) or "VERDICT" not in body.upper():
            continue
        created = c.get("createdAt", "")
        if not isinstance(created, str):
            created = ""
        verdict = parse_critic_comment(body, head_sha=head_sha, posted_at=created)
        # Skip pure parse-failures so we don't drown the operator in
        # noise from unrelated comments that happen to contain the
        # token "VERDICT" outside our marker shape.
        if verdict.reason == "parse_failure":
            continue
        out.append(verdict)
    out.sort(key=lambda v: v.posted_at, reverse=True)
    return tuple(out)


# ----------------------------------------------------------------------
# Status / recommendation
# ----------------------------------------------------------------------


def _classify_status(
    cost_usd: float,
    cost_budget: float,
    in_flight_s: float | None,
    time_budget: float,
    max_similarity: float,
) -> tuple[str, str, str, str]:
    """Return ``(overall, cost_verdict, time_verdict, convergence_verdict)``.

    Each per-axis verdict is one of ``OK`` / ``WARN`` / ``FAIL``. The
    overall traffic light is ``GREEN`` (all OK), ``YELLOW`` (any WARN
    without a FAIL), or ``RED`` (any FAIL).
    """
    if cost_usd >= cost_budget:
        cost_verdict = "FAIL"
    elif cost_usd >= 0.75 * cost_budget:
        cost_verdict = "WARN"
    else:
        cost_verdict = "OK"

    if in_flight_s is None:
        time_verdict = "OK"
    elif in_flight_s >= 2 * time_budget:
        time_verdict = "FAIL"
    elif in_flight_s >= time_budget:
        time_verdict = "WARN"
    else:
        time_verdict = "OK"

    if max_similarity >= _CONVERGENCE_THRESHOLD:
        convergence_verdict = "FAIL"
    elif max_similarity >= 0.50:
        convergence_verdict = "WARN"
    else:
        convergence_verdict = "OK"

    if "FAIL" in (cost_verdict, time_verdict, convergence_verdict):
        overall = "RED"
    elif "WARN" in (cost_verdict, time_verdict, convergence_verdict):
        overall = "YELLOW"
    else:
        overall = "GREEN"
    return (overall, cost_verdict, time_verdict, convergence_verdict)


# ----------------------------------------------------------------------
# Time-in-state helper
# ----------------------------------------------------------------------


def _current_label_from_issue(issue: dict[str, Any]) -> str | None:
    """Pick the factory-namespaced label from a ``gh issue view`` payload.

    Membership check against ``labels.ALL_LABELS`` rather than a string
    ``startswith`` literal so the AST regression guard in
    ``tests/test_labels.py`` (no inline ``"factory:"`` literals outside
    ``labels.py``) stays green.
    """
    raw = issue.get("labels")
    if not isinstance(raw, list):
        return None
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        if isinstance(name, str) and name in labels_module.ALL_LABELS:
            return name
    return None


def _in_flight_seconds(
    state: State,
    issue_number: int,
    now: datetime,
) -> tuple[float | None, str | None]:
    """Compute seconds since the most-recent ``add`` transition.

    Returns ``(seconds, label)``. ``(None, None)`` when no transitions
    exist OR when the most recent op was a ``remove`` (issue is in a
    transient unlabeled state -- we have no anchor). The label string
    is the value from the latest ``add`` row -- callers use it as a
    fallback when gh is unreachable.
    """
    rows = state.list_label_transitions(issue_number)
    if not rows:
        return (None, None)
    # Newest first per state.list_label_transitions docstring.
    latest = rows[0]
    op = latest.get("op")
    iso = latest.get("transitioned_at")
    label = latest.get("label")
    label_str = label if isinstance(label, str) else None
    if op != "add" or not isinstance(iso, str):
        return (None, label_str)
    try:
        ts = datetime.fromisoformat(iso)
    except ValueError:
        return (None, label_str)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    delta = (now - ts).total_seconds()
    return (max(delta, 0.0), label_str)


def _format_duration(seconds: float | None) -> str:
    """Render ``42h 17m`` / ``13m`` / ``45s`` from a seconds count."""
    if seconds is None:
        return "unknown"
    total = int(seconds)
    if total < 60:
        return f"{total}s"
    if total < 3600:
        return f"{total // 60}m"
    hours = total // 3600
    mins = (total % 3600) // 60
    return f"{hours}h {mins}m"


# ----------------------------------------------------------------------
# Renderer
# ----------------------------------------------------------------------


def _render_report(
    issue_number: int,
    issue: dict[str, Any] | None,
    issue_err: str,
    current_label: str | None,
    in_flight_s: float | None,
    cost_usd: float,
    cost_budget: float,
    snapshots: list[PrSnapshot],
    similarities: list[float | None],
    overall: str,
    cost_verdict: str,
    time_verdict: str,
    convergence_verdict: str,
    extra_warnings: list[str],
) -> str:
    """Render the canonical forensics report (matches plan-doc lines 180-198)."""
    out: list[str] = []
    if issue is not None:
        title = issue.get("title") or "(no title)"
        out.append(f"ISSUE #{issue_number}: {title}")
    else:
        out.append(f"ISSUE #{issue_number}: (unavailable)")
        out.append(f"  forensics: <gh issue view unavailable: {issue_err}>")

    if issue is not None:
        filed = issue.get("createdAt") or "(unknown)"
        out.append(f"  Filed: {filed}")

    label_text = current_label or "(no factory label)"
    in_flight_text = _format_duration(in_flight_s)
    out.append(f"  Current state: {label_text} (in flight {in_flight_text}, status: {overall})")

    over_budget = "YES" if cost_usd >= cost_budget else "NO"
    out.append(
        f"  Cost-to-date: ${cost_usd:.2f} (over budget? {over_budget} — budget ${cost_budget:.2f})"
    )

    for warning in extra_warnings:
        out.append(f"  forensics: <{warning}>")

    if not snapshots:
        out.append("")
        out.append(f"  no PRs filed for issue {issue_number}")
    else:
        for idx, snap in enumerate(snapshots):
            out.append("")
            retry_text = "" if idx == 0 else f" retry {idx}"
            # Pick the freshest critic run_id we can find from the
            # verdict's posted_at; we don't surface "coder run <id>"
            # because R2's data source ties run_ids to coder via the
            # runs/<id>/meta.json scan, not directly to PR commits.
            # The PR-number + opened-at line is enough to anchor a
            # human operator who wants to drill into runs/.
            opened = snap.created_at or "(unknown)"
            out.append(f"  PR #{snap.pr_number}{retry_text} (opened {opened})")
            out.append(
                f"    coder produced diff: +{snap.diff_insertions}/-{snap.diff_deletions} "
                f"across {snap.diff_files} files"
            )
            if idx > 0 and idx - 1 < len(similarities) and similarities[idx - 1] is not None:
                sim = similarities[idx - 1] or 0.0
                pct = int(round(sim * 100))
                marker = (
                    "  (CONVERGENCE WARNING — < 20% change)"
                    if sim >= _CONVERGENCE_THRESHOLD
                    else ""
                )
                out.append(f"    DIFF SIMILARITY vs prior: {pct}%{marker}")
            if not snap.verdicts:
                out.append("    critic verdict: <still in flight>")
            else:
                latest = snap.verdicts[0]
                out.append(f"    critic verdict: {latest.verdict}")
                out.append(f'      reason: "{latest.reason}"')

    out.append("")
    out.append(
        f"  RECOMMENDATION: cost {cost_verdict}, time {time_verdict}, "
        f"convergence {convergence_verdict}."
    )
    return "\n".join(out) + "\n"


# ----------------------------------------------------------------------
# CLI entry point
# ----------------------------------------------------------------------


def cmd_forensics(args: argparse.Namespace) -> int:
    """``void_furnace forensics <issue> [--iteration N] [--repo R]``.

    Always returns 0. Forensics is a read-only diagnostic -- any
    operator-meaningful failure is surfaced as a ``forensics:
    <unavailable: ...>`` line in the report rather than a non-zero exit
    code. The CLI's value is "tell me what we know"; making it abort on
    partial state would defeat the point.
    """
    config = Config.from_env()
    config.ensure_dirs()
    repo: str = args.repo if isinstance(args.repo, str) and args.repo else config.target_repo
    issue_number: int = int(args.issue_number)
    iteration_id: int | None = int(args.iteration) if args.iteration is not None else None

    warnings: list[str] = []

    # 1. Issue metadata (best-effort).
    issue, issue_err = _fetch_issue(repo, issue_number)
    current_label = _current_label_from_issue(issue) if issue is not None else None

    # 2. Local state.
    with State(config.db_path) as state:
        in_flight_s, latest_label = _in_flight_seconds(state, issue_number, datetime.now(UTC))
    # Fallback: when gh issue view failed (or returned no factory
    # label), surface the most recent local label_transitions.add row
    # so the operator still sees a state even when offline.
    if current_label is None and latest_label is not None:
        current_label = latest_label
    cost_usd = _cost_for_issue(config.cost_ledger_path, config.runs_dir, issue_number, iteration_id)

    # 3. PRs (gh-backed).
    prs, pr_err = _fetch_prs_for_issue(repo, issue_number)
    if pr_err:
        warnings.append(f"gh pr list unavailable: {pr_err}")

    snapshots: list[PrSnapshot] = []
    for pr in prs:
        pr_number_any = pr.get("number")
        if not isinstance(pr_number_any, int) or isinstance(pr_number_any, bool):
            continue
        pr_number = pr_number_any
        head = pr.get("headRefOid")
        head_sha = head if isinstance(head, str) else ""
        branch_any = pr.get("headRefName")
        branch = branch_any if isinstance(branch_any, str) else ""
        created_any = pr.get("createdAt")
        created = created_any if isinstance(created_any, str) else ""

        diff_text, diff_err = _fetch_pr_diff(repo, pr_number)
        if diff_err:
            warnings.append(f"gh pr diff #{pr_number} unavailable: {diff_err}")
        insertions, deletions, files = _count_diff_lines(diff_text)

        comments, cm_err = _fetch_pr_comments(repo, pr_number)
        if cm_err:
            warnings.append(f"gh pr view #{pr_number} comments unavailable: {cm_err}")
        verdicts = _verdicts_for_pr(comments, head_sha)

        snapshots.append(
            PrSnapshot(
                pr_number=pr_number,
                head_sha=head_sha,
                branch=branch,
                created_at=created,
                diff_text=diff_text,
                diff_insertions=insertions,
                diff_deletions=deletions,
                diff_files=files,
                verdicts=verdicts,
            )
        )

    # 4. Similarity between consecutive PRs (or commits-as-PRs).
    similarities: list[float | None] = []
    max_similarity = 0.0
    for i in range(1, len(snapshots)):
        prev = snapshots[i - 1].diff_text
        curr = snapshots[i].diff_text
        if not prev or not curr:
            similarities.append(None)
            continue
        sim = _diff_similarity(prev, curr)
        similarities.append(sim)
        if sim > max_similarity:
            max_similarity = sim

    # 5. Status classification.
    overall, cost_v, time_v, conv_v = _classify_status(
        cost_usd,
        _DEFAULT_COST_BUDGET_USD,
        in_flight_s,
        _DEFAULT_TIME_BUDGET_S,
        max_similarity,
    )

    # 6. Render + print.
    report = _render_report(
        issue_number=issue_number,
        issue=issue,
        issue_err=issue_err,
        current_label=current_label,
        in_flight_s=in_flight_s,
        cost_usd=cost_usd,
        cost_budget=_DEFAULT_COST_BUDGET_USD,
        snapshots=snapshots,
        similarities=similarities,
        overall=overall,
        cost_verdict=cost_v,
        time_verdict=time_v,
        convergence_verdict=conv_v,
        extra_warnings=warnings,
    )
    print(report, end="")
    return 0
