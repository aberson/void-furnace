"""Behavior tests for GhRunner -- the JSON-to-dataclass projection layer.

Every other UI test stubs `_StubGhRunner` directly, leaving the real
parser logic (subprocess invocation, stdout-JSON parsing, dataclass
projection) unvalidated. These tests close that gap by mocking
`subprocess.run` at the boundary and feeding hand-crafted JSON payloads
that match the documented `gh --json` output shapes.

Coverage:
  - happy path -> list of dataclass instances with correct fields
  - empty `[]` JSON -> empty tuple
  - non-zero exit -> empty tuple + warning logged
  - JSON parse failure -> empty tuple + warning logged
  - missing-field item in JSON -> skipped silently (degraded shape)
"""

from __future__ import annotations

import logging
import subprocess
from dataclasses import dataclass
from typing import Any

import pytest

from void_furnace_ui.services import _gh
from void_furnace_ui.services._gh import GhClosedIssue, GhIssue, GhPR, GhRunner, PrComment

# Hand-crafted JSON matching the live `gh issue list --json ...` shape.
# Two issues: one with two labels, one with empty labels list.
GH_ISSUE_LIST_PAYLOAD = """[
  {
    "number": 10,
    "title": "Test that the identity assertion passes",
    "labels": [{"name": "factory:accepted"}, {"name": "enhancement"}],
    "createdAt": "2026-05-13T04:48:01Z",
    "updatedAt": "2026-05-13T05:12:33Z"
  },
  {
    "number": 7,
    "title": "Another open issue",
    "labels": [],
    "createdAt": "2026-05-10T12:00:00Z",
    "updatedAt": "2026-05-10T12:00:00Z"
  }
]"""


GH_PR_LIST_PAYLOAD = """[
  {
    "number": 9,
    "title": "feat: HI-5 identity tests",
    "mergedAt": "2026-05-15T08:00:00Z",
    "url": "https://github.com/aberson/void_furnace_calc/pull/9"
  },
  {
    "number": 8,
    "title": "feat: Streamlit UI scaffold",
    "mergedAt": "2026-05-14T08:00:00Z",
    "url": "https://github.com/aberson/void_furnace_calc/pull/8"
  }
]"""


@dataclass
class _FakeRun:
    returncode: int
    stdout: str = ""
    stderr: str = ""


def _patch_subprocess(
    monkeypatch: pytest.MonkeyPatch,
    *,
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
) -> list[list[str]]:
    """Patch `subprocess.run` inside `_gh` to return a canned result.

    Returns a `calls` list capturing every `args` list passed to the
    fake -- lets tests assert which gh subcommand was invoked.
    """
    calls: list[list[str]] = []

    def fake_run(args: list[str], **_kwargs: Any) -> _FakeRun:
        calls.append(list(args))
        return _FakeRun(returncode=returncode, stdout=stdout, stderr=stderr)

    monkeypatch.setattr(_gh.subprocess, "run", fake_run)
    return calls


# ---------------------------------------------------------------------------
# list_issues
# ---------------------------------------------------------------------------


