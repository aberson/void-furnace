"""Unit tests for ``void_furnace.github`` helpers that aren't already
exercised end-to-end through workflow tests.

Today's focus is the Phase 1.8 R1 addition ``get_pr_comments`` -- the
helper the coder workflow calls on the fix-pr branch-reuse path to
fetch prior validator/critic verdicts. Workflow-level coverage lives
in ``tests/test_coder.py``; this file pins the helper's return shape
+ defensive fallbacks independent of the surrounding workflow.
"""

from __future__ import annotations

from typing import Any

import pytest

from void_furnace import github as github_module
from void_furnace.github import GhError, GhTransient


def test_get_pr_comments_returns_chronological_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The helper returns the inner ``comments`` list from
    ``gh pr view ... --json comments`` verbatim, in the order gh
    returned them (chronological, oldest first).
    """
    captured: dict[str, list[str]] = {}

    def _fake_gh_json(args: list[str], cwd: Any = None) -> Any:
        captured["args"] = args
        return {
            "comments": [
                {"body": "a", "createdAt": "2026-05-20T10:00:00Z"},
                {"body": "b", "createdAt": "2026-05-20T11:00:00Z"},
            ]
        }

    monkeypatch.setattr(github_module, "_gh_json", _fake_gh_json)

    out = github_module.get_pr_comments("aberson/foo", 24)

    assert out == [
        {"body": "a", "createdAt": "2026-05-20T10:00:00Z"},
        {"body": "b", "createdAt": "2026-05-20T11:00:00Z"},
    ]
    # gh args use ``pr view ... --json comments`` (NOT ``gh api`` -- we
    # want gh's normalized comment shape, not the raw GitHub REST shape).
    assert captured["args"][:3] == ["pr", "view", "24"]
    assert "--repo" in captured["args"]
    assert "aberson/foo" in captured["args"]
    assert "--json" in captured["args"]
    assert "comments" in captured["args"]


def test_get_pr_comments_returns_empty_on_shape_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defensive fallback: any non-dict response (None, list, malformed
    payload) must yield an empty list rather than raising. The caller
    treats absence-of-comments as "no prior feedback" -- a noisy raise
    would break the fix-pr retry loop on a transient gh shape glitch.
    """

    def _none_gh_json(_args: list[str], cwd: Any = None) -> Any:
        return None

    monkeypatch.setattr(github_module, "_gh_json", _none_gh_json)
    assert github_module.get_pr_comments("aberson/foo", 24) == []

    def _list_gh_json(_args: list[str], cwd: Any = None) -> Any:
        return [{"body": "a"}]

    monkeypatch.setattr(github_module, "_gh_json", _list_gh_json)
    assert github_module.get_pr_comments("aberson/foo", 24) == []


def test_get_pr_comments_returns_empty_when_comments_key_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gh response is a dict but lacks the ``comments`` key (e.g.,
    a future gh version dropped the field). Defensive fallback to [].
    """

    def _no_key(_args: list[str], cwd: Any = None) -> Any:
        return {"number": 24}

    monkeypatch.setattr(github_module, "_gh_json", _no_key)
    assert github_module.get_pr_comments("aberson/foo", 24) == []


def test_get_pr_comments_filters_non_dict_entries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each list entry is coerced through ``isinstance(item, dict)`` so
    stray ``None`` / scalar entries (defensive against a future gh
    schema drift) don't propagate to the caller.
    """

    def _mixed(_args: list[str], cwd: Any = None) -> Any:
        return {
            "comments": [
                {"body": "ok", "createdAt": "t1"},
                None,
                "stray-string",
                {"body": "also-ok", "createdAt": "t2"},
            ]
        }

    monkeypatch.setattr(github_module, "_gh_json", _mixed)
    out = github_module.get_pr_comments("aberson/foo", 24)
    assert out == [
        {"body": "ok", "createdAt": "t1"},
        {"body": "also-ok", "createdAt": "t2"},
    ]


# --------------------------------------------------------------------- #
# get_pr_checks: the no-CI-target "no checks reported" signature is benign
# (returns [] quietly); a real fault (auth, missing PR) or a transient still
# raises. Phase CV Step 5 hygiene fix (a).
# --------------------------------------------------------------------- #


def test_get_pr_checks_returns_list_when_checks_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The happy path is unchanged: gh returns a JSON list of checks and the
    helper coerces each entry to a dict.
    """

    def _fake(_args: list[str], cwd: Any = None) -> Any:
        return [
            {"name": "build", "status": "completed", "conclusion": "success"},
            {"name": "test", "status": "completed", "conclusion": "success"},
        ]

    monkeypatch.setattr(github_module, "_gh_json", _fake)
    out = github_module.get_pr_checks("aberson/foo", 24)
    assert out == [
        {"name": "build", "status": "completed", "conclusion": "success"},
        {"name": "test", "status": "completed", "conclusion": "success"},
    ]


def test_get_pr_checks_swallows_no_checks_reported_to_empty_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A no-CI target makes ``gh pr checks`` exit non-zero with the
    "no checks reported on the '<branch>' branch" stderr. That is benign
    (the PR genuinely has no checks) -- the helper returns [] instead of
    letting the GhError surface as a per-tick validator/auto-merge WARNING.
    """

    def _raise_no_checks(_args: list[str], cwd: Any = None) -> Any:
        raise GhError(
            ["gh", "pr", "checks", "24"],
            1,
            "no checks reported on the 'main' branch",
        )

    monkeypatch.setattr(github_module, "_gh_json", _raise_no_checks)
    assert github_module.get_pr_checks("aberson/foo", 24) == []


def test_get_pr_checks_reraises_real_gh_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A REAL fault (auth failure, missing PR, gh field drift) carries different
    stderr and must still propagate -- only the exact no-checks signature is
    swallowed.
    """

    def _raise_auth(_args: list[str], cwd: Any = None) -> Any:
        raise GhError(
            ["gh", "pr", "checks", "24"],
            1,
            "GraphQL: Could not resolve to a PullRequest with the number of 24.",
        )

    monkeypatch.setattr(github_module, "_gh_json", _raise_auth)
    with pytest.raises(GhError):
        github_module.get_pr_checks("aberson/foo", 24)


def test_get_pr_checks_reraises_transient(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``GhTransient`` (rate-limit / 5xx / host-resolution) must propagate so
    tenacity's retry + the callers' transient handling still apply -- it is
    never swallowed as no-checks even if it somehow lacked the marker.
    """

    def _raise_transient(_args: list[str], cwd: Any = None) -> Any:
        raise GhTransient(
            ["gh", "pr", "checks", "24"],
            -1,
            "could not resolve host: api.github.com",
        )

    monkeypatch.setattr(github_module, "_gh_json", _raise_transient)
    with pytest.raises(GhTransient):
        github_module.get_pr_checks("aberson/foo", 24)
