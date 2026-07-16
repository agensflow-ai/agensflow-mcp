"""UCB acquisition + Welford update regression tests."""

from __future__ import annotations

import math

import pytest

from agensflow_mcp.engine.ucb import (
    ActionStats,
    reward_std,
    reward_variance,
    select_action,
    ucb_score,
    welford_update,
)


def test_unvisited_action_returns_inf_score() -> None:
    stats = ActionStats(action_str="x")
    assert ucb_score(stats, signature_visits=5) == float("inf")


def test_ucb_prefers_unexplored_action() -> None:
    visited = ActionStats(action_str="known", visits=10, reward_mean=0.9)
    unvisited = ActionStats(action_str="new")
    picked = select_action([visited, unvisited], signature_visits=10)
    assert picked.action_str == "new"


def test_ucb_picks_highest_mean_after_warmup() -> None:
    high = ActionStats(action_str="high", visits=100, reward_mean=0.8)
    low = ActionStats(action_str="low", visits=100, reward_mean=0.5)
    picked = select_action([high, low], signature_visits=200, exploration=0.5)
    assert picked.action_str == "high"


def test_welford_update_matches_running_mean() -> None:
    stats = ActionStats(action_str="x")
    rewards = [0.3, 0.5, 0.7, 0.9, 0.4]
    for r in rewards:
        welford_update(stats, r)
    assert stats.visits == 5
    assert stats.reward_mean == pytest.approx(sum(rewards) / len(rewards))
    # Variance should match the unbiased sample variance.
    mu = sum(rewards) / len(rewards)
    expected_var = sum((r - mu) ** 2 for r in rewards) / (len(rewards) - 1)
    assert reward_variance(stats) == pytest.approx(expected_var)
    assert reward_std(stats) == pytest.approx(math.sqrt(expected_var))


def test_select_action_raises_on_empty_candidates() -> None:
    with pytest.raises(ValueError):
        select_action([], signature_visits=0)
