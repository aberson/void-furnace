"""Multi-model client layer for void_furnace (Phase M).

Public surface:

- :class:`ModelClient` -- the Protocol every model adapter must satisfy.
- :class:`RoleAssignment` -- frozen dataclass binding a role to a
  provider + model_id (+ optional params).
- :class:`Provider` -- string enum of known providers (anthropic_cli,
  deepseek, openrouter, ollama, ollama_agentic, llamacpp,
  llamacpp_agentic).
- :func:`get_client` -- factory dispatching on ``assignment.provider``.
  As of Phase OMR Step 4, all seven providers (``anthropic_cli``,
  ``deepseek``, ``openrouter``, ``ollama``, ``ollama_agentic``,
  ``llamacpp``, ``llamacpp_agentic``) dispatch to a working adapter.
- :func:`load_models_toml` -- TOML config loader for per-role
  assignment + startup env-var validation.
- :class:`MissingProviderCredential` / :class:`ConfigValidationError` /
  :class:`ModelsConfigError` -- exceptions raised by
  :func:`load_models_toml`.
- :class:`DeepSeekAdapter` / :class:`DeepSeekAuthError` -- the M1
  HTTPS-based adapter for DeepSeek's OpenAI-compatible API + its
  config-error exception.
- :class:`OpenRouterAdapter` / :class:`OpenRouterAuthError` -- the M2
  HTTPS-based adapter for OpenRouter's OpenAI-compatible aggregator API
  (Llama 4, Kimi K2, GLM-4.6, etc.) + its config-error exception.
- :class:`OllamaAdapter` -- the M3 thin wrapper around the existing
  ``subprocess_runner.run_role_local`` local-model primitive (Ollama
  runtime; zero marginal cost via ``source="ollama-*"`` tagging).
- :class:`OllamaAgenticAdapter` -- the Phase OSS Step 9 open-coder
  adapter: drives an agentic write_file + run_bash tool-use loop on a
  local Ollama model via ``/api/chat`` function calling (zero marginal
  cost via ``source="ollama-agentic-*"`` tagging).
- :class:`LlamaCppAdapter` -- the Phase OMR Step 3 single-shot adapter
  for the open-model loop's non-agentic roles: talks to a LOCAL
  llama.cpp ``llama-server`` at its OpenAI-compatible
  ``/v1/chat/completions`` endpoint, credential-free (no API key, like
  ollama; zero marginal cost via ``source="llamacpp"`` tagging).
- :class:`LlamaCppAgenticAdapter` -- the Phase OMR Step 4 open-coder
  adapter: drives the agentic write_file + run_bash tool-use loop on a
  local llama.cpp ``llama-server`` via the OpenAI-compatible
  ``/v1/chat/completions`` endpoint (structured ``tool_calls`` +
  ``usage`` token mapping; threads ``max_tokens``/``num_ctx``/``batch``;
  keeps the text-tool-call recovery). Zero marginal cost via
  ``source="llamacpp-agentic-*"`` tagging.
- :mod:`pricing` -- per-provider USD/Mtoken rate-card lookup.

KDD-2 holdout principle is unaffected: this module is plumbing; the
critic prompt construction in ``validator.py`` is constitutionally
frozen and not relaxed here.

KDD-11 OAuth-wins is preserved: :class:`AnthropicCliAdapter` does NOT
read ``ANTHROPIC_API_KEY`` -- it delegates to ``subprocess_runner.run_role``
which uses the existing ``CLAUDE_CODE_OAUTH_TOKEN`` path. Symmetrically,
:class:`DeepSeekAdapter` reads ONLY ``DEEPSEEK_API_KEY`` and
:class:`OpenRouterAdapter` reads ONLY ``OPENROUTER_API_KEY`` -- never
the Anthropic-side env vars.

KDD-13 subprocess discipline is preserved: the AnthropicCliAdapter
does not invoke subprocess directly; it routes through
``subprocess_runner.run_role`` which uses ``args=[...], shell=False``.
DeepSeekAdapter and OpenRouterAdapter do not spawn subprocesses at all
(HTTPS via stdlib ``urllib.request``). OllamaAdapter routes through
``subprocess_runner.run_role_local`` which uses the same ``args=[...],
shell=False`` discipline. :class:`OllamaAgenticAdapter` and
:class:`LlamaCppAgenticAdapter` are the DOCUMENTED EXCEPTION: their
``run_bash`` tool runs model-emitted shell strings with ``shell=True``
confined to ``cwd`` + a hard timeout -- the same agentic-coder trust
model as the claude-CLI coder. Both share ONE implementation of that
tool (and its process-tree kill + path-confined ``write_file``) in
:mod:`void_furnace.models._agentic_tools` (Phase OMR Step 4 -- single
source of truth for the security-sensitive logic).
"""

from __future__ import annotations

from void_furnace.models import (
    anthropic_cli,
    deepseek,
    llamacpp,
    llamacpp_agentic,
    ollama,
    ollama_agentic,
    openrouter,
    pricing,
)
from void_furnace.models.anthropic_cli import AnthropicCliAdapter
from void_furnace.models.config import (
    ConfigValidationError,
    MissingProviderCredential,
    ModelsConfigError,
    load_models_toml,
)
from void_furnace.models.deepseek import DeepSeekAdapter, DeepSeekAuthError
from void_furnace.models.factory import get_client
from void_furnace.models.llamacpp import LlamaCppAdapter
from void_furnace.models.llamacpp_agentic import LlamaCppAgenticAdapter
from void_furnace.models.ollama import OllamaAdapter
from void_furnace.models.ollama_agentic import OllamaAgenticAdapter
from void_furnace.models.openrouter import OpenRouterAdapter, OpenRouterAuthError
from void_furnace.models.protocol import ModelClient, Provider, RoleAssignment

__all__ = [
    "AnthropicCliAdapter",
    "ConfigValidationError",
    "DeepSeekAdapter",
    "DeepSeekAuthError",
    "LlamaCppAdapter",
    "LlamaCppAgenticAdapter",
    "MissingProviderCredential",
    "ModelClient",
    "ModelsConfigError",
    "OllamaAdapter",
    "OllamaAgenticAdapter",
    "OpenRouterAdapter",
    "OpenRouterAuthError",
    "Provider",
    "RoleAssignment",
    "anthropic_cli",
    "deepseek",
    "get_client",
    "llamacpp",
    "llamacpp_agentic",
    "load_models_toml",
    "ollama",
    "ollama_agentic",
    "openrouter",
    "pricing",
]
