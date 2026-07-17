"""Thin wrappers around `git` and `gh repo clone` subprocess invocations.

KDD-13: every call uses `args=[...], shell=False`. No shell-string
interpolation, no shell injection surface.

The coder workflow uses these helpers to:
  - clone the target repo into a per-run directory (`gh repo clone` so the
    PAT in `secrets.env` is picked up via the gh credential helper, with
    no token in our process env)
  - cut a branch
  - inspect the diff produced by the claude subprocess (line count, file
    list)
  - push the branch back to origin

Each helper raises `GitError` on non-zero exit; callers translate that
into the appropriate `CoderResult` outcome.
"""

from __future__ import annotations

import subprocess
from pathlib import Path


class GitError(RuntimeError):
    """Raised when a git/gh subprocess exits non-zero."""

    def __init__(self, args: list[str], returncode: int, stderr: str) -> None:
        super().__init__(f"{' '.join(args)} -> {returncode}: {stderr.strip()}")
        self.args_list = args
        self.returncode = returncode
        self.stderr = stderr


def _run(
    args: list[str],
    *,
    cwd: Path | None = None,
    timeout_s: int = 120,
) -> str:
    """Run `args` (KDD-13: shell=False, args list). Returns stdout text.

    Raises GitError on non-zero exit or timeout.
    """
    try:
        result = subprocess.run(  # noqa: PLW1510 — explicit returncode handling
            args,
            capture_output=True,
            text=True,
            shell=False,
            cwd=str(cwd) if cwd is not None else None,
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired as exc:
        raise GitError(args, -1, f"timed out after {timeout_s}s: {exc}") from exc
    if result.returncode != 0:
        raise GitError(args, result.returncode, result.stderr)
    return result.stdout


def clone_repo(repo: str, dest: Path, *, timeout_s: int = 300) -> None:
    """Full-clone `repo` (e.g. `aberson/void_furnace_calc`) into `dest`.

    Uses `gh repo clone` so the configured PAT (gh credential helper) is
    used implicitly -- no token ever lands in our process env, and we
    avoid embedding `https://x-access-token:$TOKEN@github.com/...` URLs
    in argv where ps/audit could see them.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    _run(["gh", "repo", "clone", repo, str(dest)], timeout_s=timeout_s)


def checkout_new_branch(clone: Path, branch: str, *, timeout_s: int = 30) -> None:
    """Create + checkout `branch` from current HEAD inside `clone`."""
    _run(["git", "-C", str(clone), "checkout", "-b", branch], timeout_s=timeout_s)


def fetch_branch(
    clone: Path,
    branch: str,
    *,
    remote: str = "origin",
    timeout_s: int = 60,
) -> None:
    """Fetch ``branch`` from ``remote`` into ``clone``.

    Used by the coder workflow's fix-pr branch-reuse path: when an open
    PR already exists for the issue, we ``fetch`` then ``checkout`` the
    existing head ref rather than cutting a fresh branch (bug #50).
    """
    _run(
        ["git", "-C", str(clone), "fetch", remote, branch],
        timeout_s=timeout_s,
    )


def checkout_existing_branch(clone: Path, branch: str, *, timeout_s: int = 30) -> None:
    """Checkout an EXISTING ``branch`` inside ``clone`` (no ``-b``).

    Companion to ``fetch_branch`` for the coder's fix-pr branch-reuse
    path. The branch must already exist locally (or be a remote-tracking
    ref) -- this helper does NOT create one. Raises ``GitError`` if the
    ref is missing.
    """
    _run(["git", "-C", str(clone), "checkout", branch], timeout_s=timeout_s)


def diff_shortstat(clone: Path, *, timeout_s: int = 30) -> tuple[int, int]:
    """Return (insertions, deletions) for unstaged + committed changes vs HEAD.

    Compares the worktree against HEAD's tree (any commits the coder made
    on the branch *since* checkout still show up because we diff vs the
    base-branch HEAD via `--cached HEAD~0` semantics: simply, after the
    coder commits we still want to count those lines).

    Implementation: `git diff --shortstat origin/<base>..HEAD` would be
    cleaner, but for V1 we take the cumulative diff from the cloned
    HEAD commit (which is `master` of target at clone time) to the
    current branch tip via `git diff --shortstat HEAD@{1}` is fragile;
    instead we use `git diff --shortstat <merge_base>..HEAD` where the
    merge_base is the commit pointed to by `origin/master`. We resolve
    that with a separate call.

    Simpler V1 approach: the coder is told to commit on the branch.
    The branch was cut from HEAD-at-clone-time. So `git diff
    --shortstat <starting_sha>..HEAD` gives us the cumulative line
    count. We resolve the starting SHA as the `branch@{1}` reflog OR
    the merge-base with `HEAD@{0}` of the previous branch -- both are
    fragile. Cleanest: capture the SHA at branch-creation time and
    pass it in.

    For this helper we accept that and use `git diff --shortstat
    HEAD origin/HEAD` which works when no fetch happened post-clone.
    Even simpler -- coder.py captures the SHA before invoking claude
    and passes it as `base_sha` to `diff_shortstat_against`.
    """
    raise NotImplementedError("use diff_shortstat_against(clone, base_sha)")


def diff_shortstat_against(
    clone: Path,
    base_sha: str,
    *,
    timeout_s: int = 30,
) -> tuple[int, int]:
    """Return (insertions, deletions) for `base_sha..HEAD` in `clone`.

    Parses `git diff --shortstat <base_sha> HEAD` output, e.g.
        " 2 files changed, 47 insertions(+), 3 deletions(-)"
    """
    out = _run(
        ["git", "-C", str(clone), "diff", "--shortstat", base_sha, "HEAD"],
        timeout_s=timeout_s,
    )
    # Empty diff -> empty output.
    if not out.strip():
        return (0, 0)
    insertions = 0
    deletions = 0
    # Tokenize on commas/spaces; we look for the integer that immediately
    # precedes "insertion" or "deletion" word stems.
    # Format is ` N files changed, N insertions(+), N deletions(-)` with
    # any segment optional on tiny diffs.
    parts = [p.strip() for p in out.strip().split(",")]
    for part in parts:
        tokens = part.split()
        if len(tokens) < 2:
            continue
        try:
            n = int(tokens[0])
        except ValueError:
            continue
        rest = " ".join(tokens[1:])
        if "insertion" in rest:
            insertions = n
        elif "deletion" in rest:
            deletions = n
    return (insertions, deletions)


def diff_stat_against_base(
    clone: Path,
    base_sha: str,
    *,
    timeout_s: int = 30,
) -> str:
    """Return raw `git diff --stat <base_sha>` stdout from `clone`.

    Used by H3 Invariant 2 (`coder.no_diff`): an empty (whitespace-only)
    return value means the coder produced no changes at all -- neither
    committed nor in the worktree. This catches the substrate-bug #3
    pattern where claude in non-interactive mode auto-rejects Write
    tool permission and returns prose instead of editing files; the
    later size-validation `diff_shortstat_against` reports (0, 0) for
    the same case but lacks the "no work happened" semantic for an
    operator scanning journalctl.

    NOTE: we diff worktree-plus-index against `<base_sha>` (not
    `<base_sha>..HEAD`) so the check fires whether the coder committed
    or left changes dirty -- the production-correct seam check is "did
    anything happen?", not "did anything get committed?".
    """
    return _run(
        ["git", "-C", str(clone), "diff", "--stat", base_sha],
        timeout_s=timeout_s,
    )


def diff_name_only(
    clone: Path,
    base_sha: str,
    *,
    timeout_s: int = 30,
) -> list[str]:
    """Return list of file paths changed between `base_sha` and HEAD."""
    out = _run(
        ["git", "-C", str(clone), "diff", "--name-only", base_sha, "HEAD"],
        timeout_s=timeout_s,
    )
    return [line.strip() for line in out.splitlines() if line.strip()]


def tree_files(clone: Path, *, timeout_s: int = 30) -> list[str]:
    """Return list of all tracked file paths in HEAD of `clone`.

    Uses ``git ls-tree -r HEAD --name-only`` -- enumerates every blob
    reachable from HEAD's tree, recursively. KDD-13: shell=False, args
    list (same wrapper as ``diff_name_only``).

    Used by the validator's Phase 1.6 P1 pre-flight to detect whether a
    MISSION-named artifact already exists in the cloned PR head -- the
    artifact may be present in the pre-existing tree (not modified by
    the PR) and that still counts as "present" for the missing-artifact
    check.
    """
    out = _run(
        ["git", "-C", str(clone), "ls-tree", "-r", "HEAD", "--name-only"],
        timeout_s=timeout_s,
    )
    return [line.strip() for line in out.splitlines() if line.strip()]


def merge_base(
    clone: Path,
    ref_a: str,
    ref_b: str,
    *,
    timeout_s: int = 30,
) -> str:
    """Return the SHA of the merge base between ``ref_a`` and ``ref_b``.

    Thin wrapper around ``git merge-base <ref_a> <ref_b>``. KDD-13:
    shell=False, args list. Raises ``GitError`` on non-zero exit (e.g.
    refs don't exist or no common ancestor).

    Used by the validator's Phase 1.6 P1 pre-flight to compute the
    base SHA for ``diff_name_only`` when the clone is checked out to a
    PR head ref -- the validator needs to know which files THIS PR
    changed, distinct from what already lives in the tree.
    """
    return _run(
        ["git", "-C", str(clone), "merge-base", ref_a, ref_b],
        timeout_s=timeout_s,
    ).strip()


def head_sha(clone: Path, *, timeout_s: int = 30) -> str:
    """Return the current HEAD SHA in `clone`."""
    return _run(
        ["git", "-C", str(clone), "rev-parse", "HEAD"],
        timeout_s=timeout_s,
    ).strip()


def show_file_at(
    clone: Path,
    rev: str,
    path: str,
    *,
    timeout_s: int = 30,
) -> str:
    """Read `path` at `rev` from `clone`. Used to fetch the OLD pyproject.toml
    for the protected `[project.dependencies]` block check.
    """
    return _run(
        ["git", "-C", str(clone), "show", f"{rev}:{path}"],
        timeout_s=timeout_s,
    )


def status_porcelain(clone: Path, *, timeout_s: int = 30) -> str:
    """Return `git status --porcelain` output (non-empty if dirty)."""
    return _run(
        ["git", "-C", str(clone), "status", "--porcelain"],
        timeout_s=timeout_s,
    )


def commit_all(clone: Path, message: str, *, timeout_s: int = 60) -> bool:
    """Stage ALL changes (`git add -A`) and commit them in `clone`.

    Returns ``True`` if a commit was created, ``False`` if the tree was
    already clean (nothing staged) -- a no-op.

    Why the workflow needs this: the claude-CLI coder runs git itself and
    commits its own work, so by the time its subprocess returns the tree is
    already committed and this helper no-ops. The open agentic adapters
    (``ollama_agentic``) only WRITE files via their ``write_file`` tool --
    they never run git -- so their changes sit uncommitted in the worktree.
    Without committing them the pushed branch equals the base commit and
    ``gh pr create`` fails with "no commits between" (observed live on the
    Phase OSS open-model re-soak). Making the commit the WORKFLOW's
    responsibility keeps both adapter paths correct.

    Identity is set inline (`-c user.name`/`-c user.email`) so the commit
    succeeds on a fresh substrate clone with no global git identity.
    Raises ``GitError`` on a failed ``git add`` / ``git commit``.
    """
    _run(["git", "-C", str(clone), "add", "-A"], timeout_s=timeout_s)
    staged = _run(
        ["git", "-C", str(clone), "diff", "--cached", "--name-only"],
        timeout_s=timeout_s,
    )
    if not staged.strip():
        return False
    _run(
        [
            "git",
            "-C",
            str(clone),
            "-c",
            "user.name=void_furnace",
            "-c",
            "user.email=factory@void-furnace.local",
            "commit",
            "-m",
            message,
        ],
        timeout_s=timeout_s,
    )
    return True


def push_branch(
    clone: Path,
    branch: str,
    *,
    remote: str = "origin",
    timeout_s: int = 120,
    force_with_lease: bool = False,
) -> None:
    """`git push -u <remote> <branch>` from `clone`. Auth via gh credential helper.

    When ``force_with_lease=True`` adds ``--force-with-lease`` to the
    push so the coder can re-push the fix-pr branch on top of the
    existing PR head without clobbering work the operator may have
    pushed in the meantime (bug #50 branch-reuse path). Default ``False``
    preserves the behavior of every existing caller.
    """
    args = ["git", "-C", str(clone), "push", "-u", remote, branch]
    if force_with_lease:
        args.append("--force-with-lease")
    _run(args, timeout_s=timeout_s)
