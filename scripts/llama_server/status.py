"""Runtime status reader the operator UI can call (Phase OMR Step 1).

Returns the currently-resident model + the live runtime params (ctx-size,
batch-size, n-cpu-moe, KV-cache type, current lifecycle mode) by combining:

  1. llama-server's ``/props`` endpoint (the live, authoritative ctx/batch
     the running server actually loaded), when reachable; and
  2. the manager's own :class:`~scripts.llama_server.config.RuntimeTopology`
     config state (lifecycle mode, n-cpu-moe, KV-cache type -- knobs that
     ``/props`` does not echo back).

It hits ``/props`` (NOT ``/metrics``): scraping Prometheus ``/metrics``
resets llama-server's idle-unload timer, so a UI poll would prevent a
model from ever sleeping. ``/props`` is a plain read with no such side
effect.

Fully defensive: any network failure (server down, timeout, refused,
malformed JSON) degrades to ``None``-ish fields and a ``server_up=False``
flag, so it never crashes the page. Step 14 imports
:func:`read_status` from the Streamlit UI -- this module therefore has NO
streamlit import.

Stdlib only (urllib.request, json) -- matches the deepseek / ollama_agentic
adapters' HTTP convention (no third-party HTTP lib).
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from scripts.llama_server.config import RuntimeTopology


@dataclass(frozen=True)
class RuntimeStatus:
    """A one-glance snapshot of the live runtime for the UI banner / Health.

    Every llama-server-derived field is ``None`` when the server is down,
    so the renderer shows a placeholder rather than crashing. The
    config-derived fields (``lifecycle_mode``, ``n_cpu_moe``,
    ``kv_cache_type``) come from the manager's topology and are present
    even when the server is unreachable.
    """

    server_up: bool
    # From /props (live) when up; else None.
    resident_model: str | None
    ctx_size: int | None
    batch_size: int | None
    ubatch_size: int | None
    n_gpu_layers: int | None
    # From the manager's config (always available).
    lifecycle_mode: str
    n_cpu_moe: int | None
    kv_cache_type: str | None
    endpoint: str
    sampled_at: str


def _props_url(host: str, port: int) -> str:
    return f"http://{host}:{port}/props"


def _fetch_props(url: str, *, timeout_s: float) -> dict[str, Any] | None:
    """GET ``/props`` and return the parsed JSON dict, or ``None`` on any failure.

    Never raises: server-down, timeout, refused, non-200, and malformed
    JSON all degrade to ``None``.
    """
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:  # noqa: S310 -- loopback llama-server
            if resp.status != 200:
                return None
            raw = resp.read()
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _extract_int(props: dict[str, Any], *keys: str) -> int | None:
    """First int value among ``keys`` (top-level or under ``default_generation_settings``).

    llama-server's ``/props`` nests the active context/batch under
    ``default_generation_settings`` in recent builds and exposes some at the
    top level in others -- check both, defensively, returning the first int.
    """
    nested = props.get("default_generation_settings")
    sources: list[dict[str, Any]] = [props]
    if isinstance(nested, dict):
        sources.append(nested)
    for source in sources:
        for key in keys:
            value = source.get(key)
            if isinstance(value, bool):
                continue
            if isinstance(value, int):
                return value
    return None


def _extract_resident_model(props: dict[str, Any]) -> str | None:
    """Best-effort resident-model id from ``/props``.

    llama-server reports the loaded model under ``model_path`` (a file
    path) or ``model`` depending on build; fall back to the basename of a
    path so the UI shows a friendly id.
    """
    for key in ("model", "model_alias"):
        value = props.get(key)
        if isinstance(value, str) and value:
            return value
    path = props.get("model_path")
    if isinstance(path, str) and path:
        # Show the file's basename (e.g. "Qwen3-Coder-30B-...gguf").
        return path.replace("\\", "/").rsplit("/", 1)[-1]
    return None


def read_status(
    topology: RuntimeTopology,
    *,
    timeout_s: float = 2.0,
    _fetch: Any = None,
) -> RuntimeStatus:
    """Read the live runtime status, combining ``/props`` + the topology config.

    Args:
        topology: the manager's runtime config (provides lifecycle mode +
            n-cpu-moe + KV-cache type, and the host/port to probe).
        timeout_s: per-request timeout for the ``/props`` GET.
        _fetch: test seam -- a callable ``(url, *, timeout_s) -> dict | None``
            substituted for :func:`_fetch_props`. Production callers leave
            it ``None`` (uses the real HTTP fetch).

    Never raises: a down server yields ``server_up=False`` with ``None``
    live fields but valid config-derived fields.
    """
    fetch = _fetch if _fetch is not None else _fetch_props
    host = topology.defaults.host
    port = topology.defaults.port
    endpoint = f"http://{host}:{port}"
    sampled_at = datetime.now(UTC).isoformat()

    props = fetch(_props_url(host, port), timeout_s=timeout_s)

    if props is None:
        # Server down -- live fields None, config fields from topology.
        # Resident model is unknown when the server is unreachable.
        return RuntimeStatus(
            server_up=False,
            resident_model=None,
            ctx_size=None,
            batch_size=None,
            ubatch_size=None,
            n_gpu_layers=None,
            lifecycle_mode=topology.lifecycle_mode,
            n_cpu_moe=topology.defaults.n_cpu_moe,
            kv_cache_type=topology.defaults.kv_cache_type,
            endpoint=endpoint,
            sampled_at=sampled_at,
        )

    resident_model = _extract_resident_model(props)
    # When /props names a known model, prefer that model's effective config
    # for the static knobs (n_cpu_moe / kv_cache_type) so a swapped-in model
    # with overrides is reported accurately.
    eff = topology.defaults
    if resident_model is not None and resident_model in topology.models:
        eff = topology.effective(resident_model)

    return RuntimeStatus(
        server_up=True,
        resident_model=resident_model,
        ctx_size=_extract_int(props, "n_ctx", "ctx_size"),
        batch_size=_extract_int(props, "n_batch", "batch_size"),
        ubatch_size=_extract_int(props, "n_ubatch", "ubatch_size"),
        n_gpu_layers=_extract_int(props, "n_gpu_layers"),
        lifecycle_mode=topology.lifecycle_mode,
        n_cpu_moe=eff.n_cpu_moe,
        kv_cache_type=eff.kv_cache_type,
        endpoint=endpoint,
        sampled_at=sampled_at,
    )


__all__ = [
    "RuntimeStatus",
    "read_status",
]
