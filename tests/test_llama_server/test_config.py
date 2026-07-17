"""Tests for ``scripts.llama_server.config`` (Phase OMR Step 1).

Covers the launch-command generator: the load-bearing tool-call
invariants (``--jinja`` always present; q8_0-class KV always present;
``q4_*`` KV rejected at load), the MoE / ctx / batch / gpu / parallel
flags, per-model overrides, the optional ``--reasoning-format`` flag,
and TOML loading + validation (unknown keys, bad types, role/model
cross-reference, ubatch>batch guard).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.llama_server.config import (
    DEFAULT_KV_CACHE_TYPE,
    LlamaServerDefaults,
    ModelSpec,
    RuntimeTopology,
    TopologyConfigError,
    load_topology,
    parse_topology_str,
)

# Path to the shipped sample topology.
SHIPPED_TOPOLOGY = (
    Path(__file__).resolve().parent.parent.parent / "scripts" / "llama_server" / "topology.toml"
)


def _topology(**overrides: object) -> RuntimeTopology:
    """Build a minimal valid topology for resolution tests."""
    defaults = LlamaServerDefaults()
    models = {
        "coder-30b": ModelSpec(
            model_id="coder-30b",
            gguf_path="/models/coder.gguf",
        ),
        "general-35b": ModelSpec(
            model_id="general-35b",
            gguf_path="/models/general.gguf",
            reasoning_format="deepseek",
        ),
    }
    role_models = {"coder": "coder-30b", "triage": "general-35b"}
    kwargs: dict[str, object] = {
        "defaults": defaults,
        "models": models,
        "role_models": role_models,
    }
    kwargs.update(overrides)
    return RuntimeTopology(**kwargs)  # type: ignore[arg-type]


# --- The load-bearing tool-call invariants ------------------------------


def test_resolved_command_always_includes_jinja() -> None:
    """--jinja is MANDATORY: without it llama-server returns zero tool_calls."""
    argv = _topology().resolve_command("coder-30b")
    assert "--jinja" in argv


def test_resolved_command_includes_q8_0_kv_flags() -> None:
    """KV cache must be q8_0 (not q4_0) for tool-calling — both k and v."""
    argv = _topology().resolve_command("coder-30b")
    assert argv.count("q8_0") == 2
    k_idx = argv.index("--cache-type-k")
    v_idx = argv.index("--cache-type-v")
    assert argv[k_idx + 1] == "q8_0"
    assert argv[v_idx + 1] == "q8_0"


def test_default_kv_cache_type_is_q8_0() -> None:
    assert DEFAULT_KV_CACHE_TYPE == "q8_0"
    assert LlamaServerDefaults().kv_cache_type == "q8_0"


@pytest.mark.parametrize("bad_kv", ["q4_0", "q4_1", "iq4_nl"])
def test_q4_kv_cache_rejected_at_defaults(bad_kv: str) -> None:
    """Aggressive (q4_*) KV quant degrades tool-calling — rejected loudly."""
    with pytest.raises(TopologyConfigError, match="unsafe for tool-calling"):
        LlamaServerDefaults(kv_cache_type=bad_kv)


def test_q4_kv_cache_rejected_per_model() -> None:
    with pytest.raises(TopologyConfigError, match="unsafe for tool-calling"):
        ModelSpec(model_id="m", gguf_path="/m.gguf", kv_cache_type="q4_0")


# --- The other required flags -------------------------------------------


def test_resolved_command_includes_all_required_flags() -> None:
    argv = _topology().resolve_command("coder-30b")
    for flag in (
        "--model",
        "--host",
        "--port",
        "--flash-attn",
        "--ctx-size",
        "--batch-size",
        "--ubatch-size",
        "--n-gpu-layers",
        "--n-cpu-moe",
        "--parallel",
    ):
        assert flag in argv, f"resolved command missing {flag}: {argv}"


def test_n_cpu_moe_value_is_threaded() -> None:
    """--n-cpu-moe (MoE expert offload to RAM) carries the configured N."""
    topology = _topology(defaults=LlamaServerDefaults(n_cpu_moe=31))
    argv = topology.resolve_command("coder-30b")
    idx = argv.index("--n-cpu-moe")
    assert argv[idx + 1] == "31"


def test_model_path_first_after_bin() -> None:
    argv = _topology().resolve_command("coder-30b")
    assert argv[0] == "llama-server"
    m_idx = argv.index("--model")
    assert argv[m_idx + 1] == "/models/coder.gguf"


def test_flash_attn_can_be_disabled() -> None:
    topology = _topology(defaults=LlamaServerDefaults(flash_attn=False))
    argv = topology.resolve_command("coder-30b")
    assert "--flash-attn" not in argv
    # but jinja + kv are STILL present (they're not optional)
    assert "--jinja" in argv
    assert "q8_0" in argv


def test_flash_attn_emits_on_value() -> None:
    """llama.cpp requires ``--flash-attn <on|off|auto>``; a bare flag is
    rejected at launch ("expected value for argument") -- substrate-confirmed
    on OMR Step 2."""
    argv = _topology().resolve_command("coder-30b")
    idx = argv.index("--flash-attn")
    assert argv[idx + 1] == "on"


def test_reasoning_format_emitted_when_set() -> None:
    """A thinking model sets --reasoning-format deepseek."""
    argv = _topology().resolve_command("general-35b")
    idx = argv.index("--reasoning-format")
    assert argv[idx + 1] == "deepseek"


def test_reasoning_format_omitted_by_default() -> None:
    argv = _topology().resolve_command("coder-30b")
    assert "--reasoning-format" not in argv


def test_unknown_model_id_raises() -> None:
    with pytest.raises(TopologyConfigError, match="unknown model_id"):
        _topology().resolve_command("nope")


# --- The ${PORT} macro (HIGH 1 -- swap-config layer) --------------------


def test_standalone_resolve_uses_concrete_port_and_host() -> None:
    """Without port_token (dry-run / direct subprocess) the command carries a
    CONCRETE port and --host."""
    argv = _topology().resolve_command("coder-30b")
    assert argv[argv.index("--port") + 1] == "8080"
    assert "--host" in argv


def test_port_token_substitutes_macro_and_drops_host() -> None:
    """With port_token=${PORT} (the swap-config path) the literal macro is
    threaded into --port and --host is omitted (llama-swap binds the backend)."""
    argv = _topology().resolve_command("coder-30b", port_token="${PORT}")
    assert argv[argv.index("--port") + 1] == "${PORT}"
    assert "--host" not in argv
    # The tool-call invariants survive regardless of the port path.
    assert "--jinja" in argv
    assert "q8_0" in argv


def test_resolve_command_str_does_not_quote_port_macro() -> None:
    """shlex.quote must NOT wrap ${PORT} (that would break the macro), but
    DOES escape a gguf_path with spaces."""
    models = {"sp": ModelSpec(model_id="sp", gguf_path="/models/has space.gguf")}
    topology = RuntimeTopology(
        defaults=LlamaServerDefaults(),
        models=models,
        role_models={"coder": "sp"},
    )
    s = topology.resolve_command_str("sp", port_token="${PORT}")
    assert "--port ${PORT}" in s  # macro survives unquoted
    assert "'/models/has space.gguf'" in s  # spaces are quoted


# --- Positive-int validation (cheap hardening) --------------------------


@pytest.mark.parametrize("field", ["port", "ctx_size", "batch_size", "ubatch_size", "parallel"])
def test_nonpositive_default_int_rejected(field: str) -> None:
    with pytest.raises(TopologyConfigError, match="must be a positive integer"):
        LlamaServerDefaults(**{field: 0})


def test_nonpositive_n_cpu_moe_rejected() -> None:
    with pytest.raises(TopologyConfigError, match="must be a positive integer"):
        LlamaServerDefaults(n_cpu_moe=-1)


def test_negative_n_gpu_layers_allowed() -> None:
    """n_gpu_layers = -1 ('offload as many as fit') is a valid llama.cpp idiom."""
    eff = LlamaServerDefaults(n_gpu_layers=-1)
    assert eff.n_gpu_layers == -1


def test_nonpositive_model_override_rejected() -> None:
    with pytest.raises(TopologyConfigError, match="must be a positive integer"):
        ModelSpec(model_id="m", gguf_path="/m.gguf", port=0)


# --- Per-model overrides ------------------------------------------------


def test_per_model_override_beats_default() -> None:
    models = {
        "big": ModelSpec(
            model_id="big",
            gguf_path="/big.gguf",
            ctx_size=8192,
            n_cpu_moe=40,
            port=8090,
        ),
    }
    topology = RuntimeTopology(
        defaults=LlamaServerDefaults(ctx_size=16384, n_cpu_moe=24, port=8080),
        models=models,
        role_models={"coder": "big"},
    )
    eff = topology.effective("big")
    assert eff.ctx_size == 8192
    assert eff.n_cpu_moe == 40
    assert eff.port == 8090
    argv = topology.resolve_command("big")
    assert argv[argv.index("--ctx-size") + 1] == "8192"
    assert argv[argv.index("--port") + 1] == "8090"


def test_effective_inherits_when_no_override() -> None:
    topology = _topology(defaults=LlamaServerDefaults(ctx_size=12345))
    assert topology.effective("coder-30b").ctx_size == 12345


# --- Validation ---------------------------------------------------------


def test_ubatch_larger_than_batch_rejected() -> None:
    with pytest.raises(TopologyConfigError, match="ubatch_size"):
        LlamaServerDefaults(batch_size=256, ubatch_size=512)


def test_role_pointing_at_missing_model_rejected() -> None:
    with pytest.raises(TopologyConfigError, match="not in \\[models\\]"):
        RuntimeTopology(
            defaults=LlamaServerDefaults(),
            models={"a": ModelSpec(model_id="a", gguf_path="/a.gguf")},
            role_models={"coder": "missing"},
        )


def test_empty_models_rejected() -> None:
    with pytest.raises(TopologyConfigError, match="at least one model"):
        RuntimeTopology(
            defaults=LlamaServerDefaults(),
            models={},
            role_models={},
        )


def test_model_spec_requires_gguf_path() -> None:
    with pytest.raises(TopologyConfigError, match="gguf_path"):
        ModelSpec(model_id="x", gguf_path="")


# --- TOML loading -------------------------------------------------------

_MINIMAL_TOML = """
[runtime]
lifecycle_mode = "keep-resident"

