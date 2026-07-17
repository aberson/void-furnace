"""llama.cpp ``llama-server`` runtime topology: launch-command generator + config.

This module is the *launch wrapper / config generator* of Phase OMR Step 1.
It reads a TOML topology file (shaped like ``harness/vN/models.toml`` so the
v4 harness can carry per-role ``num_ctx`` / ``batch`` the same way) and
resolves a full mainline ``llama-server`` command for any model.

Mandatory / load-bearing flags baked into every resolved command
----------------------------------------------------------------
- ``--jinja`` -- **MANDATORY**. Without it llama-server returns ZERO
  structured ``tool_calls`` (the whole open-coder loop depends on tool
  calls). There is no config switch to disable it; it is always emitted.
- ``--cache-type-k q8_0`` / ``--cache-type-v q8_0`` -- the KV-cache quant.
  ``q8_0`` (NOT ``q4_0``): the llama.cpp docs warn aggressive KV quant
  degrades tool-calling, so we never drop below q8_0. The type is a config
  field (so a future operator could raise it to ``f16``) but its default
  and its floor for tool-use is ``q8_0``.
- ``--flash-attn on`` -- enables Flash Attention (cheaper KV cache). The
  ``on`` value is mandatory in current llama.cpp; a bare flag is rejected.
- ``--n-cpu-moe <N>`` -- MoE expert-offload to system RAM. This is the key
  win over ollama on the 8 GB-VRAM box (ollama does a naive per-layer
  split). The exact ``N`` is empirical and tuned at substrate-install time
  (Step 2); :data:`LlamaServerDefaults.n_cpu_moe` carries a sane default
  with a tuning comment.

Other resolved flags: ``--ctx-size``, ``--batch-size`` / ``--ubatch-size``,
``--n-gpu-layers``, ``--parallel``, ``--port``, ``--host``, ``--model``,
and (optionally, for Qwen3-thinking models) ``--reasoning-format deepseek``.

No subprocess is spawned and no file is downloaded here: this only RESOLVES
the command (a list of argv tokens) and PARSES / VALIDATES config.

Stdlib only (tomllib, dataclasses, pathlib).
"""

from __future__ import annotations

import shlex
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

# --- Constants -----------------------------------------------------------

#: KV-cache quant type baked into every command unless overridden in config.
#: q8_0 (NOT q4_0) -- aggressive KV quant degrades tool-calling per the
#: llama.cpp docs. This is the tool-use floor; do not lower it.
DEFAULT_KV_CACHE_TYPE: Final[str] = "q8_0"

#: KV-cache types that are SAFE for structured tool-calling. q4_0 / q4_1 are
#: deliberately excluded -- a config that selects them is rejected at load
#: time (the load-bearing tool-call correctness invariant).
TOOL_SAFE_KV_CACHE_TYPES: Final[frozenset[str]] = frozenset({"f16", "f32", "q8_0", "bf16"})

#: The two lifecycle modes the manager supports, selected via config.
#:   - ``keep-resident`` (default): the model stays loaded between ticks so a
#:     tick never pays the load cost -- keeps ticks under the ~15-min #32
#:     kill window.
#:   - ``on-demand``: models are loaded/unloaded per-role to fit finite
#:     VRAM/RAM (llama-swap's TTL-unload).
LIFECYCLE_MODES: Final[tuple[str, ...]] = ("keep-resident", "on-demand")

DEFAULT_LIFECYCLE_MODE: Final[str] = "keep-resident"

#: Default listen host/port for the runtime endpoint.
DEFAULT_HOST: Final[str] = "127.0.0.1"
DEFAULT_PORT: Final[int] = 8080

#: Default ``llama-server`` binary name (resolved on PATH at run time on the
#: substrate; Step 2 installs the mainline ggml-org CUDA binary).
DEFAULT_LLAMA_SERVER_BIN: Final[str] = "llama-server"

