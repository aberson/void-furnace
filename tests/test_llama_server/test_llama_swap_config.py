"""Tests for ``scripts.llama_server.llama_swap_config`` (Phase OMR Step 1).

Covers the lifecycle manager config generation in BOTH modes
(keep-resident vs on-demand), that each model's ``cmd`` is the resolved
llama-server command (so ``--jinja`` + q8_0 KV flow through), and that the
generated YAML is valid (round-trips through ``yaml.safe_load``).
"""

from __future__ import annotations

from typing import Any

import yaml

from scripts.llama_server.config import LlamaServerDefaults, ModelSpec, RuntimeTopology
from scripts.llama_server.llama_swap_config import (
    build_llama_swap_config,
    render_llama_swap_yaml,
)


def _topology(*, lifecycle_mode: str, idle_unload_seconds: int = 600) -> RuntimeTopology:
    return RuntimeTopology(
        defaults=LlamaServerDefaults(),
        models={
            "coder-30b": ModelSpec(model_id="coder-30b", gguf_path="/models/coder.gguf"),
            "general-35b": ModelSpec(
                model_id="general-35b",
                gguf_path="/models/general.gguf",
                reasoning_format="deepseek",
                port=8081,
            ),
        },
        role_models={"coder": "coder-30b", "triage": "general-35b"},
        lifecycle_mode=lifecycle_mode,
        idle_unload_seconds=idle_unload_seconds,
    )


# --- Both-mode selection (the acceptance criterion) ---------------------


def test_keep_resident_mode_sets_ttl_zero() -> None:
    """keep-resident => ttl:0 (never auto-unload) for every model."""
    config = build_llama_swap_config(_topology(lifecycle_mode="keep-resident"))
    for model in config["models"].values():
        assert model["ttl"] == 0


def test_on_demand_mode_sets_idle_ttl() -> None:
    """on-demand => ttl:<idle_unload_seconds> so idle models unload."""
    config = build_llama_swap_config(_topology(lifecycle_mode="on-demand", idle_unload_seconds=300))
    for model in config["models"].values():
        assert model["ttl"] == 300


def test_no_fake_lifecycle_mode_key() -> None:
    """HIGH 2: ``lifecycleMode`` is NOT a real llama-swap key (it would be
    silently ignored) -- it must not appear as a live config key."""
    for mode in ("keep-resident", "on-demand"):
        config = build_llama_swap_config(_topology(lifecycle_mode=mode))
        assert "lifecycleMode" not in config


def test_keep_resident_preloads_coder_model() -> None:
    """HIGH 2: keep-resident preloads the resident model (prefers the coder)
    via the REAL ``hooks.on_startup.preload`` mechanism so the first tick pays
    no load cost."""
    config = build_llama_swap_config(_topology(lifecycle_mode="keep-resident"))
    assert "startupModel" not in config  # the fake key must be gone
    assert config["hooks"]["on_startup"]["preload"] == ["coder-30b"]


def test_on_demand_has_no_preload_hook() -> None:
    """on-demand does not preload -- models load on first request / unload on
    idle TTL, so no ``hooks`` block is emitted."""
    config = build_llama_swap_config(_topology(lifecycle_mode="on-demand"))
    assert "hooks" not in config
    assert "startupModel" not in config


def test_single_model_keep_resident_preloads_it() -> None:
    topology = RuntimeTopology(
        defaults=LlamaServerDefaults(),
        models={"only": ModelSpec(model_id="only", gguf_path="/only.gguf")},
        role_models={},
        lifecycle_mode="keep-resident",
    )
    config = build_llama_swap_config(topology)
    assert config["hooks"]["on_startup"]["preload"] == ["only"]


