"""Iteration report: assemble, render, and list utilities.

Three public functions:

  - :func:`assemble` -- query state.db + cost_ledger.jsonl + gh API to
    produce a structured dict describing one iteration's outcomes.
  - :func:`render` -- pure function: dict -> Markdown string.
  - :func:`list_iterations_summary` -- pure function: State -> Markdown
    table of all iterations (for selection / overview).

The module reuses the gh-helper pattern from
:mod:`void_furnace.forensics` (private helpers re-implemented locally
here to avoid coupling to forensics' internal API). Cost ledger logic
mirrors ``forensics._cost_for_issue`` / ``forensics._build_run_to_issue_map``.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

from void_furnace import labels
from void_furnace.state import State

logger = logging.getLogger(__name__)

# Terminal outcome labels matched from label_transitions (needs-human + rejected).
# "merged" is inferred from PR state (see _outcome_from_transitions and assemble()).
# Use labels module constants so the AST guard in test_labels.py stays green.
_ESCALATION_LABELS = frozenset({labels.NEEDS_HUMAN, labels.REJECTED})
_LABEL_TO_OUTCOME: dict[str, str] = {
    labels.NEEDS_HUMAN: "needs-human",
    labels.REJECTED: "rejected",
}

_VERDICT_TRUNCATE = 120


# ----------------------------------------------------------------------
# gh shim (mirrors forensics._run_gh / _gh_json)
# ----------------------------------------------------------------------


def _run_gh(args: list[str], *, timeout_s: int = 30) -> tuple[int, str, str]:
    """Run ``gh`` with args. Returns ``(rc, stdout, stderr)``. Never raises."""
    full = ["gh", *args]
    try:
        result = subprocess.run(
            full,
            capture_output=True,
            text=True,
            encoding="utf-8",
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
    """Run a JSON-mode ``gh`` invocation. Returns ``(parsed, error)``."""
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
# PR helpers (mirrors forensics._fetch_prs_for_issue / _fetch_pr_diff)
# ----------------------------------------------------------------------


def _fetch_prs_for_issue(repo: str, issue_number: int) -> tuple[list[dict[str, Any]], str]:
    """Find every PR whose head ref matches ``factory/issue-<N>-*``."""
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
    # Sort ascending by createdAt: oldest PR (retry 0) first.
    out.sort(key=lambda p: p.get("createdAt") or "")
    return (out, "")


def _fetch_pr_diff(repo: str, pr_number: int) -> tuple[str, str]:
    """Fetch the unified diff for ``pr_number``. Returns ``(diff, error)``."""
    args = ["pr", "diff", str(pr_number), "--repo", repo]
    rc, stdout, stderr = _run_gh(args)
    if rc != 0:
        return ("", stderr.strip() or f"gh exited {rc}")
    return (stdout, "")


def _count_diff_lines(diff_text: str) -> tuple[int, int, int]:
    """Return ``(insertions, deletions, files)`` from a unified-diff string."""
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
# Cost ledger helpers (mirrors forensics._read_jsonl / _build_run_to_issue_map)
# ----------------------------------------------------------------------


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


def _build_run_to_issue_map(runs_dir: Path) -> dict[str, int]:
    """Scan ``runs/<id>/meta.json`` files; return ``{run_id: issue_number}``."""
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
    iteration_id: int,
) -> tuple[float, str, str]:
    """Sum cost and return ``(total_usd, provider, model_id)`` for an issue in an iteration.

    ``provider`` and ``model_id`` are taken from the last coder run row
    found for this issue+iteration. Returns ``("unavailable", "unavailable")``
    for the string fields when no rows match.
    """
    if not ledger_path.exists():
        return (0.0, "unavailable", "unavailable")
    run_to_issue = _build_run_to_issue_map(runs_dir)
    total = 0.0
    last_provider = "unavailable"
    last_model_id = "unavailable"
    # Collect matching rows so we can find the last coder row.
    coder_rows: list[dict[str, Any]] = []
    for row in _read_jsonl(ledger_path):
        run_id = row.get("run_id")
        if not isinstance(run_id, str):
            continue
        if run_to_issue.get(run_id) != issue_number:
            continue
        it = row.get("iteration_id")
        if not (isinstance(it, int) and not isinstance(it, bool) and it == iteration_id):
            continue
        signal = row.get("usd_signal")
        if isinstance(signal, int | float) and not isinstance(signal, bool):
            total += float(signal)
        role = row.get("role")
        if isinstance(role, str) and role == "coder":
            coder_rows.append(row)
    if coder_rows:
        last = coder_rows[-1]
        prov = last.get("provider")
        if isinstance(prov, str) and prov:
            last_provider = prov
        mid = last.get("model_id")
        if isinstance(mid, str) and mid:
            last_model_id = mid
    return (total, last_provider, last_model_id)


# ----------------------------------------------------------------------
# State DB verdict helpers
# ----------------------------------------------------------------------


def _get_triage_verdict_snippet(state: State, issue_number: int) -> str | None:
    """Return the first 120 chars of the most recent triage reasoning, or None."""
    try:
        row = state.conn.execute(
            "SELECT reasoning FROM triage_verdicts "
            "WHERE issue_number = ? "
            "ORDER BY recorded_at DESC, id DESC LIMIT 1",
            (issue_number,),
        ).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc):
            logger.warning("unexpected DB error in _get_triage_verdict_snippet: %s", exc)
        return None
    if row is None:
        return None
    reasoning = row[0]
    if not isinstance(reasoning, str):
        return None
    return reasoning[:_VERDICT_TRUNCATE]


# ----------------------------------------------------------------------
# Public: assemble()
# ----------------------------------------------------------------------


def assemble(
    state: State,
    cost_ledger_path: Path,
    iteration_id: int,
    repo: str,
    runs_dir: Path | None = None,
) -> dict[str, Any]:
    """Assemble a structured dict describing one iteration's outcomes.

    ``state`` is an open :class:`~void_furnace.state.State` instance.
    ``cost_ledger_path`` is the absolute path to ``cost_ledger.jsonl``.
    ``iteration_id`` is the iteration row id to report on.
    ``repo`` is the GitHub repo slug (e.g. ``"aberson/void_furnace_calc"``).
    ``runs_dir`` is the directory containing run subdirs with ``meta.json``;
    defaults to the sibling ``runs/`` relative to
    ``cost_ledger_path.parent.parent``.

    Returns a dict whose schema is documented in
    ``documentation/iteration-report-plan.md``. All gh-dependent fields
    degrade gracefully (``"unavailable"`` / zeros) when ``gh`` is absent
    or the network is unreachable.

    Raises :exc:`ValueError` if ``iteration_id`` does not exist in state.db.
    """
    iteration = state.iteration_get(iteration_id)
    if iteration is None:
        raise ValueError(f"iteration {iteration_id} not found in state.db")

    if runs_dir is None:
        # Derive from telemetry_dir parent: telemetry_dir/../runs
        runs_dir = cost_ledger_path.parent.parent / "runs"

    seed_issues: list[int] = iteration.get("seed_issues") or []
    started_at: str = iteration.get("started_at") or ""
    ended_at: str | None = iteration.get("ended_at")
    harness_version_id: str | None = iteration.get("harness_version_id")
    is_open = ended_at is None

    issues_data: list[dict[str, Any]] = []
    totals: dict[str, Any] = {
        "merged": 0,
        "escalated": 0,
        "rejected": 0,
        "total_usd": 0.0,
        "total_retries": 0,
    }

    for issue_num in seed_issues:
        # --- title ---
        title_parsed, title_err = _gh_json(
            [
                "issue",
                "view",
                str(issue_num),
                "--repo",
                repo,
                "--json",
                "title",
            ]
        )
        if title_err or not isinstance(title_parsed, dict):
            title = "unavailable"
        else:
            t = title_parsed.get("title")
            title = t if isinstance(t, str) else "unavailable"

        # --- transitions (oldest-first; state returns newest-first) ---
        raw_transitions = state.list_label_transitions(issue_num)
        transitions_oldest_first = list(reversed(raw_transitions))
        transitions_out: list[dict[str, Any]] = [
            {
                "op": tr.get("op"),
                "label": tr.get("label"),
                "role": tr.get("role"),
                "transitioned_at": tr.get("transitioned_at"),
            }
            for tr in transitions_oldest_first
        ]

        # --- outcome: check label_transitions for needs-human/rejected;
        #     fall back to PR state for "merged"; "in-progress" otherwise ---
        outcome = "in-progress"
        for tr in raw_transitions:  # newest-first: first terminal label wins
            lbl = tr.get("label")
            op = tr.get("op")
            if op == "add" and isinstance(lbl, str) and lbl in _ESCALATION_LABELS:
                outcome = _LABEL_TO_OUTCOME[lbl]
                break

        # --- retries (count of "add" transitions with needs-work / fix in label) ---
        retries = sum(
            1
            for tr in raw_transitions
            if tr.get("op") == "add"
            and isinstance(tr.get("label"), str)
            and ("needs-work" in tr["label"] or "needs-fix" in tr["label"])
        )

        # --- PR (highest-numbered = most recent) ---
        prs_list, _ = _fetch_prs_for_issue(repo, issue_num)
        pr_number: int | None = None
        pr_state: str = ""
        if prs_list:
            # Sort by PR number descending; take highest-numbered (most recent).
            by_num = sorted(
                (p for p in prs_list if isinstance(p.get("number"), int)),
                key=lambda p: p["number"],
                reverse=True,
            )
            if by_num:
                pr_number = by_num[0]["number"]
                st = by_num[0].get("state")
                pr_state = st if isinstance(st, str) else ""

        # "merged" outcome: PR exists and is in MERGED state (gh closes the
        # linked issue on merge; there is no factory:merged label).
        if outcome == "in-progress" and pr_state.upper() == "MERGED":
            outcome = "merged"

        # --- diff stats ---
        diff_insertions = 0
        diff_deletions = 0
        diff_files = 0
        if pr_number is not None:
            diff_text, _ = _fetch_pr_diff(repo, pr_number)
            diff_insertions, diff_deletions, diff_files = _count_diff_lines(diff_text)

        # --- cost, provider, model_id ---
        cost_usd, provider, model_id = _cost_for_issue(
            cost_ledger_path,
            runs_dir,
            issue_num,
            iteration_id,
        )

        # --- escalation reason ---
        esc_rows = state.list_escalation_reasons(issue_num)
        escalation_reason: str | None = None
        if esc_rows:
            r = esc_rows[0].get("reason")
            if isinstance(r, str):
                escalation_reason = r

        # --- triage verdict snippet ---
        triage_verdict = _get_triage_verdict_snippet(state, issue_num)

        # Accumulate totals.
        totals["total_usd"] = totals["total_usd"] + cost_usd
        totals["total_retries"] = totals["total_retries"] + retries
        if outcome == "merged":
            totals["merged"] += 1
        elif outcome == "needs-human":
            totals["escalated"] += 1
        elif outcome == "rejected":
            totals["rejected"] += 1

        issues_data.append(
            {
                "number": issue_num,
                "title": title,
                "outcome": outcome,
                "pr_number": pr_number,
                "diff_insertions": diff_insertions,
                "diff_deletions": diff_deletions,
                "diff_files": diff_files,
                "retries": retries,
                "cost_usd": cost_usd,
                "provider": provider,
                "model_id": model_id,
                "escalation_reason": escalation_reason,
                "transitions": transitions_out,
                "triage_verdict": triage_verdict,
            }
        )

    return {
        "iteration_id": iteration_id,
        "started_at": started_at,
        "ended_at": ended_at,
        "harness_version_id": harness_version_id,
        "seed_issues": seed_issues,
        "is_open": is_open,
        "issues": issues_data,
        "totals": totals,
    }


# ----------------------------------------------------------------------
# Rendering helpers
# ----------------------------------------------------------------------


def _esc(text: str) -> str:
    """Escape pipe characters and newlines for safe markdown table cells."""
    return text.replace("|", "\\|").replace("\r", " ").replace("\n", " ").strip()


def _trunc(text: str, n: int = 40) -> str:
    """Truncate text with ellipsis for compact display."""
    if len(text) <= n:
        return text
    return text[: n - 1] + "…"


# ----------------------------------------------------------------------
# Public: render()
# ----------------------------------------------------------------------


def render(data: dict[str, Any]) -> str:
    """Render an iteration report dict as Markdown.

    Pure function — no I/O. Takes the dict returned by :func:`assemble`
    (or a dict conforming to the same schema) and returns a Markdown
    string with the following sections:

      1. Header (``# Iteration Report N``) with open/ended status.
      2. Summary table: metadata + outcome totals.
      3. Outcomes table: one row per seed issue.
      4. Per-issue sections with transitions, verdicts, and escalation.
    """
    lines: list[str] = []
    iteration_id = data.get("iteration_id", "?")
    is_open = data.get("is_open", True)
    started_at = data.get("started_at") or "unknown"
    ended_at = data.get("ended_at") or "—"
    harness = data.get("harness_version_id") or "—"
    totals: dict[str, Any] = data.get("totals") or {}
    issues: list[dict[str, Any]] = data.get("issues") or []

    status_text = "open" if is_open else "ended"
    lines.append(f"# Iteration Report {iteration_id} ({status_text})")
    lines.append("")

    # ---- Section: Summary -----------------------------------------------
    lines.append("## Summary")
    lines.append("")
    lines.append("| field | value |")
    lines.append("| --- | --- |")
    lines.append(f"| iteration_id | {iteration_id} |")
    lines.append(f"| status | {status_text} |")
    lines.append(f"| started_at | {_esc(str(started_at))} |")
    lines.append(f"| ended_at | {_esc(str(ended_at))} |")
    lines.append(f"| harness_version | {_esc(str(harness))} |")
    lines.append(f"| seed_issues | {len(data.get('seed_issues', []))} |")
    lines.append(f"| merged | {totals.get('merged', 0)} |")
    lines.append(f"| escalated | {totals.get('escalated', 0)} |")
    lines.append(f"| rejected | {totals.get('rejected', 0)} |")
    total_usd = totals.get("total_usd", 0.0)
    lines.append(f"| total_usd | ${total_usd:.4f} |")
    lines.append(f"| total_retries | {totals.get('total_retries', 0)} |")
    lines.append("")

    # ---- Section: Outcomes table ----------------------------------------
    lines.append("## Outcomes")
    lines.append("")
    lines.append("| # | title | outcome | PR | +ins | -del | files | retries | cost_usd |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for issue in issues:
        num = issue.get("number", "?")
        title = _esc(_trunc(str(issue.get("title") or ""), 35))
        outcome = _esc(str(issue.get("outcome") or ""))
        pr_num = issue.get("pr_number")
        pr_cell = f"#{pr_num}" if pr_num is not None else "—"
        ins = issue.get("diff_insertions", 0)
        dlt = issue.get("diff_deletions", 0)
        fls = issue.get("diff_files", 0)
        ret = issue.get("retries", 0)
        cost = issue.get("cost_usd", 0.0)
        lines.append(
            f"| {num} | {title} | {outcome} | {pr_cell} |"
            f" +{ins} | -{dlt} | {fls} | {ret} | ${cost:.4f} |"
        )
    lines.append("")

    # ---- Section: per-issue detail --------------------------------------
    for issue in issues:
        num = issue.get("number", "?")
        title = str(issue.get("title") or "")
        lines.append(f"## Issue #{num}: {title}")
        lines.append("")

        # Metadata table
        lines.append("| field | value |")
        lines.append("| --- | --- |")
        lines.append(f"| outcome | {_esc(str(issue.get('outcome') or ''))} |")
        pr_num = issue.get("pr_number")
        lines.append(f"| pr_number | {f'#{pr_num}' if pr_num is not None else '—'} |")
        ins = issue.get("diff_insertions", 0)
        dlt = issue.get("diff_deletions", 0)
        fls = issue.get("diff_files", 0)
        lines.append(f"| diff | +{ins}/-{dlt} across {fls} files |")
        lines.append(f"| retries | {issue.get('retries', 0)} |")
        cost = issue.get("cost_usd", 0.0)
        lines.append(f"| cost_usd | ${cost:.4f} |")
        lines.append(f"| provider | {_esc(str(issue.get('provider') or 'unavailable'))} |")
        lines.append(f"| model_id | {_esc(str(issue.get('model_id') or 'unavailable'))} |")
        lines.append("")

        # Transitions timeline
        transitions: list[dict[str, Any]] = issue.get("transitions") or []
        if transitions:
            lines.append("### Transitions")
            lines.append("")
            lines.append("| op | label | role | transitioned_at |")
            lines.append("| --- | --- | --- | --- |")
            for tr in transitions:
                op = _esc(str(tr.get("op") or ""))
                lbl = _esc(str(tr.get("label") or ""))
                role = _esc(str(tr.get("role") or "—"))
                ts = _esc(str(tr.get("transitioned_at") or ""))
                lines.append(f"| {op} | {lbl} | {role} | {ts} |")
            lines.append("")

        # Triage verdict
        triage_verdict = issue.get("triage_verdict")
        if triage_verdict:
            lines.append("### Triage verdict")
            lines.append("")
            lines.append(f"> {_esc(str(triage_verdict))}")
            lines.append("")

        # Escalation reason
        esc_reason = issue.get("escalation_reason")
        if esc_reason:
            lines.append("### Escalation reason")
            lines.append("")
            lines.append(f"**{_esc(str(esc_reason))}**")
            lines.append("")

    return "\n".join(lines)


# ----------------------------------------------------------------------
# Public: list_iterations_summary()
# ----------------------------------------------------------------------


def list_iterations_summary(state: State) -> str:
    """Render a summary table of all iterations for operator selection.

    Pure function of ``state`` -- produces a Markdown string with one
    row per iteration, suitable for display in the operator UI or CLI.
    """
    iterations = state.iteration_list()
    lines: list[str] = []
    lines.append("## Iterations")
    lines.append("")
    lines.append("| ID | Started | Ended | Issues | Status |")
    lines.append("| --- | --- | --- | --- | --- |")
    for it in iterations:
        it_id = it.get("iteration_id", "?")
        started = _esc(str(it.get("started_at") or ""))
        ended_raw = it.get("ended_at")
        ended = _esc(str(ended_raw)) if ended_raw else "—"
        seed = it.get("seed_issues") or []
        n_issues = len(seed) if isinstance(seed, list) else 0
        status = "open" if ended_raw is None else "ended"
        lines.append(f"| {it_id} | {started} | {ended} | {n_issues} | {status} |")
    lines.append("")
    return "\n".join(lines)


__all__ = ["assemble", "render", "list_iterations_summary"]
