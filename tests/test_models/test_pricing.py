"""Tests for void_furnace.models.pricing.lookup."""

from __future__ import annotations

import logging

import pytest

from void_furnace.models import pricing


@pytest.fixture(autouse=True)
def _reset_warned_unknown() -> None:
    """Clear the module-level dedup set between tests so each test sees
    a fresh "first encounter" for any unknown pair it probes.

    Iter-2 M1: :data:`pricing._warned_unknown` is intentionally process-
    lifetime mutable; without this reset, the second test that probes an
    unknown pair would mis-assert (the warning would be deduped against
    a prior test's entry).
    """
    pricing._warned_unknown.clear()


def test_lookup_anthropic_sonnet() -> None:
    assert pricing.lookup("anthropic_cli", "claude-sonnet-4-6") == (3.0, 15.0)


def test_lookup_deepseek() -> None:
    assert pricing.lookup("deepseek", "deepseek-chat") == (0.14, 0.28)


def test_lookup_ollama_default() -> None:
    """Any ollama model gets the (0.0, 0.0) _default row."""
    assert pricing.lookup("ollama", "llama3.1:8b") == (0.0, 0.0)
    assert pricing.lookup("ollama", "deepseek-r1:7b") == (0.0, 0.0)
    assert pricing.lookup("ollama", "anything") == (0.0, 0.0)


def test_lookup_llamacpp_default() -> None:
    """Phase OMR Step 3: any llamacpp model gets the (0.0, 0.0) _default
    row -- local llama.cpp ``llama-server`` runs are zero-cost, exactly
    like ollama. The short-circuit fires regardless of model_id."""
    assert pricing.lookup("llamacpp", "qwen3-coder-30b") == (0.0, 0.0)
    assert pricing.lookup("llamacpp", "qwen3-35b-vl") == (0.0, 0.0)
    assert pricing.lookup("llamacpp", "anything") == (0.0, 0.0)


def test_lookup_llamacpp_agentic_default() -> None:
    """Phase OMR Step 4: any llamacpp_agentic model gets the (0.0, 0.0)
    _default row -- the local agentic open-coder loop is zero-cost, exactly
    like ollama_agentic / llamacpp. The short-circuit fires regardless of
    model_id."""
    assert pricing.lookup("llamacpp_agentic", "qwen3-coder-30b") == (0.0, 0.0)
    assert pricing.lookup("llamacpp_agentic", "qwen3-35b-vl") == (0.0, 0.0)
    assert pricing.lookup("llamacpp_agentic", "anything") == (0.0, 0.0)


def test_lookup_unknown_model_falls_back_to_sonnet_with_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Unknown (provider, model_id) -> (3.0, 15.0) Sonnet-class fallback
    + WARNING log so journalctl can surface the stale-config event.

    Iter-2 M1: the warning fires ONCE per unique pair per process. The
    second lookup of the SAME pair returns the fallback silently (no
    new log record). A DIFFERENT unknown pair logs again.
    """
    caplog.set_level(logging.WARNING, logger="void_furnace.models.pricing")
    # First encounter: fallback + warning.
    rate = pricing.lookup("anthropic_cli", "claude-future-7-9")
    assert rate == (3.0, 15.0)
    matching = [r for r in caplog.records if "unknown_model" in r.getMessage()]
    assert len(matching) == 1

    # Same pair again: fallback only, no new warning (dedup).
    caplog.clear()
    rate2 = pricing.lookup("anthropic_cli", "claude-future-7-9")
    assert rate2 == (3.0, 15.0)
    assert not any("unknown_model" in r.getMessage() for r in caplog.records)

    # Different unknown pair: warning fires again.
    rate3 = pricing.lookup("anthropic_cli", "claude-different-future")
    assert rate3 == (3.0, 15.0)
    matching3 = [r for r in caplog.records if "unknown_model" in r.getMessage()]
    assert len(matching3) == 1
