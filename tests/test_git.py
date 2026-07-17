"""Unit tests for :mod:`void_furnace.git` helpers.

Phase 1.6 P1 adds two new helpers that the validator's pre-flight
relies on: ``tree_files`` (enumerate HEAD's tree) and ``merge_base``
(compute the common ancestor between two refs). Both run against a
real ``tmp_path`` git repo so we exercise the actual ``git`` binary
(KDD-13 invariant: shell=False, args list).
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from void_furnace import git as git_mod

# --------------------------------------------------------------------- #
# Shared tmp-path fixture: a real git repo with a known file set
# --------------------------------------------------------------------- #


def _git(cwd: Path, *args: str) -> str:
    """Helper: run git in ``cwd``. Tests fail loudly if the command errors."""
    result = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        shell=False,
        check=True,
    )
    return result.stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """Create a fresh repo at ``tmp_path/repo`` with three committed files.

    Layout:
      README.md
      src/lib.py
      tests/test_lib.py
    """
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "master")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test")
    (root / "README.md").write_text("readme\n", encoding="utf-8")
    (root / "src").mkdir()
    (root / "src" / "lib.py").write_text("# lib\n", encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_lib.py").write_text("# test\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "initial")
    return root


# --------------------------------------------------------------------- #
# tree_files
# --------------------------------------------------------------------- #


def test_tree_files_returns_all_tracked_paths(repo: Path) -> None:
    """``tree_files`` enumerates every blob at HEAD, recursively."""
    paths = git_mod.tree_files(repo)
    assert sorted(paths) == ["README.md", "src/lib.py", "tests/test_lib.py"]


def test_tree_files_after_new_commit_includes_new_files(repo: Path) -> None:
    """A commit adding a file is reflected in the next ``tree_files`` call."""
    (repo / "src" / "newmod.py").write_text("# new\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "add newmod")
    paths = git_mod.tree_files(repo)
    assert "src/newmod.py" in paths


def test_tree_files_does_not_include_untracked_or_ignored(repo: Path) -> None:
    """``tree_files`` reads HEAD's tree, NOT the worktree.

    Untracked files (added to the worktree but never committed) and
    ignored files (matched by .gitignore) must not appear in the
    returned list -- the validator pre-flight needs the canonical
    "what's actually in this commit" picture.
    """
    (repo / "scratch.tmp").write_text("untracked\n", encoding="utf-8")
    (repo / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
    (repo / "ignored.txt").write_text("ignored\n", encoding="utf-8")
    # Commit only the .gitignore (so ``ignored.txt`` is now ignored).
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-q", "-m", "add gitignore")
    paths = git_mod.tree_files(repo)
    assert "scratch.tmp" not in paths
    assert "ignored.txt" not in paths


def test_tree_files_raises_git_error_outside_repo(tmp_path: Path) -> None:
    """``tree_files`` against a non-repo directory raises ``GitError``.

    Validates the fail-open seam in the validator pre-flight: a
    ``GitError`` here causes the pre-flight to log + skip rather than
    crash the validator workflow.
    """
    not_a_repo = tmp_path / "empty"
    not_a_repo.mkdir()
    with pytest.raises(git_mod.GitError):
        git_mod.tree_files(not_a_repo)


# --------------------------------------------------------------------- #
# merge_base
# --------------------------------------------------------------------- #


def test_merge_base_returns_common_ancestor_sha(repo: Path) -> None:
    """``merge_base`` returns the common-ancestor SHA between two refs."""
    base_sha = _git(repo, "rev-parse", "HEAD").strip()
    _git(repo, "checkout", "-q", "-b", "feature")
    (repo / "src" / "feature.py").write_text("# feat\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "feature commit")
    result = git_mod.merge_base(repo, "master", "feature")
    assert result == base_sha


def test_merge_base_with_self_returns_head_sha(repo: Path) -> None:
    """Trivial ``merge_base HEAD HEAD`` returns the HEAD SHA itself."""
    head = _git(repo, "rev-parse", "HEAD").strip()
    assert git_mod.merge_base(repo, "HEAD", "HEAD") == head


def test_merge_base_raises_git_error_on_unknown_ref(repo: Path) -> None:
    """Unknown ref -> ``GitError`` (caught by validator pre-flight fail-open)."""
    with pytest.raises(git_mod.GitError):
        git_mod.merge_base(repo, "master", "no-such-branch")


# --------------------------------------------------------------------- #
# commit_all (open-coder path: commit the adapter's uncommitted work)
# --------------------------------------------------------------------- #


def test_commit_all_commits_untracked_and_modified(repo: Path) -> None:
    """A dirty tree (a new untracked file + a modified tracked file) is fully
    staged + committed; HEAD advances and the tree goes clean."""
    head_before = git_mod.head_sha(repo)
    (repo / "src" / "new_mod.py").write_text("X = 1\n", encoding="utf-8")  # untracked
    (repo / "README.md").write_text("readme v2\n", encoding="utf-8")  # modified

    committed = git_mod.commit_all(repo, "factory(coder): work")

    assert committed is True
    assert git_mod.head_sha(repo) != head_before  # a new commit landed
    assert git_mod.status_porcelain(repo).strip() == ""  # tree now clean
    assert "src/new_mod.py" in git_mod.tree_files(repo)  # new file tracked in HEAD


def test_commit_all_commits_untracked_only(repo: Path) -> None:
    """A NEW untracked file with no tracked modification still commits -- the
    case `git diff` (used by diff_stat_against_base) is blind to, and the one
    that left the open coder's pushed branch empty on the substrate."""
    (repo / "src" / "void_furnace_calc.py").write_text("ops = 1\n", encoding="utf-8")

    committed = git_mod.commit_all(repo, "factory(coder): new file only")

    assert committed is True
    assert "src/void_furnace_calc.py" in git_mod.tree_files(repo)


def test_commit_all_noop_on_clean_tree(repo: Path) -> None:
    """A clean tree (the already-committed claude path) is a no-op: returns
    False and does NOT create an empty commit."""
    head_before = git_mod.head_sha(repo)

    committed = git_mod.commit_all(repo, "factory(coder): nothing to do")

    assert committed is False
    assert git_mod.head_sha(repo) == head_before  # no new commit