#: llama-swap's port macro: in a model's ``cmd`` it expands to a free,
#: distinct backend port assigned by llama-swap at spawn time. The swap-config
#: generator passes this as ``port_token`` so the backend never collides with
#: llama-swap's own ``--listen`` port (HIGH 1). Verbatim per llama-swap's
#: documented schema -- Step 2 (substrate install) must confirm this against
#: the installed llama-swap version.
LLAMA_SWAP_PORT_MACRO: Final[str] = "${PORT}"


class TopologyConfigError(RuntimeError):
    """Raised on any structural / validation problem in a topology TOML.

    Subclasses :class:`RuntimeError` to match the ``ModelsConfigError`` /
    ``GitError`` precedent in the factory.
    """


# --- Dataclasses ---------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LlamaServerDefaults:
    """Fleet-wide ``llama-server`` runtime defaults.

    Every field is overridable per-model via :class:`ModelSpec`. These are
    the values that make tool-calling work on the 8 GB-VRAM box.
    """

    #: KV-cache quant. ``q8_0`` floor for tool-use (see module docstring).
    kv_cache_type: str = DEFAULT_KV_CACHE_TYPE
    #: MoE expert layers offloaded to system RAM. The KEY win over ollama.
    #: TUNED AT SUBSTRATE-INSTALL TIME (Step 2): the right N for our 8 GB
    #: VRAM + (pre-upgrade) 15.5 GB RAM is empirical -- start here and raise
    #: until VRAM headroom is comfortable without OOMing system RAM.
    n_cpu_moe: int = 24
    #: Context window. 3-bit Qwen3 MoE fits a modest ctx pre-RAM-upgrade.
    ctx_size: int = 16384
    #: Logical batch size (prompt-eval throughput).
    batch_size: int = 2048
    #: Physical micro-batch size (must be <= batch_size).
    ubatch_size: int = 512
    #: GPU offload layers. ``-1`` = offload as many as fit (llama.cpp idiom).
    n_gpu_layers: int = -1
    #: Concurrent request slots. 1 keeps a single tick deterministic.
    parallel: int = 1
    #: Enable Flash Attention.
    flash_attn: bool = True
    #: ``--reasoning-format``: ``deepseek`` for Qwen3-thinking models, or
    #: ``None`` to omit the flag. Configurable per the plan.
    reasoning_format: str | None = None
    #: Listen host / port (the OpenAI-compatible endpoint).
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    #: The ``llama-server`` binary to invoke.
    llama_server_bin: str = DEFAULT_LLAMA_SERVER_BIN

    def __post_init__(self) -> None:
        _validate_kv_cache_type(self.kv_cache_type, where="defaults")
        # Positive-int floor: a 0/negative here fails opaquely at launch.
        # n_gpu_layers is exempt (-1 = "offload as many as fit").
        _validate_positive_int(self.port, where="defaults.port")
        _validate_positive_int(self.ctx_size, where="defaults.ctx_size")
        _validate_positive_int(self.batch_size, where="defaults.batch_size")
        _validate_positive_int(self.ubatch_size, where="defaults.ubatch_size")
        _validate_positive_int(self.parallel, where="defaults.parallel")
        _validate_positive_int(self.n_cpu_moe, where="defaults.n_cpu_moe")
        if self.ubatch_size > self.batch_size:
            raise TopologyConfigError(
                f"defaults: ubatch_size ({self.ubatch_size}) must be <= "
                f"batch_size ({self.batch_size})"
            )


