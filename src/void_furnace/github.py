"""Thin wrapper around the `gh` CLI.

ALL `gh` calls use `subprocess.run(args=[...], shell=False)` (KDD-13).
Wrapped with `tenacity` for transient failures (rate-limit, 5xx).
"""

from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path
from typing import Any

from tenacity import (
    RetryCallState,
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

logger = logging.getLogger(__name__)


class GhError(RuntimeError):
    """Raised when `gh` exits non-zero."""

    def __init__(self, args: list[str], returncode: int, stderr: str) -> None:
        super().__init__(f"gh {' '.join(args)} -> {returncode}: {stderr.strip()}")
        self.args_list = args
        self.returncode = returncode
        self.stderr = stderr


class GhTransient(GhError):
    """gh failure that should be retried (rate-limit, 5xx)."""


_TRANSIENT_MARKERS = (
    "rate limit",
    "secondary rate limit",
    "abuse",
    "could not resolve host",
    "timeout",
    "503 ",
    "502 ",
    "504 ",
    "500 ",
)


def _classify_error(stderr: str) -> bool:
    s = stderr.lower()
    return any(m in s for m in _TRANSIENT_MARKERS)


# `gh pr checks` exits NON-ZERO and writes "no checks reported on the
# '<branch>' branch" to stderr when the PR's head branch has NO CI checks at
# all. On a no-CI target that is the normal steady state, not a fault -- this
# marker is what lets ``get_pr_checks`` distinguish it from a REAL failure
# (auth, missing PR, an unreadable-field gh drift), which carries different
# stderr and still raises.
_NO_CHECKS_MARKER = "no checks reported"


def _gh_log(_state: RetryCallState) -> None:  # pragma: no cover (sleep hook)
    pass


@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=10),
    retry=retry_if_exception_type(GhTransient),
    reraise=True,
)
def _gh(args: list[str], cwd: Path | None = None, timeout_s: int = 30) -> str:
    """Run `gh` with args list. Returns stdout. Raises GhError on non-zero exit.

    KDD-13: args=[...], shell=False.

    A `subprocess.TimeoutExpired` (gh hung past `timeout_s`) is treated as
    transient and re-raised as `GhTransient` so tenacity retries it.
    """
    full = ["gh", *args]
    try:
        result = subprocess.run(  # noqa: PLW1510 — explicit returncode handling below
            full,
            capture_output=True,
            text=True,
            shell=False,
            cwd=str(cwd) if cwd is not None else None,
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired as exc:
        raise GhTransient(full, -1, f"gh timed out after {timeout_s}s: {exc}") from exc
    if result.returncode != 0:
        if _classify_error(result.stderr):
            raise GhTransient(full, result.returncode, result.stderr)
        raise GhError(full, result.returncode, result.stderr)
    return result.stdout


def _gh_json(args: list[str], cwd: Path | None = None) -> Any:
    out = _gh(args, cwd=cwd)
    return json.loads(out) if out.strip() else None


# ----------------------------------------------------------------------
# Public API
# ----------------------------------------------------------------------


def list_issues_by_label(repo: str, label: str) -> list[dict[str, Any]]:
    out = _gh_json(
        [
            "issue",
            "list",
            "--repo",
            repo,
            "--label",
            label,
            "--state",
            "open",
            "--json",
            "number,title,body,labels",
        ]
    )
    if not isinstance(out, list):
        return []
    return [dict(item) for item in out]


def get_issue(repo: str, number: int) -> dict[str, Any]:
    out = _gh_json(
        [
            "issue",
            "view",
            str(number),
            "--repo",
            repo,
            "--json",
            "number,title,body,labels,state",
        ]
    )
    if not isinstance(out, dict):
        raise GhError(["issue", "view"], 0, "unexpected non-dict from gh")
    return dict(out)


def get_pr_for_issue(repo: str, issue_number: int) -> dict[str, Any] | None:
    """Find the open PR that closes the given issue (via closingIssuesReferences)."""
    out = _gh_json(
        [
            "pr",
            "list",
            "--repo",
            repo,
            "--state",
            "open",
            "--json",
            "number,headRefName,headRefOid,closingIssuesReferences,labels",
        ]
    )
    if not isinstance(out, list):
        return None
    for pr in out:
        refs = pr.get("closingIssuesReferences") or []
        for ref in refs:
            if isinstance(ref, dict) and ref.get("number") == issue_number:
                return dict(pr)
    return None


def get_pr_diff(repo: str, pr_number: int) -> str:
    return _gh(["pr", "diff", str(pr_number), "--repo", repo])


def get_pr_head_sha(repo: str, pr_number: int) -> str:
    """Return the PR's current head SHA.

    Thin wrapper around ``gh pr view ... --json headRefOid``. Returns the
    SHA string on success; raises :class:`GhError` if the field is
    missing or the call fails. Used by R7's offline replay framework
    to anchor the replay against a specific commit + correlate with the
    original critic comment's idempotency marker.
    """
    out = _gh_json(
        [
            "pr",
            "view",
            str(pr_number),
            "--repo",
            repo,
            "--json",
            "number,headRefOid,closingIssuesReferences,body,title",
        ]
    )
    if not isinstance(out, dict):
        raise GhError(["pr", "view"], 0, "unexpected non-dict from gh pr view")
    sha = out.get("headRefOid")
    if not isinstance(sha, str) or not sha:
        raise GhError(["pr", "view"], 0, "headRefOid missing from gh pr view output")
    return sha


def get_pr_view(repo: str, pr_number: int) -> dict[str, Any]:
    """Return a PR's metadata dict (number, headRefOid, body, closing refs).

    Companion to :func:`get_pr_head_sha` for callers (R7 replay) that
    need the full metadata bundle including ``closingIssuesReferences``
    so they can resolve the linked issue's spec body.
    """
    out = _gh_json(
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
    if not isinstance(out, dict):
        raise GhError(["pr", "view"], 0, "unexpected non-dict from gh pr view")
    return dict(out)


def get_pr_comments(repo: str, pr_number: int) -> list[dict[str, Any]]:
    """Return PR conversation comments (NOT line-level review comments).

    Returns a list of dicts in chronological order (oldest first).
    Each dict has at least: ``body`` (str), ``createdAt`` (ISO 8601 str).
    Empty list on missing PR or unexpected gh response shape.

    The validator role posts its verdict comments via ``gh.comment`` which
    calls ``gh issue comment <pr_number>``. On a PR, that creates a
    conversation comment (top-level), NOT a line-level review comment.
    So this helper fetches the conversation comments (``gh pr view ...
    --json comments``), which is where validator verdicts live.
    """
    out = _gh_json(
        [
            "pr",
            "view",
            str(pr_number),
            "--repo",
            repo,
            "--json",
            "comments",
        ]
    )
    if not isinstance(out, dict):
        return []
    comments = out.get("comments")
    if not isinstance(comments, list):
        return []
    return [dict(item) for item in comments if isinstance(item, dict)]


def get_pr_checks(repo: str, pr_number: int) -> list[dict[str, Any]]:
    """Return the PR's CI checks, or ``[]`` when the target has no checks.

    A no-CI target makes ``gh pr checks`` exit non-zero with the "no checks
    reported" stderr signature (see :data:`_NO_CHECKS_MARKER`). That is benign
    -- the PR simply has no checks -- so it is swallowed to an empty list at
    INFO rather than surfacing the ``GhError`` as a per-tick WARNING in the
    validator / auto-merge callers. Two failure classes are deliberately NOT
    swallowed: a ``GhTransient`` (rate-limit / 5xx / host-resolution) is
    re-raised so tenacity's retry + the callers' transient handling still
    apply, and any OTHER ``GhError`` (auth failure, missing PR, gh field drift)
    propagates as before -- only the exact no-checks signature returns ``[]``.
    """
    try:
        out = _gh_json(
            [
                "pr",
                "checks",
                str(pr_number),
                "--repo",
                repo,
                "--json",
                "name,status,conclusion",
            ]
        )
    except GhTransient:
        # Retryable (rate-limit / 5xx / timeout): never masquerade as no-checks.
        raise
    except GhError as exc:
        if _NO_CHECKS_MARKER in (exc.stderr or "").lower():
            logger.info(
                "github.get_pr_checks.no_checks_reported",
                extra={"repo": repo, "pr": pr_number},
            )
            return []
        raise
    if not isinstance(out, list):
        return []
    return [dict(item) for item in out]


def add_label(repo: str, issue_number: int, label: str) -> None:
    _gh(
        [
            "issue",
            "edit",
            str(issue_number),
            "--repo",
            repo,
            "--add-label",
            label,
        ]
    )


def remove_label(repo: str, issue_number: int, label: str) -> None:
    _gh(
        [
            "issue",
            "edit",
            str(issue_number),
            "--repo",
            repo,
            "--remove-label",
            label,
        ]
    )


def comment(repo: str, issue_number: int, body: str) -> None:
    _gh(
        [
            "issue",
            "comment",
            str(issue_number),
            "--repo",
            repo,
            "--body",
            body,
        ]
    )


def edit_issue_body(repo: str, issue_number: int, body: str) -> None:
    """Replace an issue's body text in-place via ``gh issue edit --body``.

    Used by the readiness gate's automated spec-enrichment path (Phase RG
    Step 4) to append a deterministic enrichment clause to an ENRICHABLE
    issue's spec. Mirrors :func:`add_label` / :func:`comment`: a thin
    ``args=[...], shell=False`` wrapper (KDD-13) with the tenacity retry the
    shared ``_gh`` helper carries. ``body`` fully replaces the existing body
    (the caller passes the already-assembled ``old_body + enrichment``).
    """
    _gh(
        [
            "issue",
            "edit",
            str(issue_number),
            "--repo",
            repo,
            "--body",
            body,
        ]
    )


def merge_pr(
    repo: str,
    pr_number: int,
    squash: bool = True,
    delete_branch: bool = True,
) -> None:
    args = ["pr", "merge", str(pr_number), "--repo", repo]
    if squash:
        args.append("--squash")
    if delete_branch:
        args.append("--delete-branch")
    _gh(args)


def close_issue(repo: str, issue_number: int, comment_body: str | None = None) -> None:
    args = ["issue", "close", str(issue_number), "--repo", repo]
    if comment_body is not None:
        args.extend(["--comment", comment_body])
    _gh(args)


def fetch_repo_file(repo: str, path: str, ref: str = "HEAD") -> str:
    """Fetch a single file from `repo` at `ref` via `gh api`.

    Used by triage / coder workflows to load governance documents
    (MISSION.md, FACTORY_RULES.md, CLAUDE.md). Raises GhError if the file
    is missing or the API call fails.
    """
    return _gh(
        [
            "api",
            "-H",
            "Accept: application/vnd.github.raw",
            f"/repos/{repo}/contents/{path}?ref={ref}",
        ]
    )


def list_merged_prs(repo: str, limit: int = 50) -> list[dict[str, Any]]:
    """Return recently merged PRs for ``repo``.

    Used by the VL UI judge sweep (Phase OMR Step 10). Returns a list of
    dicts with at least ``number`` (int) and ``headRefOid`` (str) as returned
    by the gh CLI ``--json`` option.

    Raises :class:`GhError` on failure (the sweep caller handles it).
    """
    data = _gh_json(
        [
            "pr",
            "list",
            "--repo",
            repo,
            "--state",
            "merged",
            "--limit",
            str(limit),
            "--json",
            "number,headRefOid",
        ]
    )
    if not isinstance(data, list):
        return []
    return data


def create_pr(
    repo: str,
    head: str,
    base: str,
    title: str,
    body: str,
) -> int:
    """Create a PR; returns its number."""
    out = _gh(
        [
            "pr",
            "create",
            "--repo",
            repo,
            "--head",
            head,
            "--base",
            base,
            "--title",
            title,
            "--body",
            body,
        ]
    )
    # `gh pr create` prints the PR URL; the trailing path component is the PR number.
    last = out.strip().splitlines()[-1] if out.strip() else ""
    if "/" in last:
        try:
            return int(last.rsplit("/", 1)[-1])
        except ValueError as exc:
            raise GhError(["pr", "create"], 0, f"could not parse PR number from {out!r}") from exc
    raise GhError(["pr", "create"], 0, f"unexpected pr create output: {out!r}")
