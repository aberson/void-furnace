"""GitHub CLI runner for UI services.

`GhRunner` is a concrete class (NOT a Protocol) whose `gh_bin`
constructor argument is the single injection seam used by both
production code and tests. Tests pass `gh_bin=str(tmp_fixture / "fake_gh.sh")`
to swap in a deterministic stub.

KDD-13: every subprocess call is `shell=False` with `args` as a list.
On non-zero exit or JSON-parse failure, return an empty tuple and log a
warning -- UI render paths show "GH unreachable" instead of crashing.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# Coder posts a comment on the issue when it opens a PR; body contains
# `**PR:** #<number>` (markdown bold). We grep this to find the PR that
# corresponds to an issue, since `gh issue view` doesn't expose linked
# PRs cleanly for OPEN issues. If multiple PR references appear (coder
# opened more than one PR across retries — rare; usually the same PR is
# updated in place), the LAST one wins, which is the most recent.
_PR_REF_RE = re.compile(r"\*\*PR:\*\*\s*#(\d+)")

# Hard timeout for `gh` shells; matches the factory-side `_gh()` helper.
_GH_TIMEOUT_S: int = 30

# `--limit 200` matches the planned operator workspace size (50 open
# issues, 100 merged PRs); 200 covers headroom + closed issues if a
# future caller asks for them.
_GH_LIMIT: int = 200


@dataclass(frozen=True)
class GhIssue:
    """Minimal projection of `gh issue list --json number,title,labels,createdAt,updatedAt`.

    Labels are flattened from `[{"name": str}, ...]` into a tuple of
    label-name strings -- the UI never needs label colors / descriptions.
    """

    number: int
    title: str
    labels: tuple[str, ...]
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class GhPR:
    """Minimal projection of `gh pr list --json number,title,mergedAt,url`."""

    number: int
    title: str
    merged_at: str
    url: str


@dataclass(frozen=True)
class GhClosedIssue:
    """Minimal projection of `gh issue list --state closed` JSON output.

    Fields: ``number,title,labels,closedAt,stateReason``.

    `state_reason` is GitHub's machine-readable close reason
    (``"completed"`` | ``"not_planned"`` | ``"reopened"`` | ``""``) and
    is independent of the factory's terminal label. The Flow recently-
    completed view groups by the factory:* label (rejected / approved /
    needs-human / closed) because that's the factory-visible outcome;
    `state_reason` is kept for forensics + future use.
    """

    number: int
    title: str
    labels: tuple[str, ...]
    closed_at: str
    state_reason: str


@dataclass(frozen=True)
class PrComment:
    """One PR comment, projected from `gh pr view --json comments`.

    Used by the Flow detail view's "PR Comments" panel to surface critic /
    coder / triage verdict bodies without sending the operator to GitHub.
    """

    author: str
    body: str
    created_at: str


class GhRunner:
    """Thin wrapper around the `gh` CLI for read-only listing calls.

    Construct with `gh_bin="gh"` in production; tests pass a path to a
    deterministic stub script (`tmp_path / "fake_gh.sh"`). No
    environment-variable injection point on purpose -- the project's
    Config-knob surface stays lean, and a constructor argument is more
    obvious to readers than an env var that may or may not be set.
    """

    def __init__(self, gh_bin: str = "gh") -> None:
        self.gh_bin = gh_bin

    def list_issues(self, repo: str) -> tuple[GhIssue, ...]:
        """Return all open issues on `repo` as a tuple, oldest-first per `gh`'s default.

        On non-zero exit, JSON parse failure, missing-field, or timeout:
        log a warning and return `()`. UI render handles the empty tuple
        gracefully.
        """
        args = [
            self.gh_bin,
            "issue",
            "list",
            "--repo",
            repo,
            "--state",
            "open",
            "--limit",
            str(_GH_LIMIT),
            "--json",
            "number,title,labels,createdAt,updatedAt",
        ]
        raw = self._run_json(args)
        if not isinstance(raw, list):
            return ()
        out: list[GhIssue] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            number = item.get("number")
            title = item.get("title")
            if not isinstance(number, int) or not isinstance(title, str):
                continue
            labels_raw = item.get("labels") or []
            if not isinstance(labels_raw, list):
                labels_raw = []
            labels = tuple(
                lab["name"]
                for lab in labels_raw
                if isinstance(lab, dict) and isinstance(lab.get("name"), str)
            )
            created_at_raw = item.get("createdAt")
            created_at = created_at_raw if isinstance(created_at_raw, str) else ""
            updated_at_raw = item.get("updatedAt")
            updated_at = updated_at_raw if isinstance(updated_at_raw, str) else ""
            out.append(
                GhIssue(
                    number=number,
                    title=title,
                    labels=labels,
                    created_at=created_at,
                    updated_at=updated_at,
                )
            )
        return tuple(out)

    def list_recently_closed(self, repo: str, limit: int = 40) -> tuple[GhClosedIssue, ...]:
        """Return the most-recently-closed `limit` issues on `repo`.

        Backs the Flow "Recently completed" section (#127). The default
        ``limit=40`` over-fetches relative to the UI's display cap of 20
        so the service-layer factory-label filter can still surface a
        full screen of factory-touched closes when some closures are
        operator-only (closed-by-hand, no factory:* label).

        Returns a tuple in the same order ``gh`` provides — typically
        closed-at desc. Callers that need a guaranteed sort should
        re-sort. Empty tuple on any gh failure (matches `list_issues`).
        """
        args = [
            self.gh_bin,
            "issue",
            "list",
            "--repo",
            repo,
            "--state",
            "closed",
            "--limit",
            str(limit),
            "--json",
            "number,title,labels,closedAt,stateReason",
        ]
        raw = self._run_json(args)
        if not isinstance(raw, list):
            return ()
        out: list[GhClosedIssue] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            number = item.get("number")
            title = item.get("title")
            if not isinstance(number, int) or not isinstance(title, str):
                continue
            labels_raw = item.get("labels") or []
            if not isinstance(labels_raw, list):
                labels_raw = []
            labels = tuple(
                lab["name"]
                for lab in labels_raw
                if isinstance(lab, dict) and isinstance(lab.get("name"), str)
            )
            closed_at_raw = item.get("closedAt")
            closed_at = closed_at_raw if isinstance(closed_at_raw, str) else ""
            state_reason_raw = item.get("stateReason")
            state_reason = state_reason_raw if isinstance(state_reason_raw, str) else ""
            out.append(
                GhClosedIssue(
                    number=number,
                    title=title,
                    labels=labels,
                    closed_at=closed_at,
                    state_reason=state_reason,
                )
            )
        return tuple(out)

    def list_merged_prs(self, repo: str) -> tuple[GhPR, ...]:
        """Return all merged PRs on `repo` as a tuple.

        Same error semantics as `list_issues`.
        """
        args = [
            self.gh_bin,
            "pr",
            "list",
            "--repo",
            repo,
            "--state",
            "merged",
            "--limit",
            str(_GH_LIMIT),
            "--json",
            "number,title,mergedAt,url",
        ]
        raw = self._run_json(args)
        if not isinstance(raw, list):
            return ()
        out: list[GhPR] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            number = item.get("number")
            title = item.get("title")
            merged_at = item.get("mergedAt")
            url = item.get("url")
            if not isinstance(number, int) or not isinstance(title, str):
                continue
            if not isinstance(merged_at, str) or not isinstance(url, str):
                continue
            out.append(GhPR(number=number, title=title, merged_at=merged_at, url=url))
        return tuple(out)

    def merged_pr_numbers_on_master(self, repo: str) -> frozenset[int]:
        """PR numbers whose merge commit is still reachable from `master`.

        A merged PR only counts as "merged" on the Flow board while its merge
        commit remains on master. After an operator reset force-pushes master
        back to the seed commit (``scripts/reset-target.sh``), the reverted
        PRs' commits leave master's history -- so they drop out here and the
        merged-node count / "Recently completed" reflect what is actually built
        now, not stale GitHub merge history (operator report 2026-06-02:
        ``merged (3)`` counted two fresh merges + one reverted pre-reset merge).

        Two reads via the null-tolerant ``_run_json``: the merged PRs with
        their merge-commit oid, and master's last ~100 commit shas. A PR is
        "on master" iff its merge-commit oid is in that set (squash- and
        merge-commit strategies both land that oid on master). On a merged-PR
        read failure -> empty set. On a master-history read failure -> FALL
        BACK to counting every merged PR (prior behavior) rather than flicker
        merges to "closed" during a transient gh blip.
        """
        raw = self._run_json(
            [
                self.gh_bin,
                "pr",
                "list",
                "--repo",
                repo,
                "--state",
                "merged",
                "--limit",
                str(_GH_LIMIT),
                "--json",
                "number,mergeCommit",
            ]
        )
        if not isinstance(raw, list):
            return frozenset()
        all_numbers: set[int] = set()
        pr_commit: dict[int, str] = {}
        for item in raw:
            if not isinstance(item, dict):
                continue
            number = item.get("number")
            if not isinstance(number, int):
                continue
            all_numbers.add(number)
            merge_commit = item.get("mergeCommit")
            oid = merge_commit.get("oid") if isinstance(merge_commit, dict) else None
            if isinstance(oid, str) and oid:
                pr_commit[number] = oid
        if not all_numbers:
            return frozenset()
        master_raw = self._run_json(
            [self.gh_bin, "api", f"repos/{repo}/commits?sha=master&per_page=100"]
        )
        master_shas: set[str] = set()
        if isinstance(master_raw, list):
            for commit in master_raw:
                if isinstance(commit, dict) and isinstance(commit.get("sha"), str):
                    master_shas.add(commit["sha"])
        if not master_shas:
            # Couldn't read master history -- keep prior behavior (count all
            # merged PRs) rather than flicker every merge to "closed".
            return frozenset(all_numbers)
        return frozenset(num for num, oid in pr_commit.items() if oid in master_shas)

    def get_pr_number_for_issue(self, repo: str, issue_number: int) -> int | None:
        """Find the PR linked to `issue_number` via the coder's posted comment.

        The factory's coder posts a `## Dark Factory Coder` comment on the
        issue containing `**PR:** #<n>` when it opens a PR. We grep the
        issue's comments for that pattern and return the latest match.

        Returns None if no such comment exists (issue pre-coder), or on
        any gh failure (matches the `_run_json` empty-on-failure semantics).
        """
        args = [
            self.gh_bin,
            "issue",
            "view",
            str(issue_number),
            "--repo",
            repo,
            "--json",
            "comments",
        ]
        raw = self._run_json(args)
        if not isinstance(raw, dict):
            return None
        comments = raw.get("comments")
        if not isinstance(comments, list):
            return None
        latest: int | None = None
        for c in comments:
            if not isinstance(c, dict):
                continue
            body = c.get("body")
            if not isinstance(body, str):
                continue
            for match in _PR_REF_RE.finditer(body):
                try:
                    latest = int(match.group(1))
                except (TypeError, ValueError):
                    continue
        return latest

    def get_pr_labels_for_issue(self, repo: str, issue_number: int) -> tuple[str, ...]:
        """Return the RAW labels on the PR linked to ``issue_number``, or ``()``.

        Resolves the linked PR via :meth:`get_pr_number_for_issue` (which
        greps the coder's ``**PR:** #<n>`` comment), then fetches that
        PR's labels via ``gh pr view <n> --json labels``. The returned
        tuple is the FULL set of label-name strings on the PR with NO
        ``factory:*`` filtering -- this module stays label-vocabulary-
        agnostic (it does not import ``void_furnace.labels``); the
        caller (``flow_state``) filters to the factory:* vocabulary.

        Empty-on-failure throughout, consistent with the rest of the
        module: returns ``()`` when no linked PR exists (issue pre-coder)
        or on any gh failure (non-zero exit, parse error, timeout).
        """
        pr_number = self.get_pr_number_for_issue(repo, issue_number)
        if pr_number is None:
            return ()
        args = [
            self.gh_bin,
            "pr",
            "view",
            str(pr_number),
            "--repo",
            repo,
            "--json",
            "labels",
        ]
        raw = self._run_json(args)
        if not isinstance(raw, dict):
            return ()
        labels_raw = raw.get("labels")
        if not isinstance(labels_raw, list):
            return ()
        # Same flattening as list_issues: [{"name": str}, ...] -> tuple[str].
        return tuple(
            lab["name"]
            for lab in labels_raw
            if isinstance(lab, dict) and isinstance(lab.get("name"), str)
        )

    def get_pr_comments(self, repo: str, pr_number: int, limit: int = 10) -> tuple[PrComment, ...]:
        """Return the last `limit` comments on `pr_number` (newest last).

        Same error semantics as `list_issues` — empty tuple + warning log
        on subprocess / parse failure.
        """
        args = [
            self.gh_bin,
            "pr",
            "view",
            str(pr_number),
            "--repo",
            repo,
            "--json",
            "comments",
        ]
        raw = self._run_json(args)
        if not isinstance(raw, dict):
            return ()
        comments = raw.get("comments")
        if not isinstance(comments, list):
            return ()
        out: list[PrComment] = []
        for c in comments:
            if not isinstance(c, dict):
                continue
            author_obj = c.get("author")
            login = author_obj.get("login") if isinstance(author_obj, dict) else None
            author = login if isinstance(login, str) else ""
            body_raw = c.get("body")
            body = body_raw if isinstance(body_raw, str) else ""
            created_at_raw = c.get("createdAt")
            created_at = created_at_raw if isinstance(created_at_raw, str) else ""
            out.append(PrComment(author=author, body=body, created_at=created_at))
        # Newest last per gh's default order; tail to `limit` for the UI.
        return tuple(out[-limit:])

    # ------------------------------------------------------------------
    # internals
    # ------------------------------------------------------------------

    def _run_json(self, args: list[str]) -> object:
        """Run `gh` with `args`; return parsed JSON or `None` on any failure.

        Caller checks `isinstance(result, list)` (or expected shape) and
        falls back to empty tuple. Failure modes logged as
        `ui_gh.subprocess_failed` / `ui_gh.parse_failed` for substrate
        debugging.
        """
        try:
            result = subprocess.run(
                args,
                capture_output=True,
                text=True,
                shell=False,
                check=False,
                timeout=_GH_TIMEOUT_S,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            # Note: `extra` key MUST NOT be "args" -- it collides with
            # LogRecord's own `args` attribute and raises KeyError on
            # makeRecord. Use `cmd` instead.
            logger.warning(
                "ui_gh.subprocess_failed",
                extra={"cmd": args, "error": str(exc)},
            )
            return None
        if result.returncode != 0:
            logger.warning(
                "ui_gh.nonzero_exit",
                extra={
                    "cmd": args,
                    "returncode": result.returncode,
                    "stderr": result.stderr[:500],
                },
            )
            return None
        out = result.stdout.strip()
        if not out:
            return None
        try:
            return json.loads(out)
        except json.JSONDecodeError as exc:
            logger.warning(
                "ui_gh.parse_failed",
                extra={"cmd": args, "error": str(exc)},
            )
            return None
