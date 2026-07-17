"""AnthropicCliAdapter -- ModelClient for the pinned ``claude`` CLI.

This is the only adapter shipped in Phase M Step M0; M1/M2/M3 add
DeepSeek, OpenRouter, and Ollama respectively.

Implementation strategy: delegate the full subprocess invocation to
:func:`void_furnace.subprocess_runner.run_role`. The adapter is a thin
shim that:

  1. Resolves the ``claude`` binary path using precedence
     ``invoke(claude_bin=...)`` arg > ``VF_CLAUDE_BIN`` env >
     :data:`_FALLBACK_CLAUDE_BIN`.
  2. Calls ``run_role(role, prompt, cwd, timeout_s, claude_bin, run_dir)``.
  3. Returns the :class:`RoleResult` unchanged.

The adapter does NOT pass ``--model`` to the claude CLI: per plan §6
Note, the pinned subscription-OAuth CLI does not expose a non-default
model selector. M0 preserves today's behavior (whatever Sonnet-class
model the pinned CLI defaults to).

KDD-11 OAuth-wins (re-scoped to dev/test by Phase OSS): this adapter
does NOT read ``ANTHROPIC_API_KEY``. The token comes from
``CLAUDE_CODE_OAUTH_TOKEN`` via the systemd EnvironmentFile loaded by
``subprocess_runner`` (behavior unchanged). Per Phase OSS, this OAuth
path is the DEV/TEST bridge -- the autonomous/production target is
open-source models (see ``harness/v2/models.toml``); no paid Anthropic
API key is introduced.

KDD-13: delegation is to ``subprocess_runner.run_role`` which uses
``args=[...], shell=False`` -- no new subprocess invocation discipline
is added here.

Test injection: production calls ``invoke()`` without ``runner_module``
(none accepted post iter-2 -- the kwarg would leak an Anthropic-specific
parameter onto the :class:`ModelClient` Protocol and TypeError future
non-Anthropic adapters). Tests that need to stub the subprocess shell-
out monkeypatch the module attribute :data:`_default_runner`
(``monkeypatch.setattr("void_furnace.models.anthropic_cli._default_runner",
fake_runner_module)``); workflows that accept a ``runner=`` kwarg for
backward compat install the same monkeypatch via a context manager
around the ``model_client.invoke`` call.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Final

from void_furnace import subprocess_runner as _default_subprocess_runner
from void_furnace.models.protocol import RoleAssignment
from void_furnace.run_dir import RunDir
from void_furnace.types import RoleResult

# Same default the systemd unit + Config.from_env use. Read once at
# module import so unit tests that monkeypatch the env see the override.
_DEFAULT_CLAUDE_BIN_ENV: Final[str] = "VF_CLAUDE_BIN"
_FALLBACK_CLAUDE_BIN: Final[str] = "/home/factory/.local/bin/claude"

# Module-level binding the adapter calls into. Tests monkeypatch this
# attribute to inject a stub; production reads the real
# :mod:`void_furnace.subprocess_runner`. Kept intentionally NOT-Final
# because monkeypatch must be able to rebind it.
_default_runner = _default_subprocess_runner


def _resolve_claude_bin() -> str:
    return os.environ.get(_DEFAULT_CLAUDE_BIN_ENV, _FALLBACK_CLAUDE_BIN)


class AnthropicCliAdapter:
    """ModelClient implementation routing through the pinned ``claude`` CLI."""

    provider: str = "anthropic_cli"

    def __init__(self, *, claude_bin: str | None = None) -> None:
        # claude_bin may be None at construction time; resolved lazily
        # in invoke() so VF_CLAUDE_BIN can be set after factory caching.
        self._claude_bin: str | None = claude_bin

    def _resolve_bin(self, override: str | None) -> str:
        """Resolve the claude binary path with the precedence:
        ``override`` (from ``invoke(claude_bin=...)``) >
        ``self._claude_bin`` (from ``__init__``) >
        ``VF_CLAUDE_BIN`` env > :data:`_FALLBACK_CLAUDE_BIN`.

        The per-invoke ``override`` wins so workflows can thread
        ``Config.claude_bin`` through and have it actually take effect
        even after the factory has cached an adapter built with a
        ``None`` claude_bin (iter-2 H2 fix).
        """
        if override is not None:
            return override
        if self._claude_bin is not None:
            return self._claude_bin
        return _resolve_claude_bin()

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
        """Invoke the claude CLI via :func:`subprocess_runner.run_role`.

        ``assignment.model_id`` is currently informational only: the
        pinned CLI does not accept ``--model``. It is plumbed through so
        cost.py can attribute the row to the right provider/model_id
        pair, and so a future M-step that swaps in a different
        Anthropic surface (Bedrock, API) can read it without changing
        callers.

        ``claude_bin`` (when set by the workflow from ``Config.claude_bin``)
        takes precedence over both the constructor's ``claude_bin`` and
        the ``VF_CLAUDE_BIN`` env var; see :meth:`_resolve_bin`. The
        parameter is on the :class:`ModelClient` Protocol so adapters
        for other providers also accept it (and ignore it as non-
        relevant).

        Production calls ``invoke()`` WITHOUT ``runner_module=`` (the
        kwarg was removed in iter-2 to keep the Protocol clean). Tests
        monkeypatch :data:`_default_runner` at module level instead.
        """
        # Provider-specific params are accepted on RoleAssignment but
        # this adapter has none to honor today; ignored.
        _ = assignment.params  # noqa: F841 -- explicit ignore for grep
        run_role: Any = _default_runner.run_role
        result: RoleResult = run_role(
            role,
            prompt,
            cwd=cwd,
            timeout_s=timeout_s,
            claude_bin=self._resolve_bin(claude_bin),
            run_dir=run_dir,
        )
        return result