def test_list_issues_parses_json_to_dataclasses(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two-item payload -> two GhIssue records with parsed fields."""
    _patch_subprocess(monkeypatch, returncode=0, stdout=GH_ISSUE_LIST_PAYLOAD)

    runner = GhRunner(gh_bin="gh")
    issues = runner.list_issues("aberson/void_furnace_calc")

    assert len(issues) == 2
    assert all(isinstance(i, GhIssue) for i in issues)

    # First issue: two labels in the documented order.
    first = issues[0]
    assert first.number == 10
    assert first.title == "Test that the identity assertion passes"
    # Labels projected as tuple of strings, preserving JSON order.
    assert first.labels == ("factory:accepted", "enhancement")
    assert first.created_at == "2026-05-13T04:48:01Z"
    assert first.updated_at == "2026-05-13T05:12:33Z"

    # Second issue: empty labels tuple.
    second = issues[1]
    assert second.number == 7
    assert second.labels == ()


def test_list_issues_invokes_gh_with_expected_args(monkeypatch: pytest.MonkeyPatch) -> None:
    """The args list passed to subprocess.run MUST request the json fields the parser depends on."""
    calls = _patch_subprocess(monkeypatch, returncode=0, stdout="[]")

    GhRunner(gh_bin="gh").list_issues("owner/repo")

    assert len(calls) == 1
    args = calls[0]
    # Sanity: gh + subcommand + repo flag.
    assert args[0] == "gh"
    assert args[1:3] == ["issue", "list"]
    assert "--repo" in args
    assert "owner/repo" in args
    assert "--state" in args and "open" in args
    # The four json fields the parser needs.
    assert "--json" in args
    json_idx = args.index("--json")
    fields = args[json_idx + 1]
    assert "number" in fields
    assert "title" in fields
    assert "labels" in fields
    assert "createdAt" in fields
    assert "updatedAt" in fields


def test_list_issues_empty_json_array_returns_empty_tuple(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gh returning `[]` -> empty tuple (not None, not [])."""
    _patch_subprocess(monkeypatch, returncode=0, stdout="[]")
    issues = GhRunner(gh_bin="gh").list_issues("owner/repo")
    assert issues == ()
    assert isinstance(issues, tuple)


def test_list_issues_nonzero_exit_returns_empty_and_logs(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """gh failing -> empty tuple AND `ui_gh.nonzero_exit` warning emitted."""
    _patch_subprocess(
        monkeypatch,
        returncode=1,
        stdout="",
        stderr="gh: not authenticated",
    )

    with caplog.at_level(logging.WARNING, logger="void_furnace_ui.services._gh"):
        issues = GhRunner(gh_bin="gh").list_issues("owner/repo")

    assert issues == ()
    # Substrate-debug invariant: the warning must surface.
    assert any("ui_gh.nonzero_exit" in rec.message for rec in caplog.records)


def test_list_issues_invalid_json_returns_empty_and_logs(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """gh returning garbage JSON -> empty tuple AND `ui_gh.parse_failed` warning."""
    _patch_subprocess(monkeypatch, returncode=0, stdout="not json at all {{{")

    with caplog.at_level(logging.WARNING, logger="void_furnace_ui.services._gh"):
        issues = GhRunner(gh_bin="gh").list_issues("owner/repo")

    assert issues == ()
    assert any("ui_gh.parse_failed" in rec.message for rec in caplog.records)


def test_list_issues_empty_stdout_returns_empty_tuple(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gh returning blank stdout -> empty tuple (None from _run_json, not crash)."""
    _patch_subprocess(monkeypatch, returncode=0, stdout="")
    issues = GhRunner(gh_bin="gh").list_issues("owner/repo")
    assert issues == ()


def test_list_issues_skips_items_missing_required_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An item missing number/title is skipped; well-formed items still land."""
    payload = """[
      {"number": 1, "title": "ok"},
      {"number": 2},
      {"title": "no-number"},
      {"number": "not-an-int", "title": "wrong-type"},
      {"number": 3, "title": "also-ok", "labels": [{"name": "x"}]}
    ]"""
    _patch_subprocess(monkeypatch, returncode=0, stdout=payload)

    issues = GhRunner(gh_bin="gh").list_issues("owner/repo")

    # Only items 1 + 3 (3 has fields, others are missing one or wrong-typed).
    assert [i.number for i in issues] == [1, 3]


def test_list_issues_handles_malformed_label_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    """A label entry that's not a `{name: str}` dict is silently skipped, not crashed on."""
    payload = """[
      {
        "number": 1,
        "title": "t",
        "labels": [{"name": "ok"}, "not-a-dict", {"no-name": "x"}, {"name": 99}],
        "createdAt": "",
        "updatedAt": ""
      }
    ]"""
    _patch_subprocess(monkeypatch, returncode=0, stdout=payload)

    issues = GhRunner(gh_bin="gh").list_issues("owner/repo")
    assert len(issues) == 1
    # Only the well-formed `{"name": "ok"}` survives.
    assert issues[0].labels == ("ok",)


# ---------------------------------------------------------------------------
# list_merged_prs
# ---------------------------------------------------------------------------


def test_list_merged_prs_parses_json_to_dataclasses(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_subprocess(monkeypatch, returncode=0, stdout=GH_PR_LIST_PAYLOAD)

    prs = GhRunner(gh_bin="gh").list_merged_prs("aberson/void_furnace_calc")

    assert len(prs) == 2
    assert all(isinstance(p, GhPR) for p in prs)

    first = prs[0]
    assert first.number == 9
    assert first.title == "feat: HI-5 identity tests"
    assert first.merged_at == "2026-05-15T08:00:00Z"
    assert first.url == "https://github.com/aberson/void_furnace_calc/pull/9"


def test_list_merged_prs_invokes_gh_with_merged_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _patch_subprocess(monkeypatch, returncode=0, stdout="[]")

    GhRunner(gh_bin="gh").list_merged_prs("owner/repo")

    assert len(calls) == 1
    args = calls[0]
    assert args[0:3] == ["gh", "pr", "list"]
    assert "--state" in args and "merged" in args
    json_idx = args.index("--json")
    fields = args[json_idx + 1]
    assert "number" in fields and "title" in fields
    assert "mergedAt" in fields and "url" in fields


def test_list_merged_prs_nonzero_exit_returns_empty(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _patch_subprocess(monkeypatch, returncode=2, stderr="boom")
    with caplog.at_level(logging.WARNING, logger="void_furnace_ui.services._gh"):
        prs = GhRunner(gh_bin="gh").list_merged_prs("owner/repo")
    assert prs == ()
    assert any("ui_gh.nonzero_exit" in rec.message for rec in caplog.records)


def test_list_merged_prs_invalid_json_returns_empty(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _patch_subprocess(monkeypatch, returncode=0, stdout="<<garbage>>")
    with caplog.at_level(logging.WARNING, logger="void_furnace_ui.services._gh"):
        prs = GhRunner(gh_bin="gh").list_merged_prs("owner/repo")
    assert prs == ()
    assert any("ui_gh.parse_failed" in rec.message for rec in caplog.records)


def test_list_merged_prs_skips_items_missing_required_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR records missing mergedAt or url are dropped (parser is strict on full shape)."""
    payload = """[
      {"number": 1, "title": "ok", "mergedAt": "2026-05-15T00:00:00Z", "url": "u"},
      {"number": 2, "title": "no-merge-at", "url": "u"},
      {"number": 3, "title": "no-url", "mergedAt": "2026-05-15T00:00:00Z"}
    ]"""
    _patch_subprocess(monkeypatch, returncode=0, stdout=payload)

    prs = GhRunner(gh_bin="gh").list_merged_prs("owner/repo")
    assert [p.number for p in prs] == [1]


# ---------------------------------------------------------------------------
# list_recently_closed (#127 — Flow "Recently completed")
# ---------------------------------------------------------------------------


GH_CLOSED_ISSUE_LIST_PAYLOAD = """[
  {
    "number": 55,
    "title": "[soak-v1] CLI: add --version flag",
    "labels": [{"name": "factory:rejected"}],
    "closedAt": "2026-05-29T20:42:01Z",
    "stateReason": "not_planned"
  },
  {
    "number": 54,
    "title": "[soak-v1] Add floor and ceil to ops module",
    "labels": [{"name": "factory:rejected"}, {"name": "enhancement"}],
    "closedAt": "2026-05-29T20:33:12Z",
    "stateReason": "not_planned"
  }
]"""


def test_list_recently_closed_parses_json_to_dataclasses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two-item closed-issue payload -> two GhClosedIssue records."""
    _patch_subprocess(monkeypatch, returncode=0, stdout=GH_CLOSED_ISSUE_LIST_PAYLOAD)

    closed = GhRunner(gh_bin="gh").list_recently_closed("aberson/void_furnace_calc")

    assert len(closed) == 2
    assert all(isinstance(c, GhClosedIssue) for c in closed)

    first = closed[0]
    assert first.number == 55
    assert first.title == "[soak-v1] CLI: add --version flag"
    assert first.labels == ("factory:rejected",)
    assert first.closed_at == "2026-05-29T20:42:01Z"
    assert first.state_reason == "not_planned"


def test_list_recently_closed_invokes_gh_with_closed_state_and_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """args list MUST request --state closed AND closedAt + stateReason fields."""
    calls = _patch_subprocess(monkeypatch, returncode=0, stdout="[]")

    GhRunner(gh_bin="gh").list_recently_closed("owner/repo")

    assert len(calls) == 1
    args = calls[0]
    assert args[0:3] == ["gh", "issue", "list"]
    assert "--state" in args and "closed" in args
    assert "--repo" in args and "owner/repo" in args
    json_idx = args.index("--json")
    fields = args[json_idx + 1]
    assert "number" in fields and "title" in fields
    assert "labels" in fields
    assert "closedAt" in fields
    assert "stateReason" in fields


def test_list_recently_closed_respects_limit_parameter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``limit=7`` -> ``--limit 7`` in the gh args."""
    calls = _patch_subprocess(monkeypatch, returncode=0, stdout="[]")

    GhRunner(gh_bin="gh").list_recently_closed("owner/repo", limit=7)

    assert "--limit" in calls[0]
    assert "7" in calls[0]


def test_list_recently_closed_nonzero_exit_returns_empty(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """gh failing -> empty tuple + nonzero-exit warning."""
    _patch_subprocess(monkeypatch, returncode=1, stderr="gh: HTTP 403")

    with caplog.at_level(logging.WARNING, logger="void_furnace_ui.services._gh"):
        closed = GhRunner(gh_bin="gh").list_recently_closed("owner/repo")

    assert closed == ()
    assert any("ui_gh.nonzero_exit" in rec.message for rec in caplog.records)


def test_list_recently_closed_invalid_json_returns_empty(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """gh emitting garbage JSON -> empty tuple + parse_failed warning."""
    _patch_subprocess(monkeypatch, returncode=0, stdout="<<garbage>>")

    with caplog.at_level(logging.WARNING, logger="void_furnace_ui.services._gh"):
        closed = GhRunner(gh_bin="gh").list_recently_closed("owner/repo")

    assert closed == ()
    assert any("ui_gh.parse_failed" in rec.message for rec in caplog.records)


def test_list_recently_closed_skips_items_missing_required_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Items missing number/title are dropped; closedAt + stateReason default to ''."""
    payload = """[
      {"number": 1, "title": "ok"},
      {"number": 2},
      {"title": "no-number"},
      {"number": 3, "title": "no-meta", "labels": [{"name": "x"}]}
    ]"""
    _patch_subprocess(monkeypatch, returncode=0, stdout=payload)

    closed = GhRunner(gh_bin="gh").list_recently_closed("owner/repo")

    # Items 1 + 3 survive; 1 has empty closed_at + state_reason; 3 has label.
    assert [c.number for c in closed] == [1, 3]
    assert closed[0].closed_at == ""
    assert closed[0].state_reason == ""
    assert closed[1].labels == ("x",)


# ---------------------------------------------------------------------------
# subprocess failure mode
# ---------------------------------------------------------------------------


def test_subprocess_timeout_returns_empty(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`subprocess.TimeoutExpired` -> empty tuple + `ui_gh.subprocess_failed` warning."""

    def fake_run(args: list[str], **kwargs: Any) -> None:
        raise subprocess.TimeoutExpired(cmd=args, timeout=kwargs.get("timeout", 30))

    monkeypatch.setattr(_gh.subprocess, "run", fake_run)

    with caplog.at_level(logging.WARNING, logger="void_furnace_ui.services._gh"):
        issues = GhRunner(gh_bin="gh").list_issues("owner/repo")

    assert issues == ()
    assert any("ui_gh.subprocess_failed" in rec.message for rec in caplog.records)


def test_subprocess_oserror_returns_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    """`OSError` (e.g. gh binary not found mid-call) -> empty tuple."""

    def fake_run(args: list[str], **_kwargs: Any) -> None:
        raise OSError("gh not found")

    monkeypatch.setattr(_gh.subprocess, "run", fake_run)
    assert GhRunner(gh_bin="gh").list_issues("owner/repo") == ()
    assert GhRunner(gh_bin="gh").list_merged_prs("owner/repo") == ()


# ---------------------------------------------------------------------------
# get_pr_number_for_issue
# ---------------------------------------------------------------------------


_TRIAGE_BODY = "## Dark Factory Triage\\n\\n**Verdict:** ACCEPT\\n\\n**Reason:** scoped"
_CODER_WITH_PR_BODY = (
    "## Dark Factory Coder\\n\\n**Outcome:** PR_OPENED\\n"
    "**PR:** #24\\n**Branch:** factory/issue-23-X"
)
GH_ISSUE_COMMENTS_WITH_PR_REF = (
    '{\n  "comments": [\n'
    f'    {{"body": "{_TRIAGE_BODY}"}},\n'
    f'    {{"body": "{_CODER_WITH_PR_BODY}"}}\n'
    "  ]\n}"
)


GH_ISSUE_COMMENTS_TWO_PR_REFS = """{
  "comments": [
    {"body": "## Dark Factory Coder\\n\\n**PR:** #24"},
    {"body": "## Dark Factory Coder\\n\\n**PR:** #25"}
  ]
}"""


GH_ISSUE_COMMENTS_NO_PR_REF = """{
  "comments": [
    {"body": "## Dark Factory Triage\\n\\n**Verdict:** ACCEPT"}
  ]
}"""


def test_get_pr_number_for_issue_finds_latest_pr_ref(monkeypatch: pytest.MonkeyPatch) -> None:
    """Multiple `**PR:** #N` matches → returns the LAST (most recent retry)."""
    _patch_subprocess(monkeypatch, returncode=0, stdout=GH_ISSUE_COMMENTS_TWO_PR_REFS)

    pr = GhRunner(gh_bin="gh").get_pr_number_for_issue("owner/repo", 23)

    assert pr == 25


def test_get_pr_number_for_issue_parses_single_ref(monkeypatch: pytest.MonkeyPatch) -> None:
    """Single coder PR ref → returns the linked PR number."""
    _patch_subprocess(monkeypatch, returncode=0, stdout=GH_ISSUE_COMMENTS_WITH_PR_REF)

    pr = GhRunner(gh_bin="gh").get_pr_number_for_issue("owner/repo", 23)

    assert pr == 24


def test_get_pr_number_for_issue_returns_none_when_no_pr_ref(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue has comments but none mention `**PR:** #N` (pre-coder state)."""
    _patch_subprocess(monkeypatch, returncode=0, stdout=GH_ISSUE_COMMENTS_NO_PR_REF)

    pr = GhRunner(gh_bin="gh").get_pr_number_for_issue("owner/repo", 23)

    assert pr is None


def test_get_pr_number_for_issue_returns_none_on_gh_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gh exits non-zero → None (matches list_issues empty-on-failure semantics)."""
    _patch_subprocess(monkeypatch, returncode=1, stderr="gh: HTTP 404")

    pr = GhRunner(gh_bin="gh").get_pr_number_for_issue("owner/repo", 23)

    assert pr is None


def test_get_pr_number_for_issue_args_target_correct_repo_and_issue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify the gh invocation uses the exact issue + repo + json fields the parser needs."""
    calls = _patch_subprocess(monkeypatch, returncode=0, stdout='{"comments":[]}')

    GhRunner(gh_bin="gh").get_pr_number_for_issue("owner/repo", 99)

    assert calls == [["gh", "issue", "view", "99", "--repo", "owner/repo", "--json", "comments"]]


# ---------------------------------------------------------------------------
# get_pr_labels_for_issue (F1 — review-span effective-state reconciliation)
# ---------------------------------------------------------------------------


# Real-shape `gh pr view <n> --json labels` output (two labels, one of
# them a factory:* lifecycle label).
GH_PR_LABELS_PAYLOAD = """{
  "labels": [
    {"name": "factory:needs-review"},
    {"name": "enhancement"}
  ]
}"""


def test_get_pr_labels_for_issue_returns_raw_labels(monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue -> linked PR -> PR labels flattened to a RAW tuple (no factory:* filter).

    Two subprocess calls: first the `issue view --json comments` to find
    `**PR:** #24`, then `pr view 24 --json labels`. Returns the full
    label set including non-factory labels — flow_state filters.
    """
    calls: list[list[str]] = []

    def fake_run(args: list[str], **_kwargs: Any) -> _FakeRun:
        calls.append(list(args))
        if args[1:3] == ["issue", "view"]:
            return _FakeRun(returncode=0, stdout=GH_ISSUE_COMMENTS_WITH_PR_REF)
        # pr view --json labels
        return _FakeRun(returncode=0, stdout=GH_PR_LABELS_PAYLOAD)

    monkeypatch.setattr(_gh.subprocess, "run", fake_run)

    labels = GhRunner(gh_bin="gh").get_pr_labels_for_issue("owner/repo", 23)

    # RAW: both labels, factory:* NOT filtered out at this layer.
    assert labels == ("factory:needs-review", "enhancement")
    # Two gh calls in order: comments lookup, then PR labels.
    assert calls[0][1:3] == ["issue", "view"]
    assert calls[1] == ["gh", "pr", "view", "24", "--repo", "owner/repo", "--json", "labels"]


def test_get_pr_labels_for_issue_returns_empty_when_no_linked_pr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No `**PR:** #N` comment (issue pre-coder) -> () and NO pr-view call."""
    calls: list[list[str]] = []

    def fake_run(args: list[str], **_kwargs: Any) -> _FakeRun:
        calls.append(list(args))
        return _FakeRun(returncode=0, stdout=GH_ISSUE_COMMENTS_NO_PR_REF)

    monkeypatch.setattr(_gh.subprocess, "run", fake_run)

    labels = GhRunner(gh_bin="gh").get_pr_labels_for_issue("owner/repo", 23)

    assert labels == ()
    # Only the issue-view call fired; no pr-view since there is no PR.
    assert len(calls) == 1
    assert calls[0][1:3] == ["issue", "view"]


def test_get_pr_labels_for_issue_returns_empty_on_pr_view_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR resolved but `gh pr view` fails (non-zero) -> () (empty-on-failure)."""

    def fake_run(args: list[str], **_kwargs: Any) -> _FakeRun:
        if args[1:3] == ["issue", "view"]:
            return _FakeRun(returncode=0, stdout=GH_ISSUE_COMMENTS_WITH_PR_REF)
        return _FakeRun(returncode=1, stderr="gh: HTTP 404")

    monkeypatch.setattr(_gh.subprocess, "run", fake_run)

    labels = GhRunner(gh_bin="gh").get_pr_labels_for_issue("owner/repo", 23)
    assert labels == ()


def test_get_pr_labels_for_issue_skips_malformed_label_entries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-`{name: str}` label entries are skipped (same flattening as list_issues)."""
    malformed = """{
      "labels": [{"name": "factory:approved"}, "not-a-dict", {"no-name": "x"}, {"name": 7}]
    }"""

    def fake_run(args: list[str], **_kwargs: Any) -> _FakeRun:
        if args[1:3] == ["issue", "view"]:
            return _FakeRun(returncode=0, stdout=GH_ISSUE_COMMENTS_WITH_PR_REF)
        return _FakeRun(returncode=0, stdout=malformed)

    monkeypatch.setattr(_gh.subprocess, "run", fake_run)

    labels = GhRunner(gh_bin="gh").get_pr_labels_for_issue("owner/repo", 23)
    assert labels == ("factory:approved",)


# ---------------------------------------------------------------------------
# get_pr_comments
# ---------------------------------------------------------------------------


_CRITIC_BODY = "## Dark Factory Critic\\n\\n**Verdict:** NEEDS_FIX\\n**Reason:** tautological test"
_CODER_BODY = "## Dark Factory Coder\\n\\nFixed up."
GH_PR_COMMENTS_PAYLOAD = (
    "{\n"
    '  "comments": [\n'
    f'    {{"author": {{"login": "aberson"}}, "body": "{_CRITIC_BODY}",'
    ' "createdAt": "2026-05-20T19:00:00Z"},\n'
    f'    {{"author": {{"login": "aberson"}}, "body": "{_CODER_BODY}",'
    ' "createdAt": "2026-05-20T19:30:00Z"}\n'
    "  ]\n"
    "}"
)


def test_get_pr_comments_parses_json_to_dataclasses(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two-comment payload → two PrComment records with author/body/created_at."""
    _patch_subprocess(monkeypatch, returncode=0, stdout=GH_PR_COMMENTS_PAYLOAD)

    comments = GhRunner(gh_bin="gh").get_pr_comments("owner/repo", 24)

    assert len(comments) == 2
    assert all(isinstance(c, PrComment) for c in comments)
    first = comments[0]
    assert first.author == "aberson"
    assert "Dark Factory Critic" in first.body
    assert first.created_at == "2026-05-20T19:00:00Z"


def test_get_pr_comments_tails_to_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """limit=1 → only the most-recent comment (last in gh's default order)."""
    _patch_subprocess(monkeypatch, returncode=0, stdout=GH_PR_COMMENTS_PAYLOAD)

    comments = GhRunner(gh_bin="gh").get_pr_comments("owner/repo", 24, limit=1)

    assert len(comments) == 1
    assert "Dark Factory Coder" in comments[0].body  # the LAST comment, newest


def test_get_pr_comments_returns_empty_on_gh_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """gh exits non-zero → empty tuple."""
    _patch_subprocess(monkeypatch, returncode=4, stderr="gh: auth required")

    comments = GhRunner(gh_bin="gh").get_pr_comments("owner/repo", 24)

    assert comments == ()


def test_get_pr_comments_skips_malformed_items(monkeypatch: pytest.MonkeyPatch) -> None:
    """Comments with missing author/body/createdAt still parse with empty-string defaults."""
    payload = """{
      "comments": [
        {"body": "no author"},
        "not even a dict",
        {"author": {"login": "x"}, "body": "ok", "createdAt": "2026-05-20T00:00:00Z"}
      ]
    }"""
    _patch_subprocess(monkeypatch, returncode=0, stdout=payload)

    comments = GhRunner(gh_bin="gh").get_pr_comments("owner/repo", 24)

    # Non-dict entries skipped silently; dict entries kept even if author/createdAt missing.
    assert len(comments) == 2
    assert comments[0].author == ""  # missing author -> empty string
    assert comments[1].author == "x"


# ---------------------------------------------------------------------------
# merged_pr_numbers_on_master — scope merged count to merges still on master.
# Monkeypatches `_run_json` (two calls: pr list + api commits) rather than the
# subprocess boundary, since the scoping logic is what's under test.
# ---------------------------------------------------------------------------


def test_merged_pr_numbers_on_master_scopes_to_master(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only merged PRs whose merge-commit oid is in master's history count.

    Regression for the operator report (2026-06-02): after a reset force-pushes
    master back, a reverted pre-reset merge must drop out of the merged count.
    """
    gh = GhRunner(gh_bin="gh")

    def fake_run_json(args: list[str]) -> object:
        if "pr" in args and "list" in args:
            return [
                {"number": 84, "mergeCommit": {"oid": "aaa"}},  # on master
                {"number": 85, "mergeCommit": {"oid": "bbb"}},  # on master
                {"number": 76, "mergeCommit": {"oid": "zzz"}},  # reverted by reset
            ]
        if "api" in args:
            return [{"sha": "aaa"}, {"sha": "bbb"}, {"sha": "ccc"}]
        return None

    monkeypatch.setattr(gh, "_run_json", fake_run_json)
    assert gh.merged_pr_numbers_on_master("o/r") == frozenset({84, 85})


def test_merged_pr_numbers_on_master_fallback_when_master_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If master history can't be read, fall back to counting ALL merged PRs
    rather than flickering every merge to 'closed' on a transient gh blip."""
    gh = GhRunner(gh_bin="gh")

    def fake_run_json(args: list[str]) -> object:
        if "pr" in args and "list" in args:
            return [
                {"number": 84, "mergeCommit": {"oid": "aaa"}},
                {"number": 85, "mergeCommit": None},
            ]
        return None  # master commits fetch fails

    monkeypatch.setattr(gh, "_run_json", fake_run_json)
    assert gh.merged_pr_numbers_on_master("o/r") == frozenset({84, 85})


def test_merged_pr_numbers_on_master_empty_when_pr_list_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed merged-PR read yields the empty set."""
    gh = GhRunner(gh_bin="gh")
    monkeypatch.setattr(gh, "_run_json", lambda args: None)
    assert gh.merged_pr_numbers_on_master("o/r") == frozenset()
