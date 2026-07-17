"""Model lifecycle manager: llama-swap config generator.

Phase OMR Step 1 evaluated **llama-swap** (a purpose-built proxy: one
OpenAI-compatible endpoint, per-model launch commands, TTL-based unload)
vs a hand-rolled start/stop manager. We adopted **llama-swap** -- see
``scripts/llama_server/README.md`` for the decision + rationale.

This module is the deliverable for that choice: it maps each ``model_id``
in a :class:`~scripts.llama_server.config.RuntimeTopology` to its resolved
``llama-server`` command (from
:meth:`~scripts.llama_server.config.RuntimeTopology.resolve_command`) and
emits a llama-swap ``config.yaml`` that exposes BOTH lifecycle modes,
selected by the topology's ``lifecycle_mode``:

- ``keep-resident`` (default): every model is emitted with ``ttl: 0``
  (never auto-unload) and the resident model is preloaded on boot via
  llama-swap's ``hooks.on_startup.preload`` -- fast ticks, stays under the
  ~15-min #32 kill window.
- ``on-demand``: every model is emitted with the topology's
  ``idle_unload_seconds`` TTL so llama-swap unloads an idle model to free
  VRAM/RAM before loading the next role's model.

Each model's ``cmd`` uses llama-swap's ``${PORT}`` macro for the backend
port (llama-swap assigns a free, distinct port per model at spawn time),
with the matching ``proxy: http://localhost:${PORT}`` -- so a backend never
collides with llama-swap's own ``--listen`` port.

No subprocess is spawned and no file is downloaded; this RESOLVES commands
and SERIALIZES YAML. The YAML it emits is round-trip-validated by the
tests (``yaml.safe_load`` of the generated string).

PyYAML is a core dependency of void_furnace (see ``pyproject.toml``), so
importing ``yaml`` here is safe in every environment that runs the tests.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import yaml

from scripts.llama_server.config import LLAMA_SWAP_PORT_MACRO, RuntimeTopology

#: llama-swap ``ttl: 0`` means "never auto-unload" (keep-resident).
_KEEP_RESIDENT_TTL = 0

#: Per-model ``proxy`` URL for the swap config. ``${PORT}`` is llama-swap's
#: macro for the free backend port it assigns per model at spawn time -- using
#: it (instead of a static ``http://127.0.0.1:8080``) is what keeps the
#: default-port model from colliding with llama-swap's own ``--listen`` port
#: (HIGH 1). Per llama-swap's documented default-proxy form; the field could
#: even be omitted when ``${PORT}`` is in ``cmd``, but we emit it explicitly.
#: Step 2 (substrate install) must confirm this against the installed
#: llama-swap version.
_PROXY_PORT_MACRO_URL = f"http://localhost:{LLAMA_SWAP_PORT_MACRO}"


def build_llama_swap_config(topology: RuntimeTopology) -> dict[str, Any]:
    """Build the llama-swap config as a plain dict (pre-serialization).

    The dict contains ONLY real llama-swap keys (it loads YAML non-strictly,
    so any made-up top-level key is silently ignored -- HIGH 2). The shape
    mirrors llama-swap's documented schema:

        healthCheckTimeout: <seconds>
        models:
          <model_id>:
            cmd: <resolved llama-server command, --port ${PORT}>
            proxy: http://localhost:${PORT}
            ttl: <seconds | 0>
        hooks:               # keep-resident only
          on_startup:
            preload: [<resident model_id>]

    HIGH 1 -- each ``cmd`` uses llama-swap's ``${PORT}`` macro for the
    backend port (not the static 8080 that collided with llama-swap's own
    ``--listen`` port); ``proxy`` is the matching ``http://localhost:${PORT}``
    default form.

    HIGH 2 -- keep-resident preloads the resident model via the REAL
    ``hooks.on_startup.preload`` mechanism (a list of model_ids loaded on
    boot). The former ``startupModel`` key was NOT a real llama-swap key and
    was silently dropped, so the resident model never preloaded.

    The per-model ``cmd`` is the resolved ``llama-server`` command from the
    topology with the ``${PORT}`` macro substituted for the literal port --
    so the ``--jinja`` / q8_0-KV / ``--n-cpu-moe`` flags flow through
    unchanged (one source of truth: ``resolve_command``).

    Step 2 (substrate install) must confirm the ``${PORT}`` macro +
    ``hooks.on_startup.preload`` shape against the installed llama-swap
    version.
    """
    on_demand = topology.lifecycle_mode == "on-demand"
    ttl = topology.idle_unload_seconds if on_demand else _KEEP_RESIDENT_TTL

    models_block: dict[str, Any] = {}
    for model_id in sorted(topology.models):
        models_block[model_id] = {
            # ${PORT} macro: llama-swap assigns a free, distinct backend port
            # per model (avoids the --listen:8080 collision -- HIGH 1).
            "cmd": topology.resolve_command_str(model_id, port_token=LLAMA_SWAP_PORT_MACRO),
            "proxy": _PROXY_PORT_MACRO_URL,
            "ttl": ttl,
        }

    config: dict[str, Any] = {
        "healthCheckTimeout": 300,
        "models": models_block,
    }

    if not on_demand:
        startup_model = _resident_model_id(topology)
        if startup_model is not None:
            # REAL llama-swap preload (HIGH 2): load the resident model on
            # startup so the first tick pays no load cost (keep-resident
            # intent; relevant to the ~15-min #32 tick kill-window).
            config["hooks"] = {"on_startup": {"preload": [startup_model]}}

    return config


def render_llama_swap_yaml(topology: RuntimeTopology) -> str:
    """Render the llama-swap config to a YAML string.

    The leading comment block records the lifecycle mode + the generator
    so a `git diff` of the deployed config is self-documenting.
    """
    config = build_llama_swap_config(topology)
    # `lifecycle_mode` is recorded as a COMMENT only -- it is NOT a real
    # llama-swap key (llama-swap loads YAML non-strictly and would silently
    # ignore it). The mode is realized via the ttl + hooks.on_startup.preload
    # keys below, not a top-level marker.
    header = (
        "# llama-swap config -- GENERATED by scripts.llama_server.llama_swap_config.\n"
        "# Do not hand-edit: re-generate from the topology TOML.\n"
        f"# lifecycle_mode: {topology.lifecycle_mode}  (comment only -- not a llama-swap key)\n"
        "#   keep-resident => ttl:0 (never auto-unload) + hooks.on_startup.preload\n"
        f"#   on-demand     => ttl:{topology.idle_unload_seconds}s idle-unload per model\n"
        "# Each model's `cmd` is the resolved llama-server command "
        "(--jinja + q8_0 KV baked in)\n"
        "# with --port ${PORT} (llama-swap assigns a free backend port per model).\n"
    )
    body = yaml.safe_dump(config, sort_keys=True, default_flow_style=False)
    return header + body


def _resident_model_id(topology: RuntimeTopology) -> str | None:
    """Choose which model to preload in keep-resident mode.

    Prefers the coder's model (the hot path / longest role), then any role,
    then the lone model if only one exists. Returns ``None`` only when
    there are no role assignments AND more than one model (ambiguous --
    let llama-swap load on first request).
    """
    role_models: Mapping[str, str] = topology.role_models
    if "coder" in role_models:
        return role_models["coder"]
    if role_models:
        # Deterministic: first role by sorted name.
        first_role = sorted(role_models)[0]
        return role_models[first_role]
    if len(topology.models) == 1:
        return next(iter(topology.models))
    return None


__all__ = [
    "build_llama_swap_config",
    "render_llama_swap_yaml",
]
