"""ModelClient protocol + RoleAssignment dataclass.

This file is the contract every model adapter must satisfy. The Protocol
is ``@runtime_checkable`` so :func:`isinstance` works for tests, but
mypy + Protocol structural typing is the load-bearing constraint --
adding a new provider in a future Phase M step adds a new class that
mypy validates against this Protocol at the call site of
:func:`void_furnace.models.factory.get_client`.

``RoleAssignment`` is a frozen + slots dataclass so it can be cached
across iteration ticks without accidental mutation. ``params`` is
additionally wrapped in :class:`types.MappingProxyType` post-init so a
shared module-level constant (``_TRIAGE_ASSIGNMENT`` etc.) cannot have
its params dict mutated through ``ra.params["foo"] = "bar"``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Final, Protocol, runtime_checkable

from void_furnace.run_dir import RunDir
from void_furnace.types import RoleResult


class Provider(StrEnum):
    """Known model providers.

    Membership check (``provider in Provider``) is the validator used
    by :func:`void_furnace.models.config.load_models_toml`. Adding a new
    provider requires landing the corresponding adapter + factory branch
    in the same change.
    """

    ANTHROPIC_CLI = "anthropic_cli"
    DEEPSEEK = "deepseek"
    OPENROUTER = "openrouter"
    OLLAMA = "ollama"
    OLLAMA_AGENTIC = "ollama_agentic"
    LLAMACPP = "llamacpp"
    LLAMACPP_AGENTIC = "llamacpp_agentic"


# Convenience tuple for "all known provider strings" -- used by config
# validation. Sorted for deterministic error messages.
KNOWN_PROVIDERS: Final[tuple[str, ...]] = tuple(sorted(p.value for p in Provider))


@dataclass(frozen=True, slots=True)
class RoleAssignment:
    """Binds a role (triage, coder, validator, ...) to a provider + model_id.

    ``params`` carries provider-specific tuning knobs (e.g. temperature
    overrides, ollama model name) read from the ``[roles.<role>.params]``
    sub-block of ``models.toml``. Values are restricted to
    ``str | int | float`` so the TOML round-trip is total.

    ``params`` is wrapped in :class:`types.MappingProxyType` in
    ``__post_init__`` so a module-level constant cannot be mutated
    through item assignment (iter-2 M2 hardening). ``frozen=True`` only
    forbids attribute REBINDING; without the proxy wrap a shared
    ``_TRIAGE_ASSIGNMENT.params["foo"] = "bar"`` would silently mutate
    the constant for every subsequent reader.
    """

    provider: str
    model_id: str
    params: Mapping[str, str | int | float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        # frozen=True forbids direct rebinding; use object.__setattr__
        # to install the read-only proxy view. ``dict(self.params)``
        # copies the caller's dict so a later mutation on THEIR reference
        # does not leak through the proxy.
        object.__setattr__(self, "params", MappingProxyType(dict(self.params)))


@runtime_checkable
class ModelClient(Protocol):
    """Protocol every model adapter implements.

    Adapters MUST be stateless w.r.t. the iteration -- the factory
    (:func:`void_furnace.models.factory.get_client`) caches one instance
    per provider for the lifetime of the process.

    The return shape (:class:`void_furnace.types.RoleResult`) is the same
    as today's ``subprocess_runner.run_role`` so downstream cost
    accounting, run-dir persistence, and workflow parsing are unchanged
    at the seam.
    """

    provider: str

    def invoke(
        self,
        role: str,
        prompt: str,
        *,
        assignment: RoleAssignment,
        cwd: Path,
        timeout_s: int,
        run_dir: RunDir | None = None,
        claude_bin: str | None = None,
    ) -> RoleResult:
        """Invoke the model and return a :class:`RoleResult`.

        ``role`` is the canonical role name ("triage", "coder",
        "validator", "validator_primary", "validator_adversarial",
        "retro", "replay"). Adapters use it for logging and run-dir
        artifact naming; they MUST NOT use it to vary prompt content.

        ``assignment`` is the same instance the factory used to build
        the adapter; passed back in so adapters can read ``model_id``
        and ``params`` without holding global state.

        ``claude_bin`` is an Anthropic-CLI-specific knob that adapters
        for non-Anthropic providers MUST accept-and-ignore. It is on the
        Protocol (not on a subclass kwarg) so workflows can thread
        ``Config.claude_bin`` through to whichever adapter is active
        without conditional dispatch -- the alternative (Anthropic-only
        kwarg) silently dies when a future ``deepseek`` adapter is
        registered, since the workflow's call site would TypeError on
        the unknown parameter. Iter-2 H2 fix.
        """
        ...
