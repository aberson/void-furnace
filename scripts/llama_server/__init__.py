"""llama.cpp ``llama-server`` runtime launch config + model lifecycle manager.

Phase OMR Step 1. Authors the launch configuration for void_furnace's
open / zero-OAuth loop and the model lifecycle manager that runs it.

This package RESOLVES and PRINTS commands and GENERATES config; it does
NOT download binaries or models (that is Step 2, an operator step).

Layout
------
- :mod:`scripts.llama_server.config` -- the runtime topology: per-model
  launch specs (``--jinja`` / ``--flash-attn`` / ``q8_0`` KV / ``--n-cpu-moe``
  / ctx / batch / gpu-layers / parallel) + per-role assignments + the
  lifecycle mode (``keep-resident`` | ``on-demand``). Loads a TOML file
  that mirrors ``harness/vN/models.toml`` conventions, and exposes
  :func:`~scripts.llama_server.config.RuntimeTopology.resolve_command`.
- :mod:`scripts.llama_server.llama_swap_config` -- generates the
  ``llama-swap`` YAML config (the adopted lifecycle mechanism; see
  ``README.md``) mapping each ``model_id`` to its resolved ``llama-server``
  command, in either lifecycle mode.
- :mod:`scripts.llama_server.status` -- the UI-callable status reader.
  Hits llama-server ``/props`` (NEVER ``/metrics`` -- that resets the
  idle-unload timer) and degrades gracefully when the server is down.
- :mod:`scripts.llama_server.cli` -- the ``--dry-run`` entry point that
  prints the fully-resolved command for a model.

Importable as ``scripts.llama_server.<module>`` from tests and (Step 14)
the Streamlit UI -- ``scripts/`` is already a package (``scripts/__init__.py``)
and pytest/the UI add the repo root to ``sys.path``.
"""

from __future__ import annotations

from scripts.llama_server.config import (
    DEFAULT_KV_CACHE_TYPE,
    LIFECYCLE_MODES,
    LlamaServerDefaults,
    ModelSpec,
    RuntimeTopology,
    TopologyConfigError,
    load_topology,
)
from scripts.llama_server.status import RuntimeStatus, read_status

__all__ = [
    "DEFAULT_KV_CACHE_TYPE",
    "LIFECYCLE_MODES",
    "LlamaServerDefaults",
    "ModelSpec",
    "RuntimeStatus",
    "RuntimeTopology",
    "TopologyConfigError",
    "load_topology",
    "read_status",
]