@dataclass(frozen=True, slots=True)
class ModelSpec:
    """A single model the runtime can serve: ``model_id`` -> GGUF + overrides.

    ``gguf_path`` is the on-substrate path to the GGUF file (Step 2 pulls
    them; this step only records where they will live). Any
    :class:`LlamaServerDefaults` field set here overrides the fleet default
    for THIS model only -- e.g. a thinking model sets
    ``reasoning_format="deepseek"`` and a bigger model sets a smaller
    ``ctx_size``.
    """

    model_id: str
    gguf_path: str
    # Per-model overrides (None => inherit the fleet default).
    kv_cache_type: str | None = None
    n_cpu_moe: int | None = None
    ctx_size: int | None = None
    batch_size: int | None = None
    ubatch_size: int | None = None
    n_gpu_layers: int | None = None
    parallel: int | None = None
    flash_attn: bool | None = None
    reasoning_format: str | None = None
    port: int | None = None

    def __post_init__(self) -> None:
        if not self.model_id:
            raise TopologyConfigError("model spec missing required 'model_id'")
        if not self.gguf_path:
            raise TopologyConfigError(f"model {self.model_id!r} missing required 'gguf_path'")
        if self.kv_cache_type is not None:
            _validate_kv_cache_type(self.kv_cache_type, where=f"model {self.model_id!r}")
        # Per-model overrides are validated only when set (None => inherit the
        # already-validated default). n_gpu_layers is exempt (-1 is valid).
        where = f"model {self.model_id!r}"
        int_fields = ("port", "ctx_size", "batch_size", "ubatch_size", "parallel", "n_cpu_moe")
        for field_name in int_fields:
            value = getattr(self, field_name)
            if value is not None:
                _validate_positive_int(value, where=f"{where}.{field_name}")


