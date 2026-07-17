"""Public-snapshot builder (Phase OSS Step 3 / OSS3).

Produces a curated, history-free export of a source repo so it can be
published as a fresh public repository WITHOUT exposing the prompt IP,
operator-private state, run telemetry, or (for the calc target) the
three-doc constitution. The private origin stays the full-history source
of truth; the public repo is a re-runnable curated snapshot.

What it does
------------
1. Enumerate the source repo's TRACKED files via ``git -C <src> ls-files``
   (READ-ONLY on the source -- never mutates the source ``.git``).
   Operating on tracked files (not a raw tree walk) automatically skips
   ``.venv/``, ``__pycache__/``, ``runs/``, ``.mypy_cache/``, SQLite
   state files, and anything else that is git-ignored.
2. Apply the exclude manifest (``snapshot-exclude.manifest``): drop any
   tracked file matching an in-scope pattern. See
   :func:`load_manifest` / :func:`path_excluded` for the matching rule.
3. Copy the surviving files into ``--out``, preserving directory layout.
4. ``factory`` mode only: overwrite every prompt path that exists in the
   source tree and matches a stubbed-prompt glob with STUB content
   (:data:`STUB_PROMPT_TEMPLATE`). The real prompts are EXCLUDED by the
   manifest (so never copied verbatim); the builder re-creates a clearly
   marked stub at the same path so a cloner's harness loader (+ the R8
   ``src/void_furnace/prompts/`` fallback) still FUNCTIONS.
5. ``git init`` in ``--out``, ``git add -A``, exactly ONE deterministic
   initial commit. Never pushes.

Idempotent: re-running over a non-empty ``--out`` CLEARS it (recursively
removed) and rebuilds -- so a re-run yields a fresh single-commit
snapshot every time. To guard against a typo'd path silently destroying
data, clearing a non-empty ``--out`` REQUIRES ``--force``; an empty or
absent ``--out`` builds without it. Always guarded against ``--out``
being the source repo, inside the source, a parent of the source, or a
filesystem root -- these guards apply even with ``--force``. Fails loud
(exit 2) if every tracked file is excluded (empty snapshot), leaving
``--out`` untouched.

Usage::

    uv run python scripts/build-public-snapshot.py \\
        --type factory --src /c/Users/abero/dev/void_furnace \\
        --out /tmp/void_furnace_public

    uv run python scripts/build-public-snapshot.py \\
        --type calc --src /c/Users/abero/dev/void_furnace_calc \\
        --out /tmp/void_furnace_calc_public

Stub-source seam (Step 4, wired): the stub body is produced by
:func:`stub_prompt_body`, which reads the canonical standalone stub file
for the path's role from ``snapshot-stubs/prompts/<role>.md`` (resolved
relative to THIS script, not cwd). :data:`STUB_PROMPT_TEMPLATE` remains
the FALLBACK for any prompt path whose role has no canonical stub file
(a hypothetical 5th role), so every excluded prompt still gets a
marker-bearing stub -- never a silent drop. See ``PROMPTS.md``.

Stdlib only (subprocess, argparse, pathlib, fnmatch, shutil); no deps.
"""

from __future__ import annotations

import argparse
import fnmatch
import os
import shutil
import stat
import subprocess
import sys
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path, PurePosixPath
from typing import Any

# --- Stub prompt content -------------------------------------------------

# Unmistakable marker every stubbed prompt carries so the verification
# gate (Step 6) and a human reader can tell a stub from a real prompt at
# a glance. Kept as a module-level constant so Step 4 / the gate can
# import the exact string instead of duplicating it.
STUB_PROMPT_MARKER = (
    "<!-- STUB PROMPT — real prompt lives in the private origin. See PROMPTS.md. -->"
)

