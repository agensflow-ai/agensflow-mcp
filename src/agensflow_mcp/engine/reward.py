"""Free-tier reward computation.

    reward = w_q·quality − w_c·cost − w_t·tokens − w_l·latency − Σ ext(inputs)

`quality ∈ [0,1]` is a graded verifier/judge signal, **gated by acceptance**: a dispatch
that did not pass (`success=False`) scores quality 0 regardless of the signal — so you
cannot report a failure and still bank full quality. `cost` is USD, `tokens` is the
output-token (effort) lever; either or both can be weighted per profile. All penalty
inputs are lower-clamped at 0 so a negative cost/token/latency can never inflate the
reward.

**Extension hook.** `Σ ext(inputs)` iterates the list registered via
`agensflow_mcp.extensions.register_reward_extension(...)`. In a free-tier deploy the list
is empty. Overlays may register extensions that add private-tier penalty signals. The
public reward code below never imports the overlay — the hook is the only coupling point.

Weights come from a `RewardWeights` override (per-user/profile utility) or, if None,
global settings.
"""

from __future__ import annotations

from dataclasses import dataclass

# Normalisation caps — keep any single term from dominating.
COST_CAP_USD = 1.0          # a $1 dispatch hits the full cost penalty
TOKEN_CAP = 40_000          # a 40k-output-token dispatch hits the full token penalty
LATENCY_CAP_S = 120.0


@dataclass(frozen=True)
class RewardWeights:
    """Per-profile reward utility. Defaults mirror the global product settings."""

    quality: float = 1.0
    cost: float = 0.3
    token: float = 0.0       # off by default; the experiment profiles opt tokens in
    latency: float = 0.2


@dataclass(frozen=True)
class RewardInputs:
    """Free-tier reward inputs.

    Overlays may pass extensions their own richer inputs (defined in the overlay itself,
    not here). Public code stays free of private-tier vocabulary."""

    success: bool                  # acceptance gate — False ⇒ quality 0 regardless of verifier_signal
    verifier_signal: float         # [0,1] graded quality (judge/verifier); credited only if success
    cost_usd: float = 0.0
    latency_s: float = 0.0
    output_tokens: int = 0         # the --effort lever


def _settings_weights() -> RewardWeights:
    from agensflow_mcp.config import get_settings  # lazy: keeps reward.py importable standalone
    s = get_settings()
    return RewardWeights(
        quality=s.reward_quality_weight,
        cost=s.reward_cost_weight,
        token=s.reward_token_weight,
        latency=s.reward_latency_weight,
    )


def compute_reward(inputs: RewardInputs, weights: RewardWeights | None = None) -> float:
    """reward = w_q·quality − w_c·cost − w_t·tokens − w_l·latency − Σ ext(inputs).

    Quality is the graded verifier/judge signal GATED by acceptance (0 if not `success`).
    All penalty inputs are lower-clamped at 0. `weights` overrides the global settings.
    Registered reward extensions add their own penalties (empty list on free tier).

    >>> w = RewardWeights(quality=1.0, cost=0.0, token=0.0, latency=0.0)
    >>> compute_reward(RewardInputs(success=False, verifier_signal=1.0), w)  # acceptance gates
    0.0
    >>> compute_reward(RewardInputs(success=True, verifier_signal=1.0), w)
    1.0
    >>> # a negative cost cannot inflate the reward (lower-clamped at 0)
    >>> compute_reward(RewardInputs(success=True, verifier_signal=1.0, cost_usd=-5.0),
    ...                 RewardWeights(quality=1.0, cost=0.3, token=0.0, latency=0.0))
    1.0
    >>> # cost penalty at cap
    >>> compute_reward(RewardInputs(success=True, verifier_signal=1.0, cost_usd=1.0),
    ...                 RewardWeights(quality=1.0, cost=0.3, token=0.0, latency=0.0))
    0.7
    """
    from agensflow_mcp.extensions import reward_extensions

    w = weights or _settings_weights()
    q = max(0.0, min(1.0, inputs.verifier_signal)) if inputs.success else 0.0
    cost_term = min(1.0, max(0.0, inputs.cost_usd) / COST_CAP_USD)
    token_term = min(1.0, max(0, inputs.output_tokens) / TOKEN_CAP)
    latency_term = min(1.0, max(0.0, inputs.latency_s) / LATENCY_CAP_S)

    base = (
        w.quality * q
        - w.cost * cost_term
        - w.token * token_term
        - w.latency * latency_term
    )
    for ext in reward_extensions():
        base -= ext(inputs)
    return base
