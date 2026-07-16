"""Repository — DB operations against the policy graph.

Keeps `engine/` pure (no I/O). All DB interactions live here.

Three core operations:
  * select_for_signature  — fold signature, load/create row, UCB-pick action
  * record_dispatch_outcome — find action, Welford-update, write event
  * read_policy           — auditable view of a user's policy graph
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agensflow_mcp.db.models import (
    Action,
    DecisionRecord,
    DecisionReplay,
    OutcomeEvent,
    Signature,
)
from agensflow_mcp.engine.folding import TaskSignature
from agensflow_mcp.engine.ucb import ActionStats, select_action, ucb_score, welford_update
from agensflow_mcp.engine.variant_pool import VariantSpec, get_pool, spec_for_action


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------- #
# Routing path
# --------------------------------------------------------------------------- #


async def _get_or_create_signature(
    session: AsyncSession,
    user_id: int,
    signature: TaskSignature,
) -> Signature:
    sig_str = signature.as_string()
    result = await session.execute(
        select(Signature).where(
            Signature.user_id == user_id,
            Signature.signature_str == sig_str,
        )
    )
    row = result.scalar_one_or_none()
    if row is None:
        row = Signature(
            user_id=user_id,
            signature_str=sig_str,
            regime=signature.regime,
            total_visits=0,
        )
        session.add(row)
        await session.flush()
    return row


async def _load_actions_for_signature(
    session: AsyncSession,
    signature_id: int,
) -> dict[str, Action]:
    result = await session.execute(select(Action).where(Action.signature_id == signature_id))
    return {a.action_str: a for a in result.scalars().all()}


def _make_candidate_stats(
    existing: dict[str, Action],
    pool: list[VariantSpec],
) -> list[ActionStats]:
    """Build the UCB candidate list: union of pool ∪ existing rows.

    Variants without an existing row contribute as cold-start (visits=0),
    which gives them +inf UCB priority — standard forced-exploration
    discipline.
    """
    candidates: list[ActionStats] = []
    for spec in pool:
        a = existing.get(spec.action_str)
        if a is None:
            candidates.append(ActionStats(action_str=spec.action_str))
        else:
            candidates.append(
                ActionStats(
                    action_str=a.action_str,
                    visits=a.visits,
                    reward_mean=a.reward_mean,
                    reward_m2=a.reward_m2,
                    failure_count=a.failure_count,
                )
            )
    # Also include any actions in DB but not in the current pool — useful when
    # a user has historic actions from an older pool, so we still consider them.
    for action_str, a in existing.items():
        if action_str not in {s.action_str for s in pool}:
            candidates.append(
                ActionStats(
                    action_str=a.action_str,
                    visits=a.visits,
                    reward_mean=a.reward_mean,
                    reward_m2=a.reward_m2,
                    failure_count=a.failure_count,
                )
            )
    return candidates


async def select_for_signature(
    session: AsyncSession,
    user_id: int,
    signature: TaskSignature,
) -> tuple[Signature, VariantSpec, ActionStats]:
    """Run the routing decision: fold → load/create signature → UCB-pick.

    Returns the signature row, the chosen variant spec (for dispatch),
    and the action stats at decision time (for telemetry).
    """
    sig_row = await _get_or_create_signature(session, user_id, signature)
    existing = await _load_actions_for_signature(session, sig_row.id)
    pool = get_pool()
    candidates = _make_candidate_stats(existing, pool)
    chosen_stats = select_action(candidates, signature_visits=sig_row.total_visits)
    chosen_spec = spec_for_action(chosen_stats.action_str)
    if chosen_spec is None:
        # Historic action that's no longer in the active pool — fall back to default.
        chosen_spec = pool[0]
    return sig_row, chosen_spec, chosen_stats


# --------------------------------------------------------------------------- #
# Outcome-recording path
# --------------------------------------------------------------------------- #


async def _get_or_create_action(
    session: AsyncSession,
    signature_id: int,
    action_str: str,
) -> Action:
    result = await session.execute(
        select(Action).where(
            Action.signature_id == signature_id,
            Action.action_str == action_str,
        )
    )
    row = result.scalar_one_or_none()
    if row is None:
        row = Action(signature_id=signature_id, action_str=action_str)
        session.add(row)
        await session.flush()
    return row


async def _find_signature_by_str(
    session: AsyncSession,
    user_id: int,
    signature_str: str,
) -> Signature | None:
    result = await session.execute(
        select(Signature).where(
            Signature.user_id == user_id,
            Signature.signature_str == signature_str,
        )
    )
    return result.scalar_one_or_none()


async def record_dispatch_outcome(
    session: AsyncSession,
    *,
    user_id: int,
    signature_str: str,
    action_str: str,
    reward: float,
    quality_signal: float,
    success: bool,
    retries: int,
    tokens_input: int,
    tokens_output: int,
    tokens_cache_creation: int,
    tokens_cache_read: int,
    cost_micro_usd: int,
    session_id: str,
    agent_id: str,
    agent_type: str,
) -> OutcomeEvent:
    """Welford-update the action, write the outcome event.

    Free-tier signature only. Private-tier observability signals are handled by
    the enterprise overlay via a companion table + write path.
    """
    sig_row = await _find_signature_by_str(session, user_id, signature_str)
    if sig_row is None:
        # Unknown signature — happens when /record is called without a
        # matching /route (e.g. cold-start race). Re-derive lazily.
        sig_row = Signature(
            user_id=user_id,
            signature_str=signature_str,
            regime=None,
            total_visits=0,
        )
        session.add(sig_row)
        await session.flush()

    action_row = await _get_or_create_action(session, sig_row.id, action_str)

    # Welford-update action bandit stats.
    stats = ActionStats(
        action_str=action_row.action_str,
        visits=action_row.visits,
        reward_mean=action_row.reward_mean,
        reward_m2=action_row.reward_m2,
        failure_count=action_row.failure_count,
    )
    welford_update(stats, reward)

    action_row.visits = stats.visits
    action_row.reward_mean = stats.reward_mean
    action_row.reward_m2 = stats.reward_m2
    if not success:
        action_row.failure_count += 1
    action_row.last_updated_at = _utcnow()

    sig_row.total_visits += 1
    sig_row.last_seen_at = _utcnow()

    event = OutcomeEvent(
        user_id=user_id,
        signature_id=sig_row.id,
        action_id=action_row.id,
        tokens_input=tokens_input,
        tokens_output=tokens_output,
        tokens_cache_creation=tokens_cache_creation,
        tokens_cache_read=tokens_cache_read,
        cost_micro_usd=cost_micro_usd,
        success=success,
        retries=retries,
        quality_signal=quality_signal,
        reward=reward,
        session_id=session_id,
        agent_id=agent_id,
        agent_type=agent_type,
    )
    session.add(event)
    return event


# --------------------------------------------------------------------------- #
# Read path
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# LangGraph adapter — pool-agnostic select + decision lifecycle
# --------------------------------------------------------------------------- #


async def _get_or_create_signature_by_str(
    session: AsyncSession, user_id: int, signature_str: str
) -> Signature:
    """Same as `_get_or_create_signature` but keyed by string, not TaskSignature.

    The LangGraph adapter derives its own signatures client-side (from LangGraph
    node metadata), so we don't need to fold anything server-side."""
    row = await _find_signature_by_str(session, user_id, signature_str)
    if row is None:
        row = Signature(
            user_id=user_id, signature_str=signature_str, regime=None, total_visits=0
        )
        session.add(row)
        await session.flush()
    return row


