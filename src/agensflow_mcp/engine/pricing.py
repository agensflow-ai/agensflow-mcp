"""Anthropic cache-aware token pricing.

Per the Claude Code transcripts, every assistant turn carries:
    input_tokens
    output_tokens
    cache_creation_input_tokens   (priced at 1.25x input)
    cache_read_input_tokens       (priced at 0.10x input)

Cost is reported in micro-USD (integer × 1e6 of dollars) to avoid float
drift in the DB.

Day 1: a small built-in table for the haiku/sonnet/opus tiers. Day 2
externalises this to config/pricing.yaml so updates don't require a
code release.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ModelPricing:
    """Per-million-token prices in USD."""

    input_per_mtok: float
    output_per_mtok: float
    cache_creation_multiplier: float = 1.25
    cache_read_multiplier: float = 0.10


# Defaults sourced from publicly published Anthropic pricing tables.
# Edit / extend at runtime by overriding the loader.
_DEFAULT_PRICING: dict[str, ModelPricing] = {
    # Claude 4.5 / 4.6 family (current at time of writing).
    "claude-haiku-4-5": ModelPricing(input_per_mtok=1.00, output_per_mtok=5.00),
    "claude-sonnet-4-6": ModelPricing(input_per_mtok=3.00, output_per_mtok=15.00),
    "claude-opus-4-6": ModelPricing(input_per_mtok=15.00, output_per_mtok=75.00),
    # Conservative fallback if the model id is unknown.
    "_default": ModelPricing(input_per_mtok=3.00, output_per_mtok=15.00),
}


def lookup_pricing(model_id: str) -> ModelPricing:
    """Best-effort match by prefix. Falls back to _default."""
    # Normalise common id shapes:
    #   claude-haiku-4-5-20251001  ->  claude-haiku-4-5
    #   anthropic/claude-haiku-4.5 ->  claude-haiku-4-5
    normalized = model_id.replace("anthropic/", "").replace(".", "-").lower()
    for key, pricing in _DEFAULT_PRICING.items():
        if key == "_default":
            continue
        if normalized.startswith(key):
            return pricing
    return _DEFAULT_PRICING["_default"]


def cost_usd(
    *,
    model_id: str,
    input_tokens: int,
    output_tokens: int,
    cache_creation_tokens: int = 0,
    cache_read_tokens: int = 0,
) -> float:
    """Return dollar cost for a single turn (or aggregate across many turns)."""
    p = lookup_pricing(model_id)
    base_in = p.input_per_mtok / 1_000_000
    cost = (
        input_tokens * base_in
        + output_tokens * (p.output_per_mtok / 1_000_000)
        + cache_creation_tokens * base_in * p.cache_creation_multiplier
        + cache_read_tokens * base_in * p.cache_read_multiplier
    )
    return cost


def cost_micro_usd(
    *,
    model_id: str,
    input_tokens: int,
    output_tokens: int,
    cache_creation_tokens: int = 0,
    cache_read_tokens: int = 0,
) -> int:
    """Integer micro-USD for DB storage."""
    return int(
        cost_usd(
            model_id=model_id,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_creation_tokens=cache_creation_tokens,
            cache_read_tokens=cache_read_tokens,
        )
        * 1_000_000
    )
