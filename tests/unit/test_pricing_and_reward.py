"""Pricing + free-tier reward regression tests."""

from __future__ import annotations

import pytest

from agensflow_mcp.engine.pricing import cost_micro_usd, cost_usd, lookup_pricing
from agensflow_mcp.engine.reward import RewardInputs, RewardWeights, compute_reward


def test_pricing_lookup_normalises_anthropic_id_shapes() -> None:
    a = lookup_pricing("claude-haiku-4-5-20251001")
    b = lookup_pricing("anthropic/claude-haiku-4.5")
    assert a == b


def test_pricing_falls_back_to_default() -> None:
    p = lookup_pricing("some-unknown-model")
    assert p == lookup_pricing("_default") or p.input_per_mtok > 0


def test_cost_usd_handles_cache_tiers() -> None:
    c = cost_usd(
        model_id="claude-haiku-4-5",
        input_tokens=1000,
        output_tokens=500,
        cache_creation_tokens=2000,
        cache_read_tokens=10000,
    )
    # Haiku: $1/Mtok input, $5/Mtok output.
    # Cache creation = input * 1.25, cache read = input * 0.10.
    expected = (
        1000 * (1 / 1_000_000)
        + 500 * (5 / 1_000_000)
        + 2000 * (1 / 1_000_000) * 1.25
        + 10000 * (1 / 1_000_000) * 0.10
    )
    assert c == pytest.approx(expected, rel=1e-6)


def test_cost_micro_usd_returns_integer() -> None:
    m = cost_micro_usd(
        model_id="claude-haiku-4-5",
        input_tokens=1000,
        output_tokens=500,
    )
    assert isinstance(m, int)
    assert m > 0


def test_reward_clamps_quality_signal() -> None:
    above = compute_reward(RewardInputs(success=True, verifier_signal=10.0))
    at_one = compute_reward(RewardInputs(success=True, verifier_signal=1.0))
    assert above == pytest.approx(at_one)

    below = compute_reward(RewardInputs(success=True, verifier_signal=-5.0))
    at_zero = compute_reward(RewardInputs(success=True, verifier_signal=0.0))
    assert below == pytest.approx(at_zero)


def test_reward_gates_quality_on_acceptance() -> None:
    # A failed dispatch scores 0 quality even with a perfect verifier/judge signal (High-1).
    failed = compute_reward(RewardInputs(success=False, verifier_signal=1.0))
    passed = compute_reward(RewardInputs(success=True, verifier_signal=1.0))
    assert failed < passed
    only_q = RewardWeights(quality=1.0, cost=0.0, token=0.0, latency=0.0)
    assert compute_reward(RewardInputs(success=False, verifier_signal=1.0), only_q) == pytest.approx(0.0)


def test_reward_penalises_cost_tokens_latency() -> None:
    baseline = compute_reward(RewardInputs(success=True, verifier_signal=1.0))
    assert compute_reward(RewardInputs(success=True, verifier_signal=1.0, cost_usd=1.0)) < baseline
    assert compute_reward(RewardInputs(success=True, verifier_signal=1.0, latency_s=120.0)) < baseline
    # tokens are off by default; weight them on to see the penalty
    wt = RewardWeights(quality=1.0, cost=0.0, token=0.5, latency=0.0)
    assert compute_reward(RewardInputs(success=True, verifier_signal=1.0, output_tokens=40_000), wt) < \
        compute_reward(RewardInputs(success=True, verifier_signal=1.0, output_tokens=0), wt)


def test_reward_does_not_inflate_on_negative_inputs() -> None:
    # Negative cost/latency must not raise the reward above the clean baseline (Low-7).
    baseline = compute_reward(RewardInputs(success=True, verifier_signal=1.0))
    neg = compute_reward(RewardInputs(success=True, verifier_signal=1.0,
                                      cost_usd=-5.0, latency_s=-10.0))
    assert neg == pytest.approx(baseline)


def test_reward_extension_hook_is_called() -> None:
    """The free-tier reward hooks empty extensions by default; register one and
    verify its penalty flows through into the returned scalar."""
    from agensflow_mcp.extensions import _reset_for_tests, register_reward_extension

    _reset_for_tests()
    try:
        register_reward_extension(lambda inputs: 0.3)
        w = RewardWeights(quality=1.0, cost=0.0, token=0.0, latency=0.0)
        # quality=1.0, no penalties, extension takes 0.3 off
        r = compute_reward(RewardInputs(success=True, verifier_signal=1.0), w)
        assert r == pytest.approx(0.7)
    finally:
        _reset_for_tests()
