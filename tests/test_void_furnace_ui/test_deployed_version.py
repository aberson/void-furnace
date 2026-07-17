"""Unit tests for :mod:`void_furnace_ui.services.deployed_version`.

Exercises the git-SHA resolution + harness-version fallback matrix against
a REAL temp git repo (so the ``git rev-parse`` path runs, not a mock) with
the harness loader's :func:`current` monkeypatched.

Phase OMR Step 14 additions: tests for ``active_models`` (harness snapshot
projection) and ``runtime_info`` (llama-server /props projection), both of
which degrade gracefully on failure.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from void_furnace.harness import loader as harness_loader
from void_furnace_ui.services import deployed_version as dv_mod
from void_furnace_ui.services.deployed_version import (
    RuntimeInfo,
    deployed_version,
)


def _init_git_repo(path: Path) -> str:
    """Init a git repo with one empty commit; return its short HEAD sha."""
    subprocess.run(["git", "init", "-q"], cwd=str(path), check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=t@example.com",
            "-c",
            "user.name=tester",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "init",
        ],
        cwd=str(path),
        check=True,
    )
    out = subprocess.run(
        ["git", "-C", str(path), "rev-parse", "--short", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.strip()


def _stub_harness(version: str = "v1", models: dict[str, Any] | None = None) -> Any:
    """Return a SimpleNamespace that mimics a HarnessSnapshot for tests."""
    if models is None:
        models = {
            "coder": SimpleNamespace(provider="anthropic_cli", model_id="claude-sonnet-4-6"),
            "triage": SimpleNamespace(provider="anthropic_cli", model_id="claude-sonnet-4-6"),
        }
    return SimpleNamespace(version=version, models=models)


# ---------------------------------------------------------------------------
# Existing tests (sha + harness_version -- unchanged behaviour)
# ---------------------------------------------------------------------------


def test_resolves_sha_and_harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A real git repo + a stubbed harness CURRENT -> both fields resolved."""
    expected_sha = _init_git_repo(tmp_path)
    monkeypatch.setattr(harness_loader, "current", lambda: SimpleNamespace(version="v9"))
    monkeypatch.setattr(dv_mod, "_load_topology_fn", lambda _p: None)
    monkeypatch.setattr(dv_mod, "_read_status_fn", lambda _t: None)

    dv = deployed_version(tmp_path)

    assert dv.factory_sha == expected_sha
    assert dv.harness_version == "v9"