@dataclass(frozen=True, slots=True)
class RuntimeTopology:
    """The full runtime: defaults + models + per-role assignments + mode.

    This is what the config generator and the status reader consume.
    ``role_models`` maps a void_furnace role name (triage, coder, ...) to a
    ``model_id`` present in ``models`` -- mirroring ``models.toml`` so the
    v4 harness and this runtime config stay shape-aligned.
    """

    defaults: LlamaServerDefaults
    models: Mapping[str, ModelSpec]
    role_models: Mapping[str, str]
    lifecycle_mode: str = DEFAULT_LIFECYCLE_MODE
    #: TTL (seconds) before an idle model is unloaded in on-demand mode.
    #: Ignored in keep-resident mode. llama-swap's ``ttl``.
    idle_unload_seconds: int = 600

    def __post_init__(self) -> None:
        if self.lifecycle_mode not in LIFECYCLE_MODES:
            raise TopologyConfigError(
                f"unknown lifecycle_mode {self.lifecycle_mode!r}; "
                f"known modes: {', '.join(LIFECYCLE_MODES)}"
            )
        if not self.models:
            raise TopologyConfigError("topology has no [models]; at least one model required")
        for role, mid in self.role_models.items():
            if mid not in self.models:
                raise TopologyConfigError(
                    f"role {role!r} points at model_id {mid!r} which is not in [models] "
                    f"(known: {', '.join(sorted(self.models))})"
                )

    # -- command resolution ---------------------------------------------

    def effective(self, model_id: str) -> LlamaServerDefaults:
        """Return the effective per-model settings (defaults + overrides).

        Raises :class:`TopologyConfigError` if ``model_id`` is unknown.
        """
        spec = self._spec(model_id)
        d = self.defaults
        return LlamaServerDefaults(
            kv_cache_type=spec.kv_cache_type or d.kv_cache_type,
            n_cpu_moe=spec.n_cpu_moe if spec.n_cpu_moe is not None else d.n_cpu_moe,
            ctx_size=spec.ctx_size if spec.ctx_size is not None else d.ctx_size,
            batch_size=spec.batch_size if spec.batch_size is not None else d.batch_size,
            ubatch_size=spec.ubatch_size if spec.ubatch_size is not None else d.ubatch_size,
            n_gpu_layers=spec.n_gpu_layers if spec.n_gpu_layers is not None else d.n_gpu_layers,
            parallel=spec.parallel if spec.parallel is not None else d.parallel,
            flash_attn=spec.flash_attn if spec.flash_attn is not None else d.flash_attn,
            reasoning_format=(
                spec.reasoning_format if spec.reasoning_format is not None else d.reasoning_format
            ),
            host=d.host,
            port=spec.port if spec.port is not None else d.port,
            llama_server_bin=d.llama_server_bin,
        )

    def resolve_command(self, model_id: str, *, port_token: str | None = None) -> list[str]:
        """Resolve the full ``llama-server`` argv for ``model_id``.

        Returns a list of argv tokens (never a shell string) so the caller
        can pass it to ``subprocess`` without shell quoting, or join it for
        display. The result ALWAYS contains ``--jinja`` and the q8_0-class
        KV-cache flags -- the load-bearing tool-call correctness invariant.

        ``port_token`` lets a caller substitute the literal ``--port`` value.
        It is ``None`` for the standalone dry-run / direct-subprocess path
        (which wants the CONCRETE effective port, e.g. 8080). The llama-swap
        config generator passes ``"${PORT}"`` so llama-swap assigns a free,
        distinct backend port per model at spawn time (HIGH 1: the static
        8080 inherited by the default-port model collided with llama-swap's
        OWN ``--listen 127.0.0.1:8080``). When ``port_token`` is set, the
        ``--host`` flag is also dropped so llama-swap controls the bind
        address for that backend.

        Raises :class:`TopologyConfigError` if ``model_id`` is unknown.
        """
        spec = self._spec(model_id)
        eff = self.effective(model_id)
        # Standalone path: concrete host + port. llama-swap path: omit --host
        # (llama-swap binds the backend) and use the ${PORT} token for --port.
        host_args = [] if port_token is not None else ["--host", eff.host]
        port_value = port_token if port_token is not None else str(eff.port)
        argv: list[str] = [
            eff.llama_server_bin,
            "--model",
            spec.gguf_path,
            *host_args,
            "--port",
            port_value,
            # MANDATORY: structured tool_calls require --jinja.
            "--jinja",
            # KV-cache quant (q8_0 floor for tool-use).
            "--cache-type-k",
            eff.kv_cache_type,
            "--cache-type-v",
            eff.kv_cache_type,
            "--ctx-size",
            str(eff.ctx_size),
            "--batch-size",
            str(eff.batch_size),
            "--ubatch-size",
            str(eff.ubatch_size),
            "--n-gpu-layers",
            str(eff.n_gpu_layers),
            # MoE expert-offload to system RAM (the key win over ollama).
            "--n-cpu-moe",
            str(eff.n_cpu_moe),
            "--parallel",
            str(eff.parallel),
        ]
        if eff.flash_attn:
            # llama.cpp requires a value: ``-fa/--flash-attn [on|off|auto]``.
            # A bare ``--flash-attn`` is rejected at launch ("expected value
            # for argument") -- substrate-confirmed on OMR Step 2.
            argv += ["--flash-attn", "on"]
        if eff.reasoning_format is not None:
            argv += ["--reasoning-format", eff.reasoning_format]
        return argv

    def resolve_command_str(self, model_id: str, *, port_token: str | None = None) -> str:
        """``resolve_command`` joined into a copy-pasteable shell string.

        Each token is ``shlex.quote``-escaped so a ``gguf_path`` containing
        spaces does not word-split llama-swap's ``cmd`` (or a pasted shell
        command). The ``${PORT}`` macro is exempt from quoting -- it must
        survive verbatim for llama-swap to substitute it (``shlex.quote``
        would wrap it in single quotes, defeating the macro).

        ``port_token`` is forwarded to :meth:`resolve_command` (see there).
        """
        tokens = self.resolve_command(model_id, port_token=port_token)
        return " ".join(_quote_token(t) for t in tokens)

    def _spec(self, model_id: str) -> ModelSpec:
        try:
            return self.models[model_id]
        except KeyError:
            raise TopologyConfigError(
                f"unknown model_id {model_id!r}; known: {', '.join(sorted(self.models))}"
            ) from None


# --- Validation helpers --------------------------------------------------


def _quote_token(token: str) -> str:
    """``shlex.quote`` a command token, exempting the ``${PORT}`` macro.

    The macro must reach llama-swap unquoted so it substitutes a real port;
    ``shlex.quote`` would wrap it in single quotes (``'${PORT}'``) and break
    the substitution. Every other token IS quoted so a path with spaces does
    not word-split the ``cmd``.
    """
    if token == LLAMA_SWAP_PORT_MACRO:
        return token
    return shlex.quote(token)


