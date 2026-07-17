"""Tests for void_furnace.models.factory.get_client."""

from __future__ import annotations

import pytest

from void_furnace.models import (
    AnthropicCliAdapter,
    DeepSeekAdapter,
    LlamaCppAdapter,
    LlamaCppAgenticAdapter,
    OllamaAdapter,
    OllamaAgenticAdapter,
    OpenRouterAdapter,
    RoleAssignment,
    get_client,
)
from void_furnace.models.factory import _reset_cache_for_tests


@pytest.fixture(autouse=True)
def _reset_factory_cache() -> None:
    """Iter-2 LOW: autouse fixture replaces the module-level
    ``setup_function`` so each test sees a fresh adapter cache without
    relying on pytest's discovery of unittest-style hooks."""
    _reset_cache_for_tests()


def test_get_client_anthropic_cli() -> None:
    ra = RoleAssignment(provider="anthropic_cli", model_id="claude-sonnet-4-6")
    client = get_client(ra)
    assert isinstance(client, AnthropicCliAdapter)
    assert client.provider == "anthropic_cli"


def test_get_client_same_provider_returns_shared_adapter() -> None:
    """Iter-2 M7: two calls for the same provider but DIFFERENT model_ids
    must both return a working AnthropicCliAdapter. The adapter is
    provider-keyed (stateless w.r.t. model_id), so behavior across the
    two model_ids must be identical and the provider tag stable.

    Replaces the prior ``is``-identity check (which leaked the cache
    implementation detail into the test surface).
    """
    ra1 = RoleAssignment(provider="anthropic_cli", model_id="claude-sonnet-4-6")
    ra2 = RoleAssignment(provider="anthropic_cli", model_id="claude-opus-4-7")
    c1 = get_client(ra1)
    c2 = get_client(ra2)
    assert c1.provider == "anthropic_cli"
    assert c2.provider == "anthropic_cli"
    assert isinstance(c1, AnthropicCliAdapter)
    assert isinstance(c2, AnthropicCliAdapter)


def test_get_client_deepseek() -> None:
    """M1: deepseek now dispatches to :class:`DeepSeekAdapter` (replaces
    the M0 not-yet-implemented assertion).

    The factory caches the adapter; two calls return the same instance,
    matching the AnthropicCliAdapter caching contract.
    """
    ra = RoleAssignment(provider="deepseek", model_id="deepseek-chat")
    client = get_client(ra)
    assert isinstance(client, DeepSeekAdapter)
    assert client.provider == "deepseek"
    # Same-provider re-dispatch returns the cached adapter.
    again = get_client(ra)
    assert again is client


def test_get_client_openrouter() -> None:
    """M2: openrouter now dispatches to :class:`OpenRouterAdapter`
    (replaces the M0 not-yet-implemented assertion).

    The factory caches the adapter; two calls return the same instance
    (matching the AnthropicCliAdapter / DeepSeekAdapter caching
    contract), even when the second call's ``model_id`` differs --
    OpenRouterAdapter is provider-keyed and routes per-call by
    ``assignment.model_id``.
    """
    ra = RoleAssignment(provider="openrouter", model_id="meta-llama/llama-4-scout")
    client = get_client(ra)
    assert isinstance(client, OpenRouterAdapter)
    assert client.provider == "openrouter"
    # Same-provider re-dispatch (different model_id) returns the cached adapter.
    ra2 = RoleAssignment(provider="openrouter", model_id="moonshotai/kimi-k2")
    again = get_client(ra2)
    assert again is client


def test_get_client_ollama() -> None:
    """M3: ollama now dispatches to :class:`OllamaAdapter` (replaces the
    M0/M1/M2 not-yet-implemented assertion).

    The factory caches the adapter; two calls return the same instance,
    matching the AnthropicCliAdapter / DeepSeekAdapter / OpenRouterAdapter
    caching contract. Same-provider re-dispatch on a different model_id
    (e.g. ``llama3.1:8b`` -> ``mistral:7b``) still returns the cached
    adapter -- OllamaAdapter is stateless and routes per-call by
    ``assignment.model_id``.
    """
    ra = RoleAssignment(provider="ollama", model_id="llama3.1:8b")
    client = get_client(ra)
    assert isinstance(client, OllamaAdapter)
    assert client.provider == "ollama"
    # Same-provider re-dispatch (different model_id) returns the cached adapter.
    ra2 = RoleAssignment(provider="ollama", model_id="mistral:7b")
    again = get_client(ra2)
    assert again is client


def test_get_client_ollama_agentic() -> None:
    """Phase OSS Step 9: ollama_agentic dispatches to
    :class:`OllamaAgenticAdapter` (the open-coder agentic loop).

    The factory caches the adapter; two calls return the same instance,
    matching the caching contract of the other providers. Same-provider
    re-dispatch on a different model_id still returns the cached adapter
    -- OllamaAgenticAdapter is stateless and routes per-call by
    ``assignment.model_id``.
    """
    ra = RoleAssignment(provider="ollama_agentic", model_id="qwen2.5:7b-instruct-q4_K_M")
    client = get_client(ra)
    assert isinstance(client, OllamaAgenticAdapter)
    assert client.provider == "ollama_agentic"
    # Same-provider re-dispatch (different model_id) returns the cached adapter.
    ra2 = RoleAssignment(provider="ollama_agentic", model_id="mistral:7b")
    again = get_client(ra2)
    assert again is client


def test_get_client_llamacpp() -> None:
    """Phase OMR Step 3: llamacpp dispatches to :class:`LlamaCppAdapter`
    (the single-shot local llama.cpp adapter).

    Integration through the production entry point ``get_client``. The
    factory caches the adapter; same-provider re-dispatch on a different
    model_id returns the cached instance -- LlamaCppAdapter is stateless
    and routes per-call by ``assignment.model_id`` + ``params`` (host/
    port/endpoint).
    """
    ra = RoleAssignment(provider="llamacpp", model_id="qwen3-coder-30b")
    client = get_client(ra)
    assert isinstance(client, LlamaCppAdapter)
    assert client.provider == "llamacpp"
    # Same-provider re-dispatch (different model_id) returns the cached adapter.
    ra2 = RoleAssignment(provider="llamacpp", model_id="qwen3-35b-vl")
    again = get_client(ra2)
    assert again is client


def test_get_client_llamacpp_agentic() -> None:
    """Phase OMR Step 4: llamacpp_agentic dispatches to
    :class:`LlamaCppAgenticAdapter` (the open-coder agentic loop against
    llama.cpp's OpenAI-compatible endpoint).

    Integration through the production entry point ``get_client``. The
    factory caches the adapter; same-provider re-dispatch on a different
    model_id returns the cached instance -- LlamaCppAgenticAdapter is
    stateless and routes per-call by ``assignment.model_id`` + ``params``.
    """
    ra = RoleAssignment(provider="llamacpp_agentic", model_id="qwen3-coder-30b")
    client = get_client(ra)
    assert isinstance(client, LlamaCppAgenticAdapter)
    assert client.provider == "llamacpp_agentic"
    # Same-provider re-dispatch (different model_id) returns the cached adapter.
    ra2 = RoleAssignment(provider="llamacpp_agentic", model_id="qwen3-35b-vl")
    again = get_client(ra2)
    assert again is client


def test_get_client_unknown_provider() -> None:
    ra = RoleAssignment(provider="azure_openai", model_id="gpt-foo")
    with pytest.raises(NotImplementedError, match="unknown provider"):
        get_client(ra)
