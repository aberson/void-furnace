"""Per-provider USD/Mtoken rate-card lookup.

void_furnace runs on subscription OAuth for Anthropic (KDD-11) so the
recorded ``usd_signal`` is synthetic -- a runaway-loop guard, NOT a
billed cost. For the non-Anthropic providers added in Phase M (DeepSeek,
OpenRouter) the figures are real public-list pricing as of the plan
landing; ``ollama`` and ``ollama_agentic`` are pinned at zero because
local-model runs carry no marginal API spend.

When a provider+model_id is not in :data:`PRICING`, :func:`lookup`
returns the Sonnet-class fallback ``(3.0, 15.0)`` and logs a warning
via stdlib ``logging`` so journalctl can surface unknown-model rate
events (operator can then add the row to :data:`PRICING` and ship).

Iter-2 M1: the warning is **deduplicated** per (provider, model_id)
pair -- the first lookup of an unknown pair logs, subsequent lookups
silently return the fallback. Without dedup, the factory tick every
10 min x 3-4 role calls would emit ~24 lines/hour of identical journal
spam under a stale config.
"""

from __future__ import annotations

import logging
from typing import Final

logger = logging.getLogger(__name__)

# (input_usd_per_mtok, output_usd_per_mtok)
PRICING: Final[dict[str, dict[str, tuple[float, float]]]] = {
    # Anthropic (May 2026)
    "anthropic_cli": {
        "claude-sonnet-4-6": (3.0, 15.0),
        "claude-opus-4-7": (15.0, 75.0),
        "claude-haiku-4-5": (0.8, 4.0),
    },
    # DeepSeek (May 2026)
    "deepseek": {"deepseek-chat": (0.14, 0.28)},
    # OpenRouter aggregator (May 2026 list prices)
    "openrouter": {
        "meta-llama/llama-4-maverick": (0.18, 0.60),
        "meta-llama/llama-4-scout": (0.09, 0.30),
        "moonshotai/kimi-k2": (1.00, 3.00),
        "zhipu-ai/glm-4.6": (0.50, 1.50),
    },
    # Local (zero marginal cost)
    "ollama": {"_default": (0.0, 0.0)},
    # Local agentic open-coder loop (Phase OSS Step 9) -- also zero
    # marginal cost. The actual usd_signal pin happens in cost.py via the
    # ``source`` prefix ("ollama-agentic-*" starts with "ollama"); this
    # row is defensive so :func:`lookup` / :func:`price_for` never
    # KeyErrors if ever called with this provider directly.
    "ollama_agentic": {"_default": (0.0, 0.0)},
    # Local llama.cpp ``llama-server`` (Phase OMR Step 3) -- also zero
    # marginal cost, exactly like ollama (local model, no API spend). The
    # actual usd_signal pin happens in cost.py via the ``source`` prefix
    # ("llamacpp" -> local-zero branch); this row is defensive so
    # :func:`lookup` / :func:`price_for` never KeyErrors if ever called
    # with this provider directly.
    "llamacpp": {"_default": (0.0, 0.0)},
    # Local llama.cpp agentic open-coder loop (Phase OMR Step 4) -- also
    # zero marginal cost. The actual usd_signal pin happens in cost.py via
    # the ``source`` prefix ("llamacpp-agentic-*" starts with "llamacpp");
    # this row is defensive so :func:`lookup` / :func:`price_for` never
    # KeyErrors if ever called with this provider directly.
    "llamacpp_agentic": {"_default": (0.0, 0.0)},
}

# Sonnet-class fallback for unknown provider+model_id combinations.
_FALLBACK_RATE: Final[tuple[float, float]] = (3.0, 15.0)

# Deduplication set for the "unknown model" warning -- one log line per
# (provider, model_id) pair per process lifetime. Intentionally mutable
# (NOT Final) because :func:`lookup` mutates it on each first encounter.
_warned_unknown: set[tuple[str, str]] = set()


def lookup(provider: str, model_id: str) -> tuple[float, float]:
    """Return ``(input_usd_per_mtok, output_usd_per_mtok)`` for a
    provider+model_id pair.

    Behavior:
      - ``ollama``, ``ollama_agentic``, ``llamacpp``, and
        ``llamacpp_agentic`` always return ``(0.0, 0.0)`` (the
        ``_default`` row), regardless of ``model_id`` -- local-model runs
        are zero-cost.
      - Known ``(provider, model_id)`` returns its tuple from
        :data:`PRICING`.
      - Unknown ``(provider, model_id)`` returns the Sonnet-class
        fallback ``(3.0, 15.0)`` and logs a warning. Returning a non-
        zero rate on unknowns is deliberate -- the runaway-loop guard
        must NOT be silently disabled by a stale config; surfacing the
        warning lets the operator patch :data:`PRICING` without first
        suffering an unbounded loop.

    Warning dedup (iter-2 M1): the warning fires ONCE per unique
    (provider, model_id) tuple per process lifetime. Subsequent lookups
    of the same unknown pair return the fallback silently.
    """
    if provider == "ollama":
        return PRICING["ollama"]["_default"]
    if provider == "ollama_agentic":
        # Local agentic open-coder loop -- zero marginal cost regardless
        # of model_id (mirror of the ``ollama`` short-circuit above).
        return PRICING["ollama_agentic"]["_default"]
    if provider == "llamacpp":
        # Local llama.cpp ``llama-server`` -- zero marginal cost regardless
        # of model_id (mirror of the ``ollama`` short-circuit above).
        return PRICING["llamacpp"]["_default"]
    if provider == "llamacpp_agentic":
        # Local llama.cpp agentic open-coder loop -- zero marginal cost
        # regardless of model_id (mirror of the ``ollama`` short-circuit).
        return PRICING["llamacpp_agentic"]["_default"]
    provider_table = PRICING.get(provider)
    if provider_table is not None:
        rate = provider_table.get(model_id)
        if rate is not None:
            return rate
    key = (provider, model_id)
    if key not in _warned_unknown:
        _warned_unknown.add(key)
        logger.warning(
            "models.pricing.unknown_model",
            extra={"provider": provider, "model_id": model_id, "fallback": _FALLBACK_RATE},
        )
    return _FALLBACK_RATE