[defaults]
kv_cache_type = "q8_0"
n_cpu_moe = 24
ctx_size = 16384

[models.coder-30b]
gguf_path = "/models/coder.gguf"

[models.general-35b]
gguf_path = "/models/general.gguf"
reasoning_format = "deepseek"

[roles.coder]
model_id = "coder-30b"

[roles.triage]
model_id = "general-35b"
"""


def test_parse_topology_str_round_trip() -> None:
    topology = parse_topology_str(_MINIMAL_TOML)
    assert topology.lifecycle_mode == "keep-resident"
    assert set(topology.models) == {"coder-30b", "general-35b"}
    assert topology.role_models["coder"] == "coder-30b"
    argv = topology.resolve_command("coder-30b")
    assert "--jinja" in argv


def test_load_topology_from_file(tmp_path: Path) -> None:
    p = tmp_path / "topology.toml"
    p.write_text(_MINIMAL_TOML, encoding="utf-8")
    topology = load_topology(p)
    assert "--jinja" in topology.resolve_command("general-35b")


def test_load_missing_file_raises() -> None:
    with pytest.raises(TopologyConfigError, match="could not read"):
        load_topology(Path("/no/such/topology.toml"))


def test_malformed_toml_raises() -> None:
    with pytest.raises(TopologyConfigError, match="malformed TOML"):
        parse_topology_str("this is = not [valid")


def test_unknown_defaults_key_rejected() -> None:
    with pytest.raises(TopologyConfigError, match="unknown key 'bogus'"):
        parse_topology_str('[defaults]\nbogus = 1\n[models.a]\ngguf_path="/a.gguf"\n')


def test_unknown_runtime_key_rejected() -> None:
    with pytest.raises(TopologyConfigError, match="unknown key"):
        parse_topology_str('[runtime]\nbogus = 1\n[models.a]\ngguf_path="/a.gguf"\n')


def test_bool_in_int_field_rejected() -> None:
    """flash_attn=true typo'd into n_cpu_moe must NOT become 1."""
    with pytest.raises(TopologyConfigError, match="expected an integer"):
        parse_topology_str('[defaults]\nn_cpu_moe = true\n[models.a]\ngguf_path="/a.gguf"\n')


def test_q4_kv_in_toml_rejected() -> None:
    with pytest.raises(TopologyConfigError, match="unsafe for tool-calling"):
        parse_topology_str('[defaults]\nkv_cache_type = "q4_0"\n[models.a]\ngguf_path="/a.gguf"\n')


def test_models_missing_gguf_in_toml_rejected() -> None:
    with pytest.raises(TopologyConfigError, match="gguf_path"):
        parse_topology_str("[models.a]\nctx_size = 8192\n")


# --- The shipped sample topology validates + resolves -------------------


def test_shipped_topology_loads_and_resolves() -> None:
    """The committed topology.toml must parse and resolve a valid command."""
    topology = load_topology(SHIPPED_TOPOLOGY)
    assert topology.lifecycle_mode in ("keep-resident", "on-demand")
    # Every role points at a known model (validated on construction) and
    # every model resolves a tool-call-safe command.
    for model_id in topology.models:
        argv = topology.resolve_command(model_id)
        assert "--jinja" in argv
        assert "q8_0" in argv
        assert "--n-cpu-moe" in argv
