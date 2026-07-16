"""LangGraph adapter endpoints — the public HTTP surface for `agensflow-langgraph`.

Four endpoints implement the decision lifecycle:
  POST /langgraph/policy/select     — idempotent action pick
  POST /langgraph/decision/execute  — attach execution metrics
  POST /langgraph/reward/submit     — attach quality + Welford-update
  GET  /langgraph/decisions         — paged decision history
  POST /langgraph/policy/import     — merge an exported policy JSON

All routes share the tenant-isolation model from the existing /route + /record path
(Bearer token → CurrentUser). Nothing here mutates existing tables; new state lives
in `decision_records` (+ optional `decision_replays`).
"""

from __future__ import annotations

import json
from uuid import UUID

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import func, select

from agensflow_mcp.auth.middleware import CurrentUser, get_current_user
from agensflow_mcp.auth.rate_limit import check_rate
from agensflow_mcp.db import policy_graph as pg
from agensflow_mcp.db.models import DecisionRecord, Signature, User
from agensflow_mcp.db.session import get_session_factory
from agensflow_mcp.engine.reward import RewardInputs, compute_reward
from agensflow_mcp.http_routes.langgraph_contracts import (
    DecisionListResponse,
    DecisionRecordPublic,
    ExecutionAck,
    ExecutionResult,
    PolicyExportResponse,
    PolicyImportRequest,
    PolicyImportResponse,
    RewardAck,
    RewardSubmission,
    RoutingRequest,
    RoutingResponse,
)

log = structlog.get_logger()

router = APIRouter(prefix="/langgraph")


# --------------------------------------------------------------------------- #
# POST /langgraph/policy/select
# --------------------------------------------------------------------------- #


@router.post("/policy/select", response_model=RoutingResponse)
async def policy_select(
    req: Request,
    body: RoutingRequest,
    user: CurrentUser = Depends(get_current_user),
) -> RoutingResponse:
    check_rate(req, user.user_id, user.tier, "langgraph_select")

    factory = get_session_factory()
    async with factory() as session:
        try:
            dec, chosen, ucb_scores, hit = await pg.select_action_from_pool(
                session,
                user_id=user.user_id,
                signature_str=body.context.signature,
                action_pool_keys=body.action_pool_keys,
                idempotency_key=body.idempotency_key,
            )
            await session.commit()
        except Exception:
            await session.rollback()
            raise

    reasoning = _select_reasoning(chosen.action_str, ucb_scores, hit)
    policy_snap = {
        "n_visits": float(chosen.visits),
        "reward_mean": float(chosen.reward_mean),
    }
    return RoutingResponse(
        decision_id=dec.id,
        action=chosen.action_str,
        policy_snapshot=policy_snap,
        ucb_scores=ucb_scores,
        reasoning=reasoning,
        idempotency_hit=hit,
    )


def _select_reasoning(action: str, ucb_scores: dict, hit: bool) -> str:
    if hit:
        return f"replayed prior decision (idempotency hit) for action={action!r}"
    n_arms = len(ucb_scores)
    cold_arms = sum(1 for v in ucb_scores.values() if v == "inf")
    if cold_arms > 0:
        return (
            f"UCB1 forced-exploration pick: action={action!r} "
            f"({cold_arms}/{n_arms} arms unexplored — cold-start priority)"
        )
    top = sorted(
        ((k, v) for k, v in ucb_scores.items() if isinstance(v, (int, float))),
        key=lambda x: -x[1],
    )[:3]
    top_str = ", ".join(f"{k}={v:.3f}" for k, v in top)
    return f"UCB1 argmax over {n_arms} arms: action={action!r} (top: {top_str})"


# --------------------------------------------------------------------------- #
# POST /langgraph/decision/execute
# --------------------------------------------------------------------------- #


@router.post("/decision/execute", response_model=ExecutionAck)
async def decision_execute(
    req: Request,
    body: ExecutionResult,
    user: CurrentUser = Depends(get_current_user),
) -> ExecutionAck:
    check_rate(req, user.user_id, user.tier, "langgraph_execute")

    factory = get_session_factory()
    async with factory() as session:
        # Check tenant replay opt-in flag.
        user_row = await session.get(User, user.user_id)
        replay_allowed = bool(user_row and user_row.replay_enabled)

        input_msgs_json = (
            json.dumps(body.input_messages) if body.input_messages is not None else None
        )
        output_msg_json = (
            json.dumps(body.output_message) if body.output_message is not None else None
        )

        try:
            dec = await pg.record_decision_execution(
                session,
                user_id=user.user_id,
                decision_id=body.decision_id,
                cost_usd=body.cost_usd,
                latency_s=body.latency_s,
                tokens_input=body.input_tokens,
                tokens_output=body.output_tokens,
                thinking_tokens=body.thinking_tokens,
                error=body.error,
                error_type=body.error_type,
                input_messages_json=input_msgs_json,
                output_message_json=output_msg_json,
                replay_allowed=replay_allowed,
            )
            await session.commit()
        except Exception:
            await session.rollback()
            raise

    if dec is None:
        return ExecutionAck(decision_id=body.decision_id, status="unknown")
    return ExecutionAck(decision_id=body.decision_id, status="executed")


# --------------------------------------------------------------------------- #
# POST /langgraph/reward/submit
# --------------------------------------------------------------------------- #


