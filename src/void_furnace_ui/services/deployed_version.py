"""Deployed-version indicator data: the factory clone's HEAD short-SHA,
the active harness version, the per-role model assignments, and (when
reachable) the live llama.cpp runtime params.

The operator UI runs on the substrate FROM the deployed checkout, so
``git -C <repo_root> rev-parse --short HEAD`` is the actual running code
version -- the answer to "what is deployed right now?". Paired with the
active ``harness/CURRENT`` (re-read on every call via
:func:`void_furnace.harness.loader.current`, per the loader's D12 contract)
it gives a one-glance "what code + which harness is live" indicator that
tracks a ``git pull`` / ``harness checkout`` without a UI restart.

**Phase OMR Step 14** extends this with two additional fields:

* ``active_models`` -- the per-role model assignments from the active harness
  snapshot (``snapshot.models``). Each entry is ``"provider:model_id"`` so
  the operator can see at a glance whether the factory is on OAuth
  (``anthropic_cli:claude-sonnet-4-6``) or local-model
  (``llamacpp:qwen3-coder-30b``) and which model each role uses.

* ``runtime_info`` -- the live llama.cpp runtime params (ctx-size, batch-size,
  n-cpu-moe, KV-cache type, current lifecycle mode, resident model) read from
  llama-server ``/props`` via :mod:`scripts.llama_server.status`. ``None``
  when llama-server is unreachable or the topology file is absent -- the
  banner falls back gracefully to harness-only info.

Fully defensive: any failure (git missing, harness broken, llama-server down,
topology file absent, import error) degrades the affected field to ``None`` /
``"unknown"`` / ``{}`` rather than raising into the page. Mirrors the
:func:`void_furnace.main._capture_factory_version` discipline (30s timeout,
``shell=False``, captured output).

NO streamlit import (enforced by
``tests/test_void_furnace_ui/test_no_streamlit_in_services.py``): this is a
data builder; the rendering lives in ``_banner.render_deployed_version``.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from void_furnace.harness import loader as harness_loader


@dataclass(frozen=True)
class RuntimeInfo:
    """Banner-visible snapshot of the live llama-server runtime state.

    All llama-server-derived fields (``ctx_size``, ``batch_size``,
    ``n_cpu_moe``, ``kv_cache_type``, ``resident_model``) are ``None``
    when the server is unreachable. ``lifecycle_mode`` and ``server_up``
    are always set (they come from the topology config + the probe
    result respectively).

    This is a display-oriented projection of
    :class:`scripts.llama_server.status.RuntimeStatus` -- only the
    fields needed by the banner are carried here, keeping the service
    module's own types self-contained (no top-level import from
    ``scripts/``).
    """

    server_up: bool
    lifecycle_mode: str
    resident_model: str | None
    ctx_size: int | None
    batch_size: int | None
    n_cpu_moe: int | None
    kv_cache_type: str | None


@dataclass(frozen=True)
class DeployedVersion:
    """The deployed factory code SHA + the active harness state.

    ``factory_sha`` is the short HEAD sha of the running checkout, or
    ``None`` when git cannot resolve it. ``harness_version`` is the active
    ``harness/CURRENT`` (e.g. ``"v1"``), or ``"unknown"`` on loader failure.

    ``active_models`` maps each role (``"coder"``, ``"triage"``, ...) to a
    ``"provider:model_id"`` display string. Empty dict when the harness
    snapshot cannot be loaded.

    ``runtime_info`` carries the live llama-server runtime params when
    reachable, or ``None`` when the server is down / the topology file is
    absent.
    """

    factory_sha: str | None
    harness_version: str
    active_models: dict[str, str]
    runtime_info: RuntimeInfo | None


# ---------------------------------------------------------------------------
# Module-level DI seams (monkeypatched in tests to avoid real I/O)
# ---------------------------------------------------------------------------

# Typed Any so the module does not need a top-level import from scripts.llama_server
# (which is not on mypy_path). Production defaults are resolved lazily inside
# _resolve_runtime_info(). Tests monkeypatch these attributes on the module object.
_load_topology_fn: Any = None
_read_status_fn: Any = None


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _factory_short_sha(repo_root: Path) -> str | None:
    """``git -C <repo_root> rev-parse --short HEAD`` or ``None`` on failure.

    Returns ``None`` for every failure mode (git missing, not-a-repo,
    timeout, permission, non-zero exit) so the caller can render a
    placeholder rather than raising into the page.
    """
    try:
        result = subprocess.run(  # KDD-13: bounded, shell=False, captured
            ["git", "-C", str(repo_root), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            shell=False,
            timeout=30,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def _resolve_active_models() -> dict[str, str]:
    """Return role-to-display-string map from the active harness snapshot.

    Each entry is ``"<provider>:<model_id>"`` (e.g.
    ``"anthropic_cli:claude-sonnet-4-6"`` or ``"llamacpp:qwen3-coder-30b"``).
    Returns an empty dict on any failure (broken CURRENT pointer, parse
    error, etc.) rather than raising.
    """
    try:
        snap = harness_loader.current()
        return {
            role: f"{assignment.provider}:{assignment.model_id}"
            for role, assignment in snap.models.items()
        }
    except Exception:  # noqa: BLE001 -- defensive on harness IO
        return {}


def _resolve_runtime_info(repo_root: Path) -> RuntimeInfo | None:
    """Load topology + probe llama-server ``/props``, returning a
    :class:`RuntimeInfo` snapshot, or ``None`` on any failure.

    Import from ``scripts.llama_server.*`` is done lazily (inside this
    function) because ``scripts/`` is not on ``mypy_path``. The lazy
    import works at runtime because:

    * The systemd ``void_furnace_ui.service`` sets
      ``WorkingDirectory=/home/factory/void_furnace``, so the repo root
      is the process cwd and ``scripts`` is importable as a package.
    * Tests wire the repo root into ``sys.path`` via ``tests/conftest.py``.

    The module-level ``_load_topology_fn`` / ``_read_status_fn`` seams
    allow tests to monkeypatch without triggering real HTTP or file I/O.
    """
    try:
        load_fn = _load_topology_fn
        if load_fn is None:
            from scripts.llama_server.config import load_topology

            load_fn = load_topology

        read_fn = _read_status_fn
        if read_fn is None:
            from scripts.llama_server.status import read_status

            read_fn = read_status
    except ImportError:
        return None

    topology_path = repo_root / "scripts" / "llama_server" / "topology.toml"
    try:
        topology = load_fn(topology_path)
        if topology is None:
            return None
        rs = read_fn(topology)
        if rs is None:
            return None
        return RuntimeInfo(
            server_up=rs.server_up,
            lifecycle_mode=rs.lifecycle_mode,
            resident_model=rs.resident_model,
            ctx_size=rs.ctx_size,
            batch_size=rs.batch_size,
            n_cpu_moe=rs.n_cpu_moe,
            kv_cache_type=rs.kv_cache_type,
        )
    except Exception:  # noqa: BLE001 -- defensive on network + file IO
        return None


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def deployed_version(repo_root: Path) -> DeployedVersion:
    """Resolve the deployed factory SHA + active harness state + runtime info.

    Never raises: each sub-resolver degrades its field independently --
    a git failure -> ``factory_sha=None``; a harness loader failure ->
    ``harness_version="unknown"``, ``active_models={}``; a llama-server
    failure -> ``runtime_info=None``.
    """
    sha = _factory_short_sha(repo_root)
    try:
        harness_version = harness_loader.current().version
    except Exception:  # noqa: BLE001 -- defensive on harness IO; surface "unknown", never crash
        harness_version = "unknown"
    return DeployedVersion(
        factory_sha=sha,
        harness_version=harness_version,
        active_models=_resolve_active_models(),
        runtime_info=_resolve_runtime_info(repo_root),
    )