def _candidates_from_pool(
    existing: dict[str, Action], action_pool_keys: list[str]
) -> list[ActionStats]:
    """UCB candidate list from a client-declared pool. Historic actions no longer
    in the pool are ignored (client controls the arm space)."""
    candidates: list[ActionStats] = []
    for key in action_pool_keys:
        a = existing.get(key)
        if a is None:
            candidates.append(ActionStats(action_str=key))
        else:
            candidates.append(
                ActionStats(
                    action_str=a.action_str,
                    visits=a.visits,
                    reward_mean=a.reward_mean,
                    reward_m2=a.reward_m2,
                    failure_count=a.failure_count,
                )
            )
    return candidates


async def select_action_from_pool(
    session: AsyncSession,
    *,
    user_id: int,
    signature_str: str,
    action_pool_keys: list[str],
    idempotency_key: str,
) -> tuple[DecisionRecord, ActionStats, dict[str, float], bool]:
    """Idempotent UCB-select over a client-declared pool.

    Returns (decision_row, chosen_stats, ucb_scores_by_key, idempotency_hit).
    If a prior selected+unrewarded DecisionRecord exists for (user_id, idempotency_key),
    return it verbatim — this makes /policy/select safe to retry.
    """
    existing_dec = await session.execute(
        select(DecisionRecord).where(
            DecisionRecord.user_id == user_id,
            DecisionRecord.idempotency_key == idempotency_key,
        )
    )
    dec = existing_dec.scalar_one_or_none()
    if dec is not None:
        # Reconstruct chosen_stats + ucb_scores from stored JSON for the replay path.
        snap = json.loads(dec.policy_snapshot_json)
        ucb_scores = json.loads(dec.ucb_scores_json)
        chosen_stats = ActionStats(
            action_str=dec.action,
            visits=int(snap.get("n_visits", 0)),
            reward_mean=float(snap.get("reward_mean", 0.0)),
        )
        return dec, chosen_stats, ucb_scores, True

    sig_row = await _get_or_create_signature_by_str(session, user_id, signature_str)
    existing = await _load_actions_for_signature(session, sig_row.id)
    candidates = _candidates_from_pool(existing, action_pool_keys)
    chosen = select_action(candidates, signature_visits=sig_row.total_visits)

    ucb_scores = {
        c.action_str: (float("inf") if c.visits == 0 else ucb_score(c, sig_row.total_visits))
        for c in candidates
    }
    # +inf serializes as null in JSON; convert to a sentinel string the client understands.
    ucb_serialized = {k: (v if v != float("inf") else "inf") for k, v in ucb_scores.items()}
    policy_snap = {
        "n_visits": chosen.visits,
        "reward_mean": chosen.reward_mean,
        "signature_total_visits": sig_row.total_visits,
    }

    action_row = await _get_or_create_action(session, sig_row.id, chosen.action_str)

    dec = DecisionRecord(
        id=uuid4(),
        user_id=user_id,
        signature_id=sig_row.id,
        action_id=action_row.id,
        action=chosen.action_str,
        status="selected",
        idempotency_key=idempotency_key,
        policy_snapshot_json=json.dumps(policy_snap),
        ucb_scores_json=json.dumps(ucb_serialized),
    )
    session.add(dec)
    await session.flush()
    return dec, chosen, ucb_serialized, False


