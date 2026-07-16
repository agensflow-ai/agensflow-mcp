"""UCB acquisition + Welford-update for the bandit statistics.

Day 1 scope: the math, on plain dataclasses. Day 2-3 wires this to the
DB models. Standard UCB1 with a tunable exploration constant.
"""

from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass
class ActionStats:
    """In-memory representation of one (signature, action)'s statistics."""

    action_str: str
    visits: int = 0
    reward_mean: float = 0.0
    reward_m2: float = 0.0  # Welford's running second moment
    failure_count: int = 0


def ucb_score(stats: ActionStats, signature_visits: int, exploration: float = 1.41) -> float:
    """UCB1 acquisition value for an action.

    Cold-start (visits == 0) returns +inf so unexplored actions are picked
    first — standard discipline for finite action spaces.
    """
    if stats.visits == 0:
        return float("inf")
    bonus = exploration * math.sqrt(math.log(max(1, signature_visits)) / stats.visits)
    return stats.reward_mean + bonus


def select_action(
    candidates: list[ActionStats],
    signature_visits: int,
    exploration: float = 1.41,
) -> ActionStats:
    """Return the UCB-best action from the candidate list.

    Tie-break order: highest UCB score, then highest mean reward,
    then fewest visits (favour exploration on ties).
    """
    if not candidates:
        raise ValueError("select_action called with empty candidate list")

    scored = [(ucb_score(c, signature_visits, exploration), c) for c in candidates]
    scored.sort(key=lambda x: (-x[0], -x[1].reward_mean, x[1].visits))
    return scored[0][1]


def welford_update(stats: ActionStats, new_reward: float) -> None:
    """In-place Welford update of running mean + M2 on the ActionStats."""
    stats.visits += 1
    delta = new_reward - stats.reward_mean
    stats.reward_mean += delta / stats.visits
    delta2 = new_reward - stats.reward_mean
    stats.reward_m2 += delta * delta2


def reward_variance(stats: ActionStats) -> float:
    """Sample variance of rewards observed for this action."""
    if stats.visits < 2:
        return 0.0
    return stats.reward_m2 / (stats.visits - 1)


def reward_std(stats: ActionStats) -> float:
    return math.sqrt(reward_variance(stats))