@router.post("/reward/submit", response_model=RewardAck)
async def reward_submit(
    req: Request,
    body: RewardSubmission,
    user: CurrentUser = Depends(get_current_user),
) -> RewardAck:
    check_rate(req, user.user_id, user.tier, "langgraph_reward")

    factory = get_session_factory()
    async with factory() as session:
        # Fetch the decision to pull execution metrics for the reward calc.
        dec_row = await session.execute(
            select(DecisionRecord).where(
                DecisionRecord.id == body.decision_id,
                DecisionRecord.user_id == user.user_id,
            )
        )
        dec_pre = dec_row.scalar_one_or_none()
        if dec_pre is None:
            return RewardAck(
                decision_id=body.decision_id, status="unknown", reward_value=None
            )

        reward_value = compute_reward(
            RewardInputs(
                success=body.quality > 0.0 and dec_pre.error_type is None,
                verifier_signal=body.quality,
                cost_usd=float(dec_pre.cost_usd or 0.0),
                latency_s=float(dec_pre.latency_s or 0.0),
                output_tokens=int(dec_pre.tokens_output or 0),
            )
        )

        axes_json = (
            json.dumps(body.quality_axes) if body.quality_axes is not None else None
        )
        try:
            dec = await pg.submit_decision_reward(
                session,
                user_id=user.user_id,
                decision_id=body.decision_id,
                quality=body.quality,
                quality_source=body.quality_source,
                quality_axes_json=axes_json,
                quality_reasoning=body.quality_reasoning,
                reward_value=reward_value,
            )
            await session.commit()
        except Exception:
            await session.rollback()
            raise

    if dec is None:
        return RewardAck(
            decision_id=body.decision_id, status="unknown", reward_value=None
        )
    return RewardAck(
        decision_id=body.decision_id, status="rewarded", reward_value=reward_value
    )


# --------------------------------------------------------------------------- #
# GET /langgraph/decisions
# --------------------------------------------------------------------------- #


@router.get("/decisions", response_model=DecisionListResponse)
async def decisions_list(
    req: Request,
    signature: str | None = Query(default=None, max_length=512),
    limit: int = Query(default=100, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
    user: CurrentUser = Depends(get_current_user),
) -> DecisionListResponse:
    check_rate(req, user.user_id, user.tier, "langgraph_decisions_list")

    factory = get_session_factory()
    async with factory() as session:
        rows = await pg.list_decisions(
            session,
            user_id=user.user_id,
            signature_str=signature,
            limit=limit,
            offset=offset,
        )
        # Total count for pagination
        total_q = (
            select(func.count(DecisionRecord.id))
            .join(Signature, DecisionRecord.signature_id == Signature.id)
            .where(DecisionRecord.user_id == user.user_id)
        )
        if signature is not None:
            total_q = total_q.where(Signature.signature_str == signature)
        total = (await session.execute(total_q)).scalar_one()

    decisions = [
        DecisionRecordPublic(
            decision_id=dec.id,
            signature=sig_str,
            action=dec.action,
            status=dec.status,
            quality=dec.quality,
            reward_value=dec.reward_value,
            cost_usd=dec.cost_usd,
            latency_s=dec.latency_s,
            tokens_input=dec.tokens_input,
            tokens_output=dec.tokens_output,
            thinking_tokens=dec.thinking_tokens,
            error_type=dec.error_type,
            selected_at=dec.selected_at,
            executed_at=dec.executed_at,
            rewarded_at=dec.rewarded_at,
        )
        for dec, sig_str in rows
    ]
    return DecisionListResponse(decisions=decisions, total=int(total))


# --------------------------------------------------------------------------- #
# POST /langgraph/policy/import
# --------------------------------------------------------------------------- #


@router.post("/policy/import", response_model=PolicyImportResponse)
async def policy_import(
    req: Request,
    body: PolicyImportRequest,
    user: CurrentUser = Depends(get_current_user),
) -> PolicyImportResponse:
    check_rate(req, user.user_id, user.tier, "langgraph_policy_import")

    factory = get_session_factory()
    async with factory() as session:
        try:
            merged = await pg.import_policy_snapshot(
                session, user_id=user.user_id, policy=body.policy
            )
            await session.commit()
        except Exception:
            await session.rollback()
            raise

    log.info(
        "langgraph.policy.import",
        user_id=user.user_id,
        signatures_merged=merged["signatures"],
        actions_merged=merged["actions"],
        source_hash=body.source_hash,
    )
    return PolicyImportResponse(
        signatures_merged=merged["signatures"],
        actions_merged=merged["actions"],
    )


# --------------------------------------------------------------------------- #
# GET /langgraph/policy/export
# --------------------------------------------------------------------------- #


@router.get("/policy/export", response_model=PolicyExportResponse)
async def policy_export(
    req: Request,
    user: CurrentUser = Depends(get_current_user),
) -> PolicyExportResponse:
    """Return the tenant's full policy in the shape /policy/import accepts.

    Enables warm-start distribution: run one tenant to convergence, export via
    this endpoint, ship the JSON, other tenants import it as a starter."""
    check_rate(req, user.user_id, user.tier, "langgraph_policy_export")

    factory = get_session_factory()
    async with factory() as session:
        policy = await pg.export_policy_snapshot(session, user_id=user.user_id)

    n_actions = sum(len(actions) for actions in policy.values())
    return PolicyExportResponse(
        policy=policy,
        n_signatures=len(policy),
        n_actions=n_actions,
    )