async def record_decision_execution(
    session: AsyncSession,
    *,
    user_id: int,
    decision_id: UUID,
    cost_usd: float,
    latency_s: float,
    tokens_input: int,
    tokens_output: int,
    thinking_tokens: int | None,
    error: str | None,
    error_type: str | None,
    input_messages_json: str | None,
    output_message_json: str | None,
    replay_allowed: bool,
) -> DecisionRecord | None:
    """Idempotent execute-record. Upserts execution metrics onto the DecisionRecord.

    Returns None if decision_id is unknown OR belongs to another tenant (no-op —
    the client should treat both as "we lost it, move on")."""
    result = await session.execute(
        select(DecisionRecord).where(
            DecisionRecord.id == decision_id, DecisionRecord.user_id == user_id
        )
    )
    dec = result.scalar_one_or_none()
    if dec is None:
        return None

    dec.cost_usd = cost_usd
    dec.latency_s = latency_s
    dec.tokens_input = tokens_input
    dec.tokens_output = tokens_output
    dec.thinking_tokens = thinking_tokens
    dec.error = error
    dec.error_type = error_type
    if dec.status == "selected":
        dec.status = "executed"
    dec.executed_at = _utcnow()

    if replay_allowed and input_messages_json is not None:
        existing_replay = await session.execute(
            select(DecisionReplay).where(DecisionReplay.decision_id == decision_id)
        )
        replay = existing_replay.scalar_one_or_none()
        if replay is None:
            session.add(
                DecisionReplay(
                    decision_id=decision_id,
                    input_messages=input_messages_json,
                    output_message=output_message_json,
                )
            )
        else:
            replay.input_messages = input_messages_json
            replay.output_message = output_message_json
    return dec


async def submit_decision_reward(
    session: AsyncSession,
    *,
    user_id: int,
    decision_id: UUID,
    quality: float,
    quality_source: str,
    quality_axes_json: str | None,
    quality_reasoning: str | None,
    reward_value: float,
) -> DecisionRecord | None:
    """Idempotent reward submission. Recomputes reward_value with quality included
    server-side (caller passes it in) and Welford-updates the bandit stats.

    If called twice for the same decision_id, the second call OVERWRITES quality
    but does NOT double-count in Welford (bandit only updates when transitioning
    from status='executed' → 'rewarded')."""
    result = await session.execute(
        select(DecisionRecord).where(
            DecisionRecord.id == decision_id, DecisionRecord.user_id == user_id
        )
    )
    dec = result.scalar_one_or_none()
    if dec is None:
        return None

    dec.quality = quality
    dec.quality_reasoning = quality_reasoning
    dec.reward_value = reward_value

    if dec.status != "rewarded":
        # First reward — Welford-update the Action + bump Signature visits.
        action_result = await session.execute(
            select(Action).where(Action.id == dec.action_id)
        )
        action_row = action_result.scalar_one()
        stats = ActionStats(
            action_str=action_row.action_str,
            visits=action_row.visits,
            reward_mean=action_row.reward_mean,
            reward_m2=action_row.reward_m2,
            failure_count=action_row.failure_count,
        )
        welford_update(stats, reward_value)
        action_row.visits = stats.visits
        action_row.reward_mean = stats.reward_mean
        action_row.reward_m2 = stats.reward_m2
        action_row.last_updated_at = _utcnow()

        sig_result = await session.execute(
            select(Signature).where(Signature.id == dec.signature_id)
        )
        sig_row = sig_result.scalar_one()
        sig_row.total_visits += 1
        sig_row.last_seen_at = _utcnow()

        dec.status = "rewarded"
        dec.rewarded_at = _utcnow()

    return dec


