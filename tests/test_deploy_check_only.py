"""Tests for `scripts/deploy.sh --check-only` (H3 Invariant 4).

The check-only path runs `git fetch && git diff HEAD origin/master --stat`
plus `uv sync --dry-run` and exits without restarting the service.

These tests exercise the script end-to-end against a synthetic local
repo (file-system origin remote, no GitHub). Skipped on platforms where
the script's runtime prerequisites (bash + git + uv) are unavailable or
where the test environment isn't a sane non-root user.

The substrate-bug shape these tests guard against (Tier 1+2 bug #1):
plain `git pull/fetch` against a private-repo HTTPS URL hangs on a
credential prompt in non-interactive context. The check-only path
exercises the credential helper / fetch identically to the real deploy
so a regression surfaces in the dry-run gate, not 30 minutes into a
live deploy.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
DEPLOY_SH = REPO_ROOT / "scripts" / "deploy.sh"

_BASH = shutil.which("bash")
_GIT = shutil.which("git")
_UV = shutil.which("uv")

# The flag-parsing test only needs bash + git (works in Git Bash on Windows).
# The full dry-run test additionally exercises `uv sync --dry-run` and
# `git fetch` against a local bare remote, so it needs uv on PATH and a
# POSIX-ish environment where bash file-path handling matches what
# deploy.sh expects on the live substrate.
_skip_no_bash_or_git = pytest.mark.skipif(
    _BASH is None or _GIT is None,
    reason="deploy.sh test requires bash + git",
)
_skip_no_posix = pytest.mark.skipif(
    _UV is None or (os.name == "nt" and "WSL_DISTRO_NAME" not in os.environ),
    reason="deploy.sh dry-run test requires uv on PATH and a POSIX env (Linux/WSL)",
)


def _init_local_repo(repo_dir: Path, *, with_remote: Path | None = None) -> None:
    """Initialize a minimal git repo with a single commit + pyproject.toml."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }
    subprocess.run(["git", "init", "-q", "-b", "master", str(repo_dir)], check=True, env=env)
    # deploy.sh --check-only runs `uv sync --extra ui --dry-run`; uv errors if
    # the `ui` extra isn't declared. Declaring it empty satisfies uv's parser
    # without dragging streamlit's transitive deps through PyPI resolution
    # (the test exercises deploy.sh's flag wiring, not uv's resolver).
    (repo_dir / "pyproject.toml").write_text(
        (
            "[project]\n"
            'name = "x"\n'
            'version = "0.0.0"\n'
            'requires-python = ">=3.12"\n'
            "\n"
            "[project.optional-dependencies]\n"
            "ui = []\n"
        ),
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(repo_dir), "add", "."], check=True, env=env)
    subprocess.run(
        ["git", "-C", str(repo_dir), "commit", "-q", "-m", "init"],
        check=True,
        env=env,
    )
    if with_remote is not None:
        subprocess.run(
            ["git", "-C", str(repo_dir), "remote", "add", "origin", str(with_remote)],
            check=True,
            env=env,
        )
        subprocess.run(
            ["git", "-C", str(repo_dir), "fetch", "-q", "origin"],
            check=True,
            env=env,
        )
        # Set master to track origin/master so `git diff HEAD origin/master`
        # succeeds.
        subprocess.run(
            ["git", "-C", str(repo_dir), "branch", "--set-upstream-to=origin/master", "master"],
            check=False,
            env=env,
        )


@_skip_no_bash_or_git
def test_deploy_check_only_unknown_flag_rejected(tmp_path: Path) -> None:
    """The flag parser rejects unknown options with exit 2."""
    fake_home = tmp_path / "home"
    repo_dir = fake_home / "void_furnace"
    _init_local_repo(repo_dir)
    env = {**os.environ, "HOME": str(fake_home), "GH_TOKEN": "fake-token-for-test"}
    result = subprocess.run(
        [_BASH or "bash", str(DEPLOY_SH), "--bogus-flag"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.returncode == 2
    assert "unknown flag" in result.stderr.lower()


@_skip_no_bash_or_git
@_skip_no_posix
def test_deploy_check_only_runs_dry_run_and_exits_clean(tmp_path: Path) -> None:
    """H3 Inv 4 happy path: --check-only against a synthetic repo with
    no remote changes exits 0 and does NOT restart any service.

    Verifies the dry-run path:
      - git fetch ran (would fail if credential helper / remote auth were broken),
      - git diff HEAD origin/master --stat printed,
      - uv sync --dry-run completed,
      - service was NOT restarted (we'd see a sudo invocation otherwise).
    """
    # Bare "origin" remote that the local clone fetches from.
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-q", "-b", "master", str(bare)], check=True)

    # Seed the bare with one commit so origin/master exists.
    seed = tmp_path / "seed"
    _init_local_repo(seed)
    subprocess.run(
        ["git", "-C", str(seed), "remote", "add", "origin", str(bare)],
        check=True,
    )
    env_push = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }
    subprocess.run(
        ["git", "-C", str(seed), "push", "-q", "origin", "master"],
        check=True,
        env=env_push,
    )

    # Clone bare into the factory user's HOME.
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    repo_dir = fake_home / "void_furnace"
    subprocess.run(["git", "clone", "-q", str(bare), str(repo_dir)], check=True)
    # Ensure pyproject is present (came from origin's commit).
    assert (repo_dir / "pyproject.toml").is_file()

    env = {**os.environ, "HOME": str(fake_home), "GH_TOKEN": "fake-token-for-test"}
    result = subprocess.run(
        [_BASH or "bash", str(DEPLOY_SH), "--check-only"],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(fake_home),
    )

    # Exit 0 (no remote changes, no errors).
    assert result.returncode == 0, f"stdout=\n{result.stdout}\nstderr=\n{result.stderr}"
    # The dry-run lifecycle steps emitted their log lines.
    assert "check-only: git fetch" in result.stdout
    assert "check-only: git diff HEAD origin/master --stat" in result.stdout
    assert "check-only: uv sync --extra ui --dry-run" in result.stdout
    assert "check-only: OK" in result.stdout
    # No service restart attempted (no sudo / systemctl in dry-run path).
    assert "systemctl restart" not in result.stdout
    assert "doctor" not in result.stdout