# Role -> a minimal, role-appropriate instruction line. Deliberately
# generic: enough that a cloner's harness loader gets a non-empty,
# well-formed prompt body, but carrying NONE of the private prompt IP.
# Roles NOT in this table fall back to _STUB_DEFAULT_INSTRUCTION, so the
# stub set is NOT bounded by these keys -- it is derived from the prompt
# globs below (see FACTORY_STUB_PROMPT_GLOBS).
_STUB_ROLE_INSTRUCTION: dict[str, str] = {
    "coder": "You are the coder. Implement the requested change and edit the files directly.",
    "critic": "You are the critic. Review the change for correctness and emit a verdict.",
    "retro": "You are the retro analyst. Summarize the iteration's outcome and lessons.",
    "triage": "You are triage. Decide whether the issue is in-scope and ready to build.",
}

# Fallback instruction for any prompt role not in the table above (keeps
# the builder robust if PROMPT_ROLES grows). Formatted with the role name.
_STUB_DEFAULT_INSTRUCTION = "You are the {role}. Replace this stub with your own prompt."

# The stub body template. ``{marker}`` and ``{instruction}`` are filled
# by :func:`stub_prompt_body`.
STUB_PROMPT_TEMPLATE = """{marker}

# {role_title} (stub)

{instruction}

This is a placeholder shipped in the PUBLIC snapshot. The real
{role} prompt is intentionally NOT published — it lives only in the
private origin repository. To run the factory, supply your own prompt
here (in-tree) or point ``VF_HARNESS_DIR`` at a harness directory whose
``prompts/{role}.md`` you control. See PROMPTS.md for details.
"""

# Globs (repo-relative POSIX) whose matching files get stubbed in factory
# mode. SINGLE SOURCE OF TRUTH: these are the SAME prompt globs the
# manifest uses to EXCLUDE the real bytes ([factory] harness/*/prompts/*.md
# and [factory] src/void_furnace/prompts/*.md). The manifest stops the
# REAL bytes from being copied; the builder writes a stub at every path it
# excludes. Deriving the stub set from the exclusion globs (rather than a
# hardcoded per-role list) guarantees exclusion-glob == stub-glob, so a
# future 5th prompt role (e.g. validator.md) is BOTH excluded AND stubbed
# -- never silently dropped. See dev/.claude/rules/code-quality.md
# "one source of truth" + "grep all downstream". The
# test_manifest_prompt_globs_match_stub_globs regression test asserts
# these stay equal to the manifest's prompt patterns.
FACTORY_STUB_PROMPT_GLOBS: tuple[str, ...] = (
    "harness/*/prompts/*.md",
    "src/void_furnace/prompts/*.md",
)

# Canonical stub prompt files authored in Step 4 live here, one per role
# (``snapshot-stubs/prompts/<role>.md``). Resolved relative to THIS script
# (parent.parent == repo root) so the builder finds them regardless of the
# cwd it is invoked from. :func:`stub_prompt_body` reads the matching file;
# :data:`STUB_PROMPT_TEMPLATE` is the in-code fallback for any role without
# a canonical file. See PROMPTS.md.
SNAPSHOT_STUBS_DIR = Path(__file__).resolve().parent.parent / "snapshot-stubs" / "prompts"

# Deterministic commit identity so the initial commit is reproducible and
# carries no operator-private author info.
_COMMIT_AUTHOR_NAME = "void_furnace snapshot builder"
_COMMIT_AUTHOR_EMAIL = "snapshot@void-furnace.invalid"
_COMMIT_MESSAGE = "Initial public snapshot"


class SnapshotError(RuntimeError):
    """Fail-loud error for any builder pre-condition or step failure."""


# --- Stub generation (the Step 4 swap seam) ------------------------------


def _role_from_prompt_path(rel_path: str) -> str:
    """Return the prompt role (stem) from a repo-relative prompt path.

    ``harness/v1/prompts/coder.md`` -> ``coder``.
    """
    return PurePosixPath(rel_path).stem