async def list_decisions(
    session: AsyncSession,
    *,
    user_id: int,
    signature_str: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[tuple[DecisionRecord, str]]:
    """Paged decision history for the dashboard. Returns list of (decision, signature_str)."""
    q = (
        select(DecisionRecord, Signature.signature_str)
        .join(Signature, DecisionRecord.signature_id == Signature.id)
        .where(DecisionRecord.user_id == user_id)
        .order_by(DecisionRecord.selected_at.desc())
        .limit(limit)
        .offset(offset)
    )
    if signature_str is not None:
        q = q.where(Signature.signature_str == signature_str)
    result = await session.execute(q)
    return [(row[0], row[1]) for row in result.all()]


async def export_policy_snapshot(
    session: AsyncSession, *, user_id: int
) -> dict:
    """Return the tenant's current policy in the exact shape /policy/import expects.

    Shape: `{signature_str: {action_key: {visits, reward_mean, reward_m2, failure_count}}}`.
    Round-trip guarantee: import(export(policy)) is idempotent (Welford-merges into
    the same numbers when the source is a zeroed tenant)."""
    sigs_result = await session.execute(
        select(Signature).where(Signature.user_id == user_id)
    )
    sigs = sigs_result.scalars().all()
    policy: dict = {}
    for sig in sigs:
        acts_result = await session.execute(
            select(Action).where(Action.signature_id == sig.id)
        )
        actions = acts_result.scalars().all()
        if not actions:
            continue
        policy[sig.signature_str] = {
            a.action_str: {
                "visits": a.visits,
                "reward_mean": a.reward_mean,
                "reward_m2": a.reward_m2,
                "failure_count": a.failure_count,
            }
            for a in actions
        }
    return policy


async def import_policy_snapshot(
    session: AsyncSession, *, user_id: int, policy: dict
) -> dict:
    """Merge an exported policy JSON into the tenant's Signatures + Actions.

    Policy format:
      { "<signature_str>": { "<action_key>": {visits, reward_mean, reward_m2, failure_count}}}

    Welford-merges each (signature, action) pair. Returns a summary of what was merged.
    """
    merged = {"signatures": 0, "actions": 0}
    for sig_str, actions in policy.items():
        sig_row = await _get_or_create_signature_by_str(session, user_id, sig_str)
        merged["signatures"] += 1
        for action_key, imported in actions.items():
            action_row = await _get_or_create_action(session, sig_row.id, action_key)
            # Welford parallel-merge (Chan et al., "Updating Formulae and a Pairwise Algorithm...")
            n_a = action_row.visits
            n_b = int(imported.get("visits", 0))
            if n_b == 0:
                continue
            mean_a = action_row.reward_mean
            mean_b = float(imported.get("reward_mean", 0.0))
            m2_a = action_row.reward_m2
            m2_b = float(imported.get("reward_m2", 0.0))
            n_total = n_a + n_b
            delta = mean_b - mean_a
            new_mean = mean_a + delta * n_b / n_total
            new_m2 = m2_a + m2_b + (delta ** 2) * (n_a * n_b) / n_total
            action_row.visits = n_total
            action_row.reward_mean = new_mean
            action_row.reward_m2 = new_m2
            action_row.failure_count += int(imported.get("failure_count", 0))
            action_row.last_updated_at = _utcnow()
            sig_row.total_visits += n_b
            merged["actions"] += 1
    return merged


# --------------------------------------------------------------------------- #
# Read path
# --------------------------------------------------------------------------- #


async def read_user_policy(session: AsyncSession, user_id: int) -> dict:
    """Auditable per-user policy graph snapshot."""
    sigs_result = await session.execute(select(Signature).where(Signature.user_id == user_id))
    sigs = sigs_result.scalars().all()

    policy = []
    for sig in sigs:
        acts_result = await session.execute(select(Action).where(Action.signature_id == sig.id))
        actions = []
        for a in acts_result.scalars().all():
            actions.append(
                {
                    "action_str": a.action_str,
                    "visits": a.visits,
                    "reward_mean": a.reward_mean,
                    "failure_count": a.failure_count,
                }
            )
        policy.append(
            {
                "signature_str": sig.signature_str,
                "regime": sig.regime,
                "total_visits": sig.total_visits,
                "actions": actions,
            }
        )
    return {"user_id": user_id, "signatures": policy}
