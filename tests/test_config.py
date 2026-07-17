"""Tests for Config.from_env.

Step U1 adds `repo_root: Path` to the Config dataclass and a matching
`VF_REPO_ROOT` env override in `Config.from_env`. The two tests below
exercise both branches:

  - default-branch (env var unset) -> `/home/factory/void_furnace`
  - override-branch (env var set) -> Path(<value>)
"""

from __future__ import annotations

from pathlib import Path

import pytest

from void_furnace.config import Config


def test_repo_root_default_path_is_home_factory(monkeypatch: pytest.MonkeyPatch) -> None:
    """With VF_REPO_ROOT absent from the env, default is `/home/factory/void_furnace`.

    Uses `monkeypatch.delenv(..., raising=False)` so the host env's
    value (if any) doesn't pollute the test -- without this, a host
    that happens to have `VF_REPO_ROOT` set would silently skip the
    default branch and the test would assert against the wrong path.
    """
    monkeypatch.delenv("VF_REPO_ROOT", raising=False)
    config = Config.from_env(overrides={})
    assert config.repo_root == Path("/home/factory/void_furnace")


def test_repo_root_override_via_vf_repo_root_env(tmp_path: Path) -> None:
    """`VF_REPO_ROOT=/some/path` -> config.repo_root == Path('/some/path').

    Also verifies the field is normalized to Path (not left as str)
    -- the override path goes through `Path(env.get(...))` so the
    returned value MUST be a Path instance.
    """
    override = str(tmp_path / "custom-repo")
    config = Config.from_env(overrides={"VF_REPO_ROOT": override})
    assert config.repo_root == Path(override)
