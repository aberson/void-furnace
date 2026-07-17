"""Tests for ``scripts.llama_server.status`` (Phase OMR Step 1).

Covers the UI-callable status reader: combines llama-server ``/props``
(live ctx/batch/resident-model) with the manager's config (lifecycle mode
+ n-cpu-moe + KV type), and degrades gracefully to None-ish fields when the
server is down. Uses the ``_fetch`` test seam — no real HTTP.
"""

from __future__ import annotations

from typing import Any

from scripts.llama_server.config import LlamaServerDefaults, ModelSpec, RuntimeTopology
from scripts.llama_server.status import RuntimeStatus, read_status


def _topology(lifecycle_mode: str = "keep-resident") -> RuntimeTopology:
    return RuntimeTopology(
        defaults=LlamaServerDefaults(
            n_cpu_moe=24, kv_cache_type="q8_0", host="127.0.0.1", port=8080
        ),
        models={
            "coder-30b": ModelSpec(
                model_id="coder-30b", gguf_path="/models/coder.gguf", n_cpu_moe=31
            ),
        },
        role_models={"coder": "coder-30b"},
        lifecycle_mode=lifecycle_mode,
    )


def _fetch_returning(props: dict[str, Any] | None) -> Any:
    """A fake _fetch that records the url it was called with and returns props."""

    def fake(url: str, *, timeout_s: float) -> dict[str, Any] | None:
        fake.url = url  # type: ignore[attr-defined]
        return props

    return fake


# --- Server down: graceful degradation ----------------------------------


def test_server_down_returns_config_fields_no_crash() -> None:
    status = read_status(_topology(), _fetch=_fetch_returning(None))
    assert isinstance(status, RuntimeStatus)
    assert status.server_up is False
    # Live fields are None.
    assert status.resident_model is None
    assert status.ctx_size is None
    assert status.batch_size is None
    # Config-derived fields are still present.
    assert status.lifecycle_mode == "keep-resident"
    assert status.n_cpu_moe == 24
    assert status.kv_cache_type == "q8_0"
    assert status.endpoint == "http://127.0.0.1:8080"


def test_lifecycle_mode_reflected_from_config() -> None:
    status = read_status(_topology("on-demand"), _fetch=_fetch_returning(None))
    assert status.lifecycle_mode == "on-demand"


# --- Server up: /props parsing ------------------------------------------


def test_server_up_extracts_top_level_props() -> None:
    props = {
        "model": "coder-30b",
        "n_ctx": 16384,
        "n_batch": 2048,
        "n_ubatch": 512,
        "n_gpu_layers": 99,
    }
    status = read_status(_topology(), _fetch=_fetch_returning(props))
    assert status.server_up is True
    assert status.resident_model == "coder-30b"
    assert status.ctx_size == 16384
    assert status.batch_size == 2048
    assert status.ubatch_size == 512
    assert status.n_gpu_layers == 99


def test_server_up_extracts_nested_generation_settings() -> None:
    """Recent llama-server nests ctx/batch under default_generation_settings."""
    props = {
        "model_path": "/models/Qwen3-Coder-30B.gguf",
        "default_generation_settings": {"n_ctx": 8192, "n_batch": 1024},
    }
    status = read_status(_topology(), _fetch=_fetch_returning(props))
    assert status.ctx_size == 8192
    assert status.batch_size == 1024
    # model_path basename becomes the resident-model display name.
    assert status.resident_model == "Qwen3-Coder-30B.gguf"


def test_resident_known_model_uses_its_effective_config() -> None:
    """When /props names a model with overrides, report THAT model's knobs."""
    props = {"model": "coder-30b", "n_ctx": 16384}
    status = read_status(_topology(), _fetch=_fetch_returning(props))
    # coder-30b overrode n_cpu_moe to 31.
    assert status.n_cpu_moe == 31


def test_unknown_resident_model_falls_back_to_defaults() -> None:
    props = {"model": "some-other-model", "n_ctx": 4096}
    status = read_status(_topology(), _fetch=_fetch_returning(props))
    assert status.resident_model == "some-other-model"
    # Falls back to fleet default n_cpu_moe (24), not coder-30b's 31.
    assert status.n_cpu_moe == 24


def test_props_url_targets_props_not_metrics() -> None:
    """Must hit /props, NEVER /metrics (which resets the idle-unload timer)."""
    fetch = _fetch_returning({"model": "coder-30b"})
    read_status(_topology(), _fetch=fetch)
    assert fetch.url == "http://127.0.0.1:8080/props"  # type: ignore[attr-defined]
    assert "/metrics" not in fetch.url  # type: ignore[attr-defined]


def test_missing_int_fields_degrade_to_none() -> None:
    """A /props that omits ctx/batch yields None, not a crash."""
    status = read_status(_topology(), _fetch=_fetch_returning({"model": "coder-30b"}))
    assert status.server_up is True
    assert status.ctx_size is None
    assert status.batch_size is None


def test_bool_value_in_int_field_ignored() -> None:
    """A bool where an int is expected must not be mis-read as 1/0."""
    props = {"model": "coder-30b", "n_ctx": True}
    status = read_status(_topology(), _fetch=_fetch_returning(props))
    assert status.ctx_size is None


def test_sampled_at_is_iso_timestamp() -> None:
    status = read_status(_topology(), _fetch=_fetch_returning(None))
    # ISO 8601 with timezone -> contains 'T' and a UTC offset / Z.
    assert "T" in status.sampled_at
    assert status.sampled_at.endswith("+00:00")
