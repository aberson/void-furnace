"""Provider factory + adapter-instance cache.

:func:`get_client` is the single public entry point. It dispatches on
``assignment.provider`` and returns a cached
:class:`~void_furnace.models.protocol.ModelClient` instance.

Caching is per-provider, not per-assignment: adapters are stateless and
read ``model_id`` / ``params`` from the passed :class:`RoleAssignment`
on every ``invoke()``. A single cache key per provider keeps memory
bounded even with many roles assigned different model_ids on the same
provider.

As of Phase OMR Step 4, ``anthropic_cli``, ``deepseek``, ``openrouter``,
``ollama``, ``ollama_agentic``, ``llamacpp``, and ``llamacpp_agentic`` all
dispatch. Unknown providers raise :class:`NotImplementedError` so the
operator (or upstream config validator) gets an immediate error rather
than a silent typo.
"""

from __future__ import annotations

from typing import Final

from void_furnace.models.anthropic_cli import AnthropicCliAdapter
from void_furnace.models.deepseek import DeepSeekAdapter
from void_furnace.models.llamacpp import LlamaCppAdapter
from void_furnace.models.llamacpp_agentic import LlamaCppAgenticAdapter
from void_furnace.models.ollama import OllamaAdapter
from void_furnace.models.ollama_agentic import OllamaAgenticAdapter
from void_furnace.models.openrouter import OpenRouterAdapter
from void_furnace.models.protocol import ModelClient, RoleAssignment

# Provider-keyed cache. Adapters are stateless; one per provider is
# sufficient and avoids per-invocation construction churn. Intentionally
# NOT Final because :func:`_reset_cache_for_tests` mutates it.
_CACHE: dict[str, ModelClient] = {}


# Map of provider -> step number where support lands. Used in the
# NotImplementedError message so the operator can find the corresponding
# Phase M step without searching the plan. M1 shipped deepseek, M2
# shipped openrouter, and M3 ships ollama -- the map is now empty;
# unknown providers fall through to the unknown-provider branch.
_PROVIDER_STEP: Final[dict[str, str]] = {}


def get_client(assignment: RoleAssignment) -> ModelClient:
    """Return the cached :class:`ModelClient` for ``assignment.provider``.

    Raises :class:`NotImplementedError` for providers whose name is
    unknown. As of M3 every entry in :class:`Provider` has a working
    adapter.
    """
    provider = assignment.provider
    cached = _CACHE.get(provider)
    if cached is not None:
        return cached
    client: ModelClient
    if provider == "anthropic_cli":
        client = AnthropicCliAdapter()
    elif provider == "deepseek":
        # M1: lazy api-key resolution; ctor takes none so the cached
        # adapter can serve every role that maps to deepseek.
        client = DeepSeekAdapter()
    elif provider == "openrouter":
        # M2: lazy api-key resolution; ctor takes none so the cached
        # adapter can serve every role that maps to openrouter (the
        # adapter routes per-call by assignment.model_id).
        client = OpenRouterAdapter()
    elif provider == "ollama":
        # M3: stateless local-runtime wrapper; ctor takes none so the
        # cached adapter can serve every role that maps to ollama (the
        # adapter routes per-call by assignment.model_id, e.g.
        # ``"llama3.1:8b"``).
        client = OllamaAdapter()
    elif provider == "ollama_agentic":
        # Phase OSS Step 9: stateless agentic tool-use loop on a local
        # Ollama model (the open-coder adapter). ctor takes none so the
        # cached adapter serves every role that maps to ollama_agentic;
        # the adapter routes per-call by assignment.model_id (e.g.
        # ``"qwen2.5:7b-instruct-q4_K_M"``).
        client = OllamaAgenticAdapter()
    elif provider == "llamacpp":
        # Phase OMR Step 3: single-shot OpenAI-compatible adapter against a
        # LOCAL llama.cpp ``llama-server`` (credential-free, like ollama).
        # ctor takes none so the cached adapter serves every role that maps
        # to llamacpp; the adapter routes per-call by assignment.model_id
        # and reads host/port/endpoint from assignment.params.
        client = LlamaCppAdapter()
    elif provider == "llamacpp_agentic":
        # Phase OMR Step 4: agentic write_file/run_bash tool-use loop (the
        # open coder) against a LOCAL llama.cpp ``llama-server``'s
        # OpenAI-compatible ``/v1/chat/completions`` endpoint
        # (credential-free, like ollama_agentic). ctor takes none so the
        # cached adapter serves every role that maps to llamacpp_agentic;
        # the adapter routes per-call by assignment.model_id and reads
        # host/port/endpoint + generation knobs from assignment.params.
        client = LlamaCppAgenticAdapter()
    elif provider in _PROVIDER_STEP:
        step = _PROVIDER_STEP[provider]
        raise NotImplementedError(
            f"provider {provider!r} not yet supported -- see Phase M Step {step}"
        )
    else:
        raise NotImplementedError(
            f"unknown provider {provider!r}; known providers: "
            "anthropic_cli, deepseek, openrouter, ollama, ollama_agentic, "
            "llamacpp, llamacpp_agentic"
        )
    _CACHE[provider] = client
    return client


def _reset_cache_for_tests() -> None:
    """Clear the adapter cache. Test-only helper.

    Tests that monkeypatch :class:`AnthropicCliAdapter` construction
    call this to force a fresh instance on the next :func:`get_client`.
    """
    _CACHE.clear()
