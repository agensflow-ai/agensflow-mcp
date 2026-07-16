"""Variant pool — the action space AgensFlow learns over.

Day 2 minimum: two built-in Claude Code sub-agent types (`general-purpose`
and `Explore`) verified to dispatch correctly in Week 0's smoke test.

Later (Day 5+, after dogfooding):
  - Detect custom sub-agents in `.claude/agents/*.md` reported by the
    user's CLI on `agensflow init`.
  - Cross with skill_protocol (concise / cot / evidence) and model_binding
    (haiku / fast / mini) to populate the full chunk-9-style 9-cell pool.
  - Add `skip:X` topology actions.

For now: stable, small, deterministic.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class VariantSpec:
    """One action in the variant pool.

    `action_str` is the stable encoding stored in DB (the bandit's
    action identifier). `dispatch_subagent` is what we write into
    `updatedInput.subagent_type` if this variant wins.
    """

    action_str: str
    dispatch_subagent: str


# Stage-A grid pool: model × effort, pinned in pre-defined custom
# sub-agents (see test_agensflow_mcp/agents_grid/). The hook rewrites
# updatedInput.subagent_type to dispatch_subagent; the model + effort
# come from that agent's frontmatter. The substrate learns, per
# signature, which cell holds quality at lowest cost+latency vs the
# naive always-mk-opus-hi baseline.
DEFAULT_POOL: list[VariantSpec] = [
    VariantSpec(action_str="agent=mk-haiku", dispatch_subagent="mk-haiku"),
    VariantSpec(action_str="agent=mk-opus-lo", dispatch_subagent="mk-opus-lo"),
    VariantSpec(action_str="agent=mk-opus-hi", dispatch_subagent="mk-opus-hi"),
]


def get_pool() -> list[VariantSpec]:
    """Return the active variant pool. Day 2: just DEFAULT_POOL."""
    return list(DEFAULT_POOL)


def spec_for_action(action_str: str) -> VariantSpec | None:
    for spec in DEFAULT_POOL:
        if spec.action_str == action_str:
            return spec
    return None


# Sentinel action for topology compression (Stage B). When the substrate
# selects this, the route handler returns permissionDecision="deny" so the
# dispatch is skipped entirely rather than rewritten.
SKIP_ACTION_STR = "skip"