def _inline_stub_body(role: str) -> str:
    """Synthesize a stub body inline from :data:`STUB_PROMPT_TEMPLATE`.

    The FALLBACK path: used for any prompt role that has no canonical stub
    file under :data:`SNAPSHOT_STUBS_DIR` (a hypothetical 5th role). Keeps
    the Step 3 "every excluded prompt still gets a marker-bearing stub --
    no silent drop" guarantee intact even when a role is added without a
    matching ``snapshot-stubs/prompts/<role>.md``.

    The returned body always contains :data:`STUB_PROMPT_MARKER`.
    """
    instruction = _STUB_ROLE_INSTRUCTION.get(role, _STUB_DEFAULT_INSTRUCTION.format(role=role))
    return STUB_PROMPT_TEMPLATE.format(
        marker=STUB_PROMPT_MARKER,
        role_title=role.title(),
        role=role,
        instruction=instruction,
    )


def stub_prompt_body(rel_path: str) -> str:
    """Return the STUB body to write at ``rel_path`` (a prompt path).

    Reads the canonical Step-4 stub file for the path's role from
    :data:`SNAPSHOT_STUBS_DIR` (``snapshot-stubs/prompts/<role>.md``,
    resolved relative to this script -- NOT cwd). If no canonical file
    exists for the role (a hypothetical 5th prompt role added without a
    matching stub file), falls back to :func:`_inline_stub_body` so the
    excluded prompt still gets a marker-bearing stub rather than being
    silently dropped.

    The returned body always contains :data:`STUB_PROMPT_MARKER` -- the
    canonical files begin with it (Step 4) and the inline fallback embeds
    it. Step 3's tests assert the marker appears in every stubbed output.
    """
    role = _role_from_prompt_path(rel_path)
    canonical = SNAPSHOT_STUBS_DIR / f"{role}.md"
    if canonical.is_file():
        return canonical.read_text(encoding="utf-8")
    return _inline_stub_body(role)


# --- Manifest parsing + matching -----------------------------------------


def load_manifest(manifest_path: Path, *, mode: str) -> list[str]:
    """Parse the exclude manifest, returning in-scope patterns for ``mode``.

    Honors the optional leading scope tag (``[factory]`` / ``[calc]``):
    a tagged line is included only when its tag matches ``mode``; an
    untagged line is COMMON and always included. Blank lines and
    ``#``-comment lines are skipped.

    Raises :class:`SnapshotError` if the manifest file is missing.
    """
    if not manifest_path.is_file():
        raise SnapshotError(f"exclude manifest not found: {manifest_path}")
    patterns: list[str] = []
    for raw in manifest_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            close = line.find("]")
            if close == -1:
                raise SnapshotError(
                    f"malformed scope tag (no closing ']') in manifest line: {raw!r}"
                )
            tag = line[1:close].strip().lower()
            rest = line[close + 1 :].strip()
            if not rest:
                raise SnapshotError(f"scope-tagged manifest line has no pattern: {raw!r}")
            if tag != mode:
                continue
            patterns.append(rest)
        else:
            patterns.append(line)
    return patterns


def matches_dir_prefix(rel_path: str, pat: str) -> bool:
    """True iff ``pat`` is a DIRECTORY-PREFIX pattern (ends in ``/``) matching ``rel_path``.

    Single source of truth for the directory-prefix half of the manifest
    matching rule. The verifier IMPORTS this (rather than re-implementing it)
    for its "intentional omission" check -- a doc link into a curated-out tree
    -- so that check can never drift from the builder's exclusion semantics.
    See dev/.claude/rules/code-quality.md ("one source of truth for data-shape
    constants").
    """
    if not pat.endswith("/"):
        return False
    prefix = pat.rstrip("/")
    return rel_path == prefix or rel_path.startswith(prefix + "/")


def path_excluded(rel_path: str, patterns: Iterable[str]) -> bool:
    """Return True if ``rel_path`` (repo-relative POSIX) matches a pattern.

    Matching rule (documented at the top of the manifest file):

    1. Directory-prefix: a pattern ending in ``/`` excludes every path
       at or under that directory (``runs/`` excludes ``runs/a/b.txt``).
    2. Glob: otherwise fnmatch is applied against BOTH the full path and
       the basename. fnmatch ``*`` crosses ``/`` so
       ``harness/*/prompts/*.md`` matches ``harness/v1/prompts/coder.md``;
       basename matching lets a bare ``.plan-expedite-state`` exclude the
       file regardless of its directory.
    """
    basename = PurePosixPath(rel_path).name
    for pat in patterns:
        if pat.endswith("/"):
            if matches_dir_prefix(rel_path, pat):
                return True
        else:
            if fnmatch.fnmatch(rel_path, pat) or fnmatch.fnmatch(basename, pat):
                return True
    return False


