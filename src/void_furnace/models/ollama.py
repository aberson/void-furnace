"""OllamaAdapter -- ModelClient for the local Ollama runtime.

Phase M Step M3: productizes the existing
:func:`void_furnace.subprocess_runner.run_role_local` primitive behind
the :class:`~void_furnace.models.protocol.ModelClient` Protocol so the
retro role (and any future role assigned to ``provider="ollama"`` via
``models.toml``) routes through the same factory + invoke surface as
the cloud providers.

Implementation strategy: thin wrapper analogous to
:class:`~void_furnace.models.anthropic_cli.AnthropicCliAdapter`. The
adapter delegates the full subprocess invocation to
:func:`subprocess_runner.run_role_local`; the underlying function
already implements the token-count parse from Ollama's stderr stats
footer + the ``source="ollama-token-count"`` / ``"ollama-unreported"``
tagging that :mod:`void_furnace.cost` keys on to pin
``usd_signal=0.0`` for local-model rows.

KDD-2 holdout principle is unaffected: this adapter is plumbing; it
never reads the critic prompt template.

KDD-11 OAuth-wins is preserved: this adapter reads NO env vars at all.
Ollama runs locally without API credentials. The retro workflow's
emergency override (``VF_OVERRIDE_RETRO_MODEL``) is read at the
workflow layer, not here, mirroring the D7 ``VF_OVERRIDE_<ROLE>_MODEL``
convention.

KDD-13 subprocess discipline is preserved: delegation is to
``subprocess_runner.run_role_local`` which uses
``args=[resolved, "run", model_name], shell=False`` -- no new
subprocess invocation discipline is added here.

Test injection: production calls ``invoke()`` without ``runner_module``
(the kwarg is not on the :class:`ModelClient` Protocol). Tests that
need to stub the subprocess shell-out monkeypatch the module attribute
:data:`_default_runner`
(``monkeypatch.setattr("void_furnace.models.ollama._default_runner",
fake_runner_module)``). Workflows that accept a ``runner=`` kwarg for
backward compat install the same monkeypatch via a context manager
around the ``model_client.invoke`` call (mirror of M0's iter-2 fix in
triage.py / coder.py / validator.py).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from void_furnace import subprocess_runner as _default_subprocess_runner
from void_furnace.models.protocol import RoleAssignment
from void_furnace.run_dir import RunDir
from void_furnace.types import RoleResult

# Module-level binding the adapter calls into. Tests monkeypatch this
# attribute to inject a stub; production reads the real
# :mod:`void_furnace.subprocess_runner`. Kept intentionally NOT-Final
# because monkeypatch must be able to rebind it. Mirror of
# :data:`void_furnace.models.anthropic_cli._default_runner`.
_default_runner = _default_subprocess_runner

# Default Ollama binary name on PATH. Matches the default in
# :func:`subprocess_runner.run_role_local`. ``assignment.params`` may
# override via the ``"model_bin"`` key (str) for tests / unusual setups.
_DEFAULT_MODEL_BIN: str = "ollama"


class OllamaAdapter:
    """ModelClient implementation routing through the local Ollama runtime.

    Stateless w.r.t. the iteration -- one cached instance per process
    (see :func:`void_furnace.models.factory.get_client`). Per-call
    routing reads ``assignment.model_id`` (the Ollama model name, e.g.
    ``"llama3.1:8b"``) and optional ``assignment.params["model_bin"]``
    (the Ollama binary name on PATH; defaults to ``"ollama"``).
    """

    provider: str = "ollama"

    def __init__(self) -> None:
        # Stateless: no constructor-level config. ``params`` may carry
        # per-call overrides (model_bin) honored in :meth:`invoke`.
        pass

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
        """Invoke the local Ollama runtime via :func:`subprocess_runner.run_role_local`.

        ``assignment.model_id`` is passed as ``model_name``; the
        underlying function uses it as the ``ollama run <model>`` arg.

        ``assignment.params["model_bin"]`` (optional, str) overrides
        the default Ollama binary name (``"ollama"``) on PATH. The
        only param this adapter honors today; other keys are accepted
        and silently ignored so future tuning knobs (temperature, etc.)
        can be added in :data:`assignment.params` without churning the
        Protocol.

        ``claude_bin`` is an Anthropic-CLI-specific knob that this
        adapter accepts-and-ignores per the :class:`ModelClient`
        Protocol contract -- workflows thread ``Config.claude_bin``
        through to whichever adapter is active without conditional
        dispatch; non-Anthropic adapters must tolerate the kwarg.

        Production calls ``invoke()`` WITHOUT ``runner_module=`` (the
        kwarg is not on the Protocol). Tests monkeypatch
        :data:`_default_runner` at module level instead.

        Propagates :class:`subprocess_runner.LocalModelUnavailable`
        unchanged so the retro workflow can catch it and write the
        fallback ``retro_skipped.md`` artifact.
        """
        # claude_bin is Anthropic-specific; explicit ignore for grep
        # discovery + Protocol-tolerance regression check.
        _ = claude_bin  # noqa: F841
        # Optional param: override the Ollama binary name (default
        # "ollama"). Coerce to str so a malformed TOML int doesn't
        # silently propagate; non-str values fall back to the default.
        model_bin_raw = assignment.params.get("model_bin", _DEFAULT_MODEL_BIN)
        model_bin = model_bin_raw if isinstance(model_bin_raw, str) else _DEFAULT_MODEL_BIN
        run_role_local: Any = _default_runner.run_role_local
        result: RoleResult = run_role_local(
            role,
            prompt,
            model_bin=model_bin,
            model_name=assignment.model_id,
            cwd=cwd,
            timeout_s=timeout_s,
            run_dir=run_dir,
        )
        return result