def _validate_positive_int(value: int, *, where: str) -> None:
    """Reject a non-positive int config field at load time, not at launch.

    Port, ctx-size, batch-size, ubatch-size, parallel, and n-cpu-moe must all
    be > 0 for ``llama-server`` to start; a ``0`` or negative value here fails
    opaquely at spawn time. ``n_gpu_layers`` is exempt (``-1`` = "offload as
    many as fit" is a valid llama.cpp idiom).
    """
    if value <= 0:
        raise TopologyConfigError(f"{where}: must be a positive integer, got {value}")


def _validate_kv_cache_type(value: str, *, where: str) -> None:
    if value not in TOOL_SAFE_KV_CACHE_TYPES:
        raise TopologyConfigError(
            f"{where}: kv_cache_type {value!r} is unsafe for tool-calling; "
            f"use one of {', '.join(sorted(TOOL_SAFE_KV_CACHE_TYPES))} "
            f"(q4_* aggressive KV quant degrades structured tool_calls)"
        )


# --- TOML loading --------------------------------------------------------

# Keys that LlamaServerDefaults accepts from a [defaults] table.
_DEFAULTS_INT_KEYS: Final[tuple[str, ...]] = (
    "n_cpu_moe",
    "ctx_size",
    "batch_size",
    "ubatch_size",
    "n_gpu_layers",
    "parallel",
    "port",
)
_DEFAULTS_STR_KEYS: Final[tuple[str, ...]] = (
    "kv_cache_type",
    "host",
    "llama_server_bin",
    "reasoning_format",
)
_DEFAULTS_BOOL_KEYS: Final[tuple[str, ...]] = ("flash_attn",)

_MODEL_INT_KEYS: Final[tuple[str, ...]] = (
    "n_cpu_moe",
    "ctx_size",
    "batch_size",
    "ubatch_size",
    "n_gpu_layers",
    "parallel",
    "port",
)
_MODEL_STR_KEYS: Final[tuple[str, ...]] = ("kv_cache_type", "reasoning_format")
_MODEL_BOOL_KEYS: Final[tuple[str, ...]] = ("flash_attn",)