# --- git plumbing (subprocess) -------------------------------------------


def _run_git(args: Sequence[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
    """Run ``git <args>`` in ``cwd``, raising :class:`SnapshotError` on failure."""
    try:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
    except FileNotFoundError as exc:  # git not on PATH
        raise SnapshotError("git executable not found on PATH") from exc
    except subprocess.CalledProcessError as exc:
        raise SnapshotError(
            f"git {' '.join(args)} failed (exit {exc.returncode}) in {cwd}:\n"
            f"{(exc.stderr or '').strip()}"
        ) from exc


def list_tracked_files(src: Path) -> list[str]:
    """Return the source repo's tracked files (repo-relative POSIX paths).

    READ-ONLY: a plain ``git ls-files`` against the source. ``-z`` so
    paths with unusual characters survive intact.
    """
    proc = _run_git(["ls-files", "-z"], cwd=src)
    return [p for p in proc.stdout.split("\0") if p]


def _assert_git_repo(src: Path) -> None:
    """Raise :class:`SnapshotError` unless ``src`` is the top of a git work tree."""
    if not src.is_dir():
        raise SnapshotError(f"--src is not a directory: {src}")
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"],
            cwd=str(src),
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
    except FileNotFoundError as exc:
        raise SnapshotError("git executable not found on PATH") from exc
    if proc.returncode != 0 or proc.stdout.strip() != "true":
        raise SnapshotError(f"--src is not a git repository: {src}")


# --- output-dir safety ---------------------------------------------------


def _assert_out_safe(src: Path, out: Path) -> None:
    """Validate ``--out`` before any destructive clear.

    Refuses when ``--out`` is inside ``--src``, IS ``--src``, is a parent
    of ``--src``, or is a filesystem root -- any of which would make the
    idempotent clear destroy the source or the disk.
    """
    src_r = src.resolve()
    out_r = out.resolve()
    if out_r == src_r:
        raise SnapshotError("--out must not be the same path as --src")
    if src_r == out_r or src_r in out_r.parents:
        # out is inside src (or equal, already handled): a clear/rebuild
        # would corrupt the source tree.
        raise SnapshotError(f"--out must not be inside --src ({out_r} is under {src_r})")
    if out_r in src_r.parents:
        raise SnapshotError(f"--out must not be a parent of --src ({out_r} contains {src_r})")
    if out_r.parent == out_r:
        # out resolved to a filesystem root (e.g. C:\ or /). Refuse to
        # clear it.
        raise SnapshotError(f"--out must not be a filesystem root: {out_r}")


def _on_rmtree_error(func: Callable[..., Any], path: str, _exc: Any) -> None:
    """rmtree error handler: clear the read-only bit and retry once.

    Windows refuses to ``unlink`` read-only files, and git marks files
    under ``.git/objects/`` read-only. Without this the idempotent
    clear-and-rebuild raises ``PermissionError`` on a re-run. Compatible
    with both the ``onerror`` (3.11-) and ``onexc`` (3.12+) signatures.
    """
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except OSError:
        # Re-raise the ORIGINAL failure context by letting the retry
        # error surface; if even chmod+retry fails, propagate so the
        # caller fails loud rather than leaving a half-cleared tree.
        raise


def _is_nonempty_dir(out: Path) -> bool:
    """True if ``out`` exists, is a directory, and has at least one entry."""
    return out.is_dir() and any(out.iterdir())


def _clear_out(out: Path) -> None:
    """Remove ``out`` recursively if it exists (idempotency).

    Uses an error handler that clears read-only bits (Windows + git
    object files) so a re-run over a previously built snapshot succeeds.
    """
    if out.exists():
        if not out.is_dir():
            raise SnapshotError(f"--out exists and is not a directory: {out}")
        # Python 3.12 renamed the rmtree callback kwarg onerror -> onexc;
        # this builder targets 3.12 (see pyproject requires-python).
        shutil.rmtree(out, onexc=_on_rmtree_error)


# --- copy + stub ---------------------------------------------------------


def _should_stub(rel_path: str, mode: str) -> bool:
    """True if ``rel_path`` is a prompt path to stub in this ``mode``."""
    if mode != "factory":
        return False
    return any(fnmatch.fnmatch(rel_path, g) for g in FACTORY_STUB_PROMPT_GLOBS)


def surviving_files(
    src: Path,
    tracked: Iterable[str],
    patterns: Iterable[str],
) -> list[str]:
    """Return the tracked files that SURVIVE exclusion and exist on disk.

    Single source of truth for "what will be copied" -- used both to
    detect the empty-snapshot case BEFORE any destructive clear (so we
    never leave a half-built ``--out``) and by :func:`copy_tree` to do the
    actual copy. A path is a survivor iff it is not manifest-excluded and
    is present on disk (``git ls-files`` can list a staged-deleted blob).
    """
    pattern_list = list(patterns)
    return sorted(
        rel for rel in tracked if not path_excluded(rel, pattern_list) and (src / rel).is_file()
    )


def copy_tree(
    src: Path,
    out: Path,
    tracked: Iterable[str],
    patterns: Iterable[str],
) -> list[str]:
    """Copy surviving tracked files from ``src`` to ``out``.

    Returns the sorted list of repo-relative paths actually copied
    (manifest-excluded paths are skipped). Directory structure is
    preserved; file metadata is copied via :func:`shutil.copy2`.
    """
    copied = surviving_files(src, tracked, patterns)
    for rel in copied:
        src_file = src / rel
        dest = out / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_file, dest)
    return copied


def write_stubs(out: Path, tracked: Iterable[str], mode: str) -> list[str]:
    """Write stub prompts (factory mode) into the snapshot tree.

    For every tracked prompt path matching :data:`FACTORY_STUB_PROMPT_GLOBS`
    (which the manifest excluded from the verbatim copy), create the file
    at the same path in ``out`` with :func:`stub_prompt_body` content.
    Returns the sorted list of stub paths written. No-op in calc mode.
    """
    if mode != "factory":
        return []
    written: list[str] = []
    for rel in tracked:
        if not _should_stub(rel, mode):
            continue
        dest = out / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(stub_prompt_body(rel), encoding="utf-8")
        written.append(rel)
    return sorted(written)


# --- commit --------------------------------------------------------------


def _git_init_and_commit(out: Path) -> None:
    """``git init`` + add-all + exactly one deterministic initial commit."""
    _run_git(["init", "-q"], cwd=out)
    # Disable commit signing IN THIS GENERATED EXPORT REPO ONLY. This is a
    # throwaway public-export repo (later pushed to a fresh public GitHub
    # repo), not the operator's private signed history. Scoping
    # commit.gpgsign=false to <out> lets the initial commit succeed even
    # when the operator has a global commit.gpgsign=true with no usable GPG
    # agent in the build context (otherwise `git commit` exits 128). This
    # never touches global config or the source repo.
    _run_git(["config", "commit.gpgsign", "false"], cwd=out)
    # Pin identity locally so the commit works without global git config
    # (CI) and carries no operator-private author info.
    _run_git(["config", "user.name", _COMMIT_AUTHOR_NAME], cwd=out)
    _run_git(["config", "user.email", _COMMIT_AUTHOR_EMAIL], cwd=out)
    _run_git(["add", "-A"], cwd=out)
    _run_git(
        [
            "-c",
            f"user.name={_COMMIT_AUTHOR_NAME}",
            "-c",
            f"user.email={_COMMIT_AUTHOR_EMAIL}",
            "commit",
            "-q",
            "-m",
            _COMMIT_MESSAGE,
        ],
        cwd=out,
    )


# --- orchestration -------------------------------------------------------


def build_snapshot(
    *,
    mode: str,
    src: Path,
    out: Path,
    manifest_path: Path,
    force: bool = False,
) -> dict[str, list[str]]:
    """Build a public snapshot. Returns ``{copied, stubbed, excluded_patterns}``.

    Fail-loud on: ``--src`` not a git repo, ``--out`` inside/parent/root
    of ``--src``, manifest missing, a NON-EMPTY ``--out`` without
    ``force``, or zero files surviving exclusion. The source repo's
    ``.git`` is only read (``git ls-files`` / ``rev-parse``), never
    written.

    The ``_assert_out_safe`` guards (out is src / inside src / parent of
    src / fs-root) ALWAYS apply, even with ``force=True``. ``force`` only
    waives the refusal to clear a non-empty ``--out`` -- it never relaxes
    a safety guard.
    """
    _assert_git_repo(src)
    # Safety guards run UNCONDITIONALLY -- force never bypasses them.
    _assert_out_safe(src, out)
    # Refuse to silently destroy a non-empty --out (e.g. a typo'd path)
    # unless the operator explicitly opts in with --force. An empty or
    # absent --out is fine to build into without --force.
    if _is_nonempty_dir(out) and not force:
        raise SnapshotError(
            f"--out exists and is not empty: {out.resolve()}. "
            f"Refusing to clear it. Re-run with --force to overwrite, "
            f"or choose a fresh/empty output directory."
        )
    patterns = load_manifest(manifest_path, mode=mode)
    tracked = list_tracked_files(src)

    # Detect the empty-snapshot case BEFORE any destructive clear so we
    # never leave a half-built --out behind on failure.
    survivors = surviving_files(src, tracked, patterns)
    if not survivors:
        raise SnapshotError(
            "no files to include in snapshot (check --manifest): every "
            "tracked file was excluded. --out left untouched."
        )

    _clear_out(out)
    out.mkdir(parents=True, exist_ok=True)

    copied = copy_tree(src, out, tracked, patterns)
    stubbed = write_stubs(out, tracked, mode)
    _git_init_and_commit(out)

    return {"copied": copied, "stubbed": stubbed, "excluded_patterns": list(patterns)}


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="build-public-snapshot",
        description="Build a curated, history-free public snapshot of a source repo.",
    )
    p.add_argument(
        "--type",
        dest="mode",
        required=True,
        choices=("factory", "calc"),
        help="Which repo shape to build.",
    )
    p.add_argument(
        "--src",
        required=True,
        help="Path to the source (private origin) repo. READ-ONLY.",
    )
    p.add_argument(
        "--out",
        required=True,
        help="Output directory for the snapshot (must NOT be inside --src).",
    )
    p.add_argument(
        "--manifest",
        default=None,
        help="Path to the exclude manifest (default: <src>/snapshot-exclude.manifest).",
    )
    p.add_argument(
        "--force",
        action="store_true",
        help=(
            "Overwrite --out if it already exists and is NON-EMPTY. Without "
            "--force the builder REFUSES a non-empty --out (guards against a "
            "typo'd path silently destroying data); an empty or absent --out "
            "needs no --force. The --src/parent/root safety guards always "
            "apply regardless of --force."
        ),
    )
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point. Returns 0 on success, 2 on any builder failure."""
    args = _parse_args(argv)
    src = Path(args.src)
    out = Path(args.out)
    manifest_path = Path(args.manifest) if args.manifest else src / "snapshot-exclude.manifest"

    try:
        result = build_snapshot(
            mode=args.mode,
            src=src,
            out=out,
            manifest_path=manifest_path,
            force=args.force,
        )
    except SnapshotError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    print(
        f"built {args.mode} snapshot at {out.resolve()}: "
        f"{len(result['copied'])} files copied, "
        f"{len(result['stubbed'])} prompt(s) stubbed, "
        f"{len(result['excluded_patterns'])} exclude pattern(s) applied"
    )
    return 0


if __name__ == "__main__":  # pragma: no cover -- exercised via tests
    sys.exit(main())