def test_two_modes_from_same_topology_differ() -> None:
    """MEDIUM: the SAME topology in each mode must produce DIFFERENT configs.

    Guards against a future regression that collapses the mode distinction
    (e.g. dropping the preload hook, or emitting the same ttl for both).
    """
    keep = build_llama_swap_config(
        _topology(lifecycle_mode="keep-resident", idle_unload_seconds=300)
    )
    demand = build_llama_swap_config(_topology(lifecycle_mode="on-demand", idle_unload_seconds=300))

    # The configs are not identical.
    assert keep != demand
    # ttl differs: keep-resident is 0 (never unload), on-demand is the idle TTL.
    for model_id in keep["models"]:
        assert keep["models"][model_id]["ttl"] == 0
        assert demand["models"][model_id]["ttl"] == 300
    # Preload hook present in keep-resident, absent in on-demand.
    assert "hooks" in keep
    assert "hooks" not in demand


# --- Each cmd is the resolved llama-server command ----------------------


def test_each_model_cmd_carries_mandatory_flags() -> None:
    config = build_llama_swap_config(_topology(lifecycle_mode="keep-resident"))
    for model_id, model in config["models"].items():
        cmd = model["cmd"]
        assert "--jinja" in cmd, f"{model_id} cmd missing --jinja"
        assert "q8_0" in cmd, f"{model_id} cmd missing q8_0 KV"
        assert "--n-cpu-moe" in cmd, f"{model_id} cmd missing --n-cpu-moe"


def test_each_model_cmd_uses_port_macro_not_static_port() -> None:
    """HIGH 1: each cmd binds llama-swap's ${PORT} macro, NOT a static port
    (8080 would collide with llama-swap's own --listen port)."""
    config = build_llama_swap_config(_topology(lifecycle_mode="keep-resident"))
    for model_id, model in config["models"].items():
        cmd = model["cmd"]
        assert "--port ${PORT}" in cmd, f"{model_id} cmd missing --port ${{PORT}}"
        # No static port should be emitted in the swap cmd (neither the
        # default 8080 nor the general-35b override 8081).
        assert "--port 8080" not in cmd, f"{model_id} cmd has static --port 8080"
        assert "--port 8081" not in cmd, f"{model_id} cmd has static --port 8081"
        # llama-swap binds the backend host, so --host is omitted in the cmd.
        assert "--host" not in cmd, f"{model_id} swap cmd should omit --host"


def test_per_model_proxy_uses_port_macro() -> None:
    """HIGH 1: proxy is llama-swap's default ${PORT} form, not a static
    http://127.0.0.1:8080 (which collided with llama-swap's listen port)."""
    config = build_llama_swap_config(_topology(lifecycle_mode="keep-resident"))
    for model_id, model in config["models"].items():
        assert model["proxy"] == "http://localhost:${PORT}", model_id


# --- Generated YAML is valid --------------------------------------------


def test_rendered_yaml_parses() -> None:
    """The generated config.yaml must be valid YAML (config-lint in a test)."""
    text = render_llama_swap_yaml(_topology(lifecycle_mode="keep-resident"))
    parsed: dict[str, Any] = yaml.safe_load(text)
    assert isinstance(parsed, dict)
    # lifecycleMode is NOT a real key -- it must not survive into parsed YAML.
    assert "lifecycleMode" not in parsed
    assert set(parsed["models"]) == {"coder-30b", "general-35b"}
    # Real preload hook round-trips through YAML.
    assert parsed["hooks"]["on_startup"]["preload"] == ["coder-30b"]


def test_rendered_yaml_has_documenting_header() -> None:
    text = render_llama_swap_yaml(_topology(lifecycle_mode="on-demand"))
    assert text.startswith("# llama-swap config")
    assert "lifecycle_mode: on-demand" in text


def test_rendered_yaml_round_trip_preserves_cmds() -> None:
    topology = _topology(lifecycle_mode="on-demand")
    parsed = yaml.safe_load(render_llama_swap_yaml(topology))
    for model_id in topology.models:
        # The swap cmd uses the ${PORT} macro, so compare against the
        # macro-substituted form (the same one build_llama_swap_config emits).
        assert parsed["models"][model_id]["cmd"] == topology.resolve_command_str(
            model_id, port_token="${PORT}"
        )