def test_non_git_dir_yields_none_sha(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A path that is not a git repo -> factory_sha is None (returncode != 0)."""
    monkeypatch.setattr(harness_loader, "current", lambda: SimpleNamespace(version="v1"))
    monkeypatch.setattr(dv_mod, "_load_topology_fn", lambda _p: None)
    monkeypatch.setattr(dv_mod, "_read_status_fn", lambda _t: None)
    not_a_repo = tmp_path / "plain"
    not_a_repo.mkdir()

    dv = deployed_version(not_a_repo)

    assert dv.factory_sha is None
    assert dv.harness_version == "v1"


def test_harness_loader_failure_degrades_to_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A broken harness CURRENT -> harness_version 'unknown'; the SHA is unaffected."""
    expected_sha = _init_git_repo(tmp_path)

    def _boom() -> object:
        raise RuntimeError("CURRENT pointer missing")

    monkeypatch.setattr(harness_loader, "current", _boom)
    monkeypatch.setattr(dv_mod, "_load_topology_fn", lambda _p: None)
    monkeypatch.setattr(dv_mod, "_read_status_fn", lambda _t: None)

    dv = deployed_version(tmp_path)

    assert dv.factory_sha == expected_sha
    assert dv.harness_version == "unknown"


def test_missing_git_binary_yields_none_sha(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A FileNotFoundError (git not on PATH) is caught -> factory_sha None."""
    monkeypatch.setattr(harness_loader, "current", lambda: SimpleNamespace(version="v1"))
    monkeypatch.setattr(dv_mod, "_load_topology_fn", lambda _p: None)
    monkeypatch.setattr(dv_mod, "_read_status_fn", lambda _t: None)

    def _no_git(*_a: object, **_kw: object) -> object:
        raise FileNotFoundError("git not on PATH")

    monkeypatch.setattr(dv_mod.subprocess, "run", _no_git)

    dv = deployed_version(tmp_path)

    assert dv.factory_sha is None
    assert dv.harness_version == "v1"


# ---------------------------------------------------------------------------
# active_models tests (Phase OMR Step 14)
# ---------------------------------------------------------------------------


def test_active_models_populated_from_harness_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """active_models reflects the harness snapshot's per-role model assignments."""
    snap = _stub_harness(
        version="v4",
        models={
            "coder": SimpleNamespace(provider="llamacpp_agentic", model_id="qwen3-coder-30b"),
            "triage": SimpleNamespace(provider="llamacpp", model_id="general-35b"),
        },
    )
    monkeypatch.setattr(harness_loader, "current", lambda: snap)
    monkeypatch.setattr(dv_mod, "_load_topology_fn", lambda _p: None)
    monkeypatch.setattr(dv_mod, "_read_status_fn", lambda _t: None)

    dv = deployed_version(tmp_path)

    assert dv.active_models == {
        "coder": "llamacpp_agentic:qwen3-coder-30b",
        "triage": "llamacpp:general-35b",
    }


def test_active_models_empty_when_harness_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Harness loader failure -> active_models is empty dict, not an error."""

    def _boom() -> object:
        raise RuntimeError("harness broken")

    monkeypatch.setattr(harness_loader, "current", _boom)
    monkeypatch.setattr(dv_mod, "_load_topology_fn", lambda _p: None)
    monkeypatch.setattr(dv_mod, "_read_status_fn", lambda _t: None)

    dv = deployed_version(tmp_path)

    assert dv.active_models == {}
    assert dv.harness_version == "unknown"


def test_active_models_format_is_provider_colon_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Format is '<provider>:<model_id>' so provider is always visible."""
    snap = _stub_harness(
        models={
            "coder": SimpleNamespace(provider="anthropic_cli", model_id="claude-sonnet-4-6"),
        }
    )
    monkeypatch.setattr(harness_loader, "current", lambda: snap)
    monkeypatch.setattr(dv_mod, "_load_topology_fn", lambda _p: None)
    monkeypatch.setattr(dv_mod, "_read_status_fn", lambda _t: None)

    dv = deployed_version(tmp_path)

    assert dv.active_models["coder"] == "anthropic_cli:claude-sonnet-4-6"


# ---------------------------------------------------------------------------
# runtime_info tests (Phase OMR Step 14)
# ---------------------------------------------------------------------------


def _make_runtime_status(
    *,
    server_up: bool = True,
    lifecycle_mode: str = "keep-resident",
    resident_model: str | None = "qwen3-coder-30b",
    ctx_size: int | None = 16384,
    batch_size: int | None = 2048,
    n_cpu_moe: int | None = 24,
    kv_cache_type: str | None = "q8_0",
) -> SimpleNamespace:
    """Build a fake RuntimeStatus-shaped object for tests."""
    return SimpleNamespace(
        server_up=server_up,
        lifecycle_mode=lifecycle_mode,
        resident_model=resident_model,
        ctx_size=ctx_size,
        batch_size=batch_size,
        n_cpu_moe=n_cpu_moe,
        kv_cache_type=kv_cache_type,
    )


def test_runtime_info_populated_when_server_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When llama-server is reachable, runtime_info carries live params."""
    rs = _make_runtime_status()
    monkeypatch.setattr(harness_loader, "current", lambda: _stub_harness())
    monkeypatch.setattr(dv_mod, "_load_topology_fn", lambda _p: object())
    monkeypatch.setattr(dv_mod, "_read_status_fn", lambda _t: rs)

    dv = deployed_version(tmp_path)

    assert dv.runtime_info is not None
    ri = dv.runtime_info
    assert ri.server_up is True
    assert ri.lifecycle_mode == "keep-resident"
    assert ri.resident_model == "qwen3-coder-30b"
    assert ri.ctx_size == 16384
    assert ri.batch_size == 2048
    assert ri.n_cpu_moe == 24
    assert ri.kv_cache_type == "q8_0"


def test_runtime_info_reflects_server_down(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """When llama-server is unreachable, runtime_info.server_up is False and live fields None."""
    rs = _make_runtime_status(
        server_up=False,
        resident_model=None,
        ctx_size=None,
        batch_size=None,
        n_cpu_moe=None,
        kv_cache_type=None,
    )
    monkeypatch.setattr(harness_loader, "current", lambda: _stub_harness())
    monkeypatch.setattr(dv_mod, "_load_topology_fn", lambda _p: object())
    monkeypatch.setattr(dv_mod, "_read_status_fn", lambda _t: rs)

    dv = deployed_version(tmp_path)

    assert dv.runtime_info is not None
    assert dv.runtime_info.server_up is False
    assert dv.runtime_info.resident_model is None
    assert dv.runtime_info.ctx_size is None


def test_runtime_info_none_when_topology_load_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A topology load exception -> runtime_info is None, not an error."""

    def _boom(_path: Path) -> object:
        raise OSError("topology.toml not found")

    monkeypatch.setattr(harness_loader, "current", lambda: _stub_harness())
    monkeypatch.setattr(dv_mod, "_load_topology_fn", _boom)
    monkeypatch.setattr(dv_mod, "_read_status_fn", lambda _t: None)

    dv = deployed_version(tmp_path)

    assert dv.runtime_info is None


def test_runtime_info_none_when_read_status_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read_status exception (network error) -> runtime_info is None."""

    def _boom(_topology: object) -> object:
        raise ConnectionRefusedError("llama-server not running")

    monkeypatch.setattr(harness_loader, "current", lambda: _stub_harness())
    monkeypatch.setattr(dv_mod, "_load_topology_fn", lambda _p: object())
    monkeypatch.setattr(dv_mod, "_read_status_fn", _boom)

    dv = deployed_version(tmp_path)

    assert dv.runtime_info is None


def test_runtime_info_is_RuntimeInfo_dataclass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """runtime_info is a proper RuntimeInfo instance (not a raw SimpleNamespace)."""
    rs = _make_runtime_status()
    monkeypatch.setattr(harness_loader, "current", lambda: _stub_harness())
    monkeypatch.setattr(dv_mod, "_load_topology_fn", lambda _p: object())
    monkeypatch.setattr(dv_mod, "_read_status_fn", lambda _t: rs)

    dv = deployed_version(tmp_path)

    assert isinstance(dv.runtime_info, RuntimeInfo)


def test_topology_path_uses_repo_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """topology path passed to load_topology is <repo_root>/scripts/llama_server/topology.toml."""
    captured: list[Path] = []

    def _capture_path(path: Path) -> object:
        captured.append(path)
        raise OSError("stop here")

    monkeypatch.setattr(harness_loader, "current", lambda: _stub_harness())
    monkeypatch.setattr(dv_mod, "_load_topology_fn", _capture_path)
    monkeypatch.setattr(dv_mod, "_read_status_fn", lambda _t: None)

    deployed_version(tmp_path)

    assert len(captured) == 1
    assert captured[0] == tmp_path / "scripts" / "llama_server" / "topology.toml"