def _require_table(value: Any, where: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise TopologyConfigError(f"{where}: expected a table, got {type(value).__name__}")
    return value


def _coerce_int(value: Any, where: str) -> int:
    # bool is a subclass of int -- reject it so `flash_attn=true` typo'd into
    # an int field fails loudly instead of becoming 1.
    if isinstance(value, bool) or not isinstance(value, int):
        raise TopologyConfigError(f"{where}: expected an integer, got {type(value).__name__}")
    return value


def _coerce_str(value: Any, where: str) -> str:
    if not isinstance(value, str):
        raise TopologyConfigError(f"{where}: expected a string, got {type(value).__name__}")
    return value


def _coerce_bool(value: Any, where: str) -> bool:
    if not isinstance(value, bool):
        raise TopologyConfigError(f"{where}: expected a boolean, got {type(value).__name__}")
    return value


def _build_defaults(table: Mapping[str, Any]) -> LlamaServerDefaults:
    kwargs: dict[str, Any] = {}
    known = set(_DEFAULTS_INT_KEYS) | set(_DEFAULTS_STR_KEYS) | set(_DEFAULTS_BOOL_KEYS)
    for key in table:
        if key not in known:
            raise TopologyConfigError(
                f"[defaults]: unknown key {key!r}; known: {', '.join(sorted(known))}"
            )
    for key in _DEFAULTS_INT_KEYS:
        if key in table:
            kwargs[key] = _coerce_int(table[key], f"[defaults].{key}")
    for key in _DEFAULTS_STR_KEYS:
        if key in table:
            kwargs[key] = _coerce_str(table[key], f"[defaults].{key}")
    for key in _DEFAULTS_BOOL_KEYS:
        if key in table:
            kwargs[key] = _coerce_bool(table[key], f"[defaults].{key}")
    return LlamaServerDefaults(**kwargs)


def _build_model(model_id: str, table: Mapping[str, Any]) -> ModelSpec:
    where = f"[models.{model_id}]"
    gguf_path = table.get("gguf_path")
    if not isinstance(gguf_path, str) or not gguf_path:
        raise TopologyConfigError(f"{where}: missing required string field 'gguf_path'")
    kwargs: dict[str, Any] = {"model_id": model_id, "gguf_path": gguf_path}
    known = {"gguf_path"} | set(_MODEL_INT_KEYS) | set(_MODEL_STR_KEYS) | set(_MODEL_BOOL_KEYS)
    for key in table:
        if key not in known:
            raise TopologyConfigError(
                f"{where}: unknown key {key!r}; known: {', '.join(sorted(known))}"
            )
    for key in _MODEL_INT_KEYS:
        if key in table:
            kwargs[key] = _coerce_int(table[key], f"{where}.{key}")
    for key in _MODEL_STR_KEYS:
        if key in table:
            kwargs[key] = _coerce_str(table[key], f"{where}.{key}")
    for key in _MODEL_BOOL_KEYS:
        if key in table:
            kwargs[key] = _coerce_bool(table[key], f"{where}.{key}")
    return ModelSpec(**kwargs)


def _parse_topology_doc(doc: Mapping[str, Any]) -> RuntimeTopology:
    runtime = _require_table(doc.get("runtime", {}), "[runtime]")
    lifecycle_mode = runtime.get("lifecycle_mode", DEFAULT_LIFECYCLE_MODE)
    lifecycle_mode = _coerce_str(lifecycle_mode, "[runtime].lifecycle_mode")
    idle_unload = runtime.get("idle_unload_seconds", 600)
    idle_unload = _coerce_int(idle_unload, "[runtime].idle_unload_seconds")
    for key in runtime:
        if key not in {"lifecycle_mode", "idle_unload_seconds"}:
            raise TopologyConfigError(
                f"[runtime]: unknown key {key!r}; known: idle_unload_seconds, lifecycle_mode"
            )

    defaults = _build_defaults(_require_table(doc.get("defaults", {}), "[defaults]"))

    models_table = _require_table(doc.get("models", {}), "[models]")
    if not models_table:
        raise TopologyConfigError("[models]: at least one model is required")
    models: dict[str, ModelSpec] = {}
    for model_id, raw in models_table.items():
        models[model_id] = _build_model(model_id, _require_table(raw, f"[models.{model_id}]"))

    roles_table = _require_table(doc.get("roles", {}), "[roles]")
    role_models: dict[str, str] = {}
    for role, raw in roles_table.items():
        block = _require_table(raw, f"[roles.{role}]")
        mid = block.get("model_id")
        if not isinstance(mid, str) or not mid:
            raise TopologyConfigError(f"[roles.{role}]: missing required string field 'model_id'")
        role_models[role] = mid

    return RuntimeTopology(
        defaults=defaults,
        models=models,
        role_models=role_models,
        lifecycle_mode=lifecycle_mode,
        idle_unload_seconds=idle_unload,
    )


def parse_topology_str(text: str) -> RuntimeTopology:
    """Parse + validate a topology TOML held as a string.

    Raises :class:`TopologyConfigError` on any structural problem.
    """
    try:
        doc = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise TopologyConfigError(f"malformed TOML: {exc}") from exc
    return _parse_topology_doc(doc)


def load_topology(path: Path) -> RuntimeTopology:
    """Load + validate a topology TOML file.

    Raises :class:`TopologyConfigError` on read failure or any structural
    problem (so a malformed config fails loudly at load time rather than
    mid-run).
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise TopologyConfigError(f"could not read {path}: {exc}") from exc
    try:
        return parse_topology_str(text)
    except TopologyConfigError as exc:
        raise TopologyConfigError(f"{path}: {exc}") from exc


__all__ = [
    "DEFAULT_HOST",
    "DEFAULT_KV_CACHE_TYPE",
    "DEFAULT_LIFECYCLE_MODE",
    "DEFAULT_LLAMA_SERVER_BIN",
    "DEFAULT_PORT",
    "LIFECYCLE_MODES",
    "LLAMA_SWAP_PORT_MACRO",
    "TOOL_SAFE_KV_CACHE_TYPES",
    "LlamaServerDefaults",
    "ModelSpec",
    "RuntimeTopology",
    "TopologyConfigError",
    "load_topology",
    "parse_topology_str",
]
