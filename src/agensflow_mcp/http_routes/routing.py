"""POST /route — wired routing using engine + policy graph repository."""

from __future__ import annotations

import structlog
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from agensflow_mcp.auth.middleware import CurrentUser, get_current_user
from agensflow_mcp.auth.rate_limit import check_rate
from agensflow_mcp.db import policy_graph as pg
from agensflow_mcp.db.session import get_session_factory
from agensflow_mcp.engine.folding import fold_pretooluse_payload

log = structlog.get_logger()

router = APIRouter()


@router.post("/route")
async def route(
    req: Request,
    user: CurrentUser = Depends(get_current_user),
) -> JSONResponse:
    check_rate(req, user.user_id, user.tier, "route")
    payload = await req.json()
    signature = fold_pretooluse_payload(payload)

    factory = get_session_factory()
    async with factory() as session:
        try:
            sig_row, chosen_spec, chosen_stats = await pg.select_for_signature(
                session, user.user_id, signature
            )
            await session.commit()
        except Exception:
            await session.rollback()
            raise

    tool_input = payload.get("tool_input", {}) or {}
    original_subagent = tool_input.get("subagent_type")
    updated_input = dict(tool_input)
    rewrite_applied = False
    if chosen_spec.dispatch_subagent != original_subagent:
        updated_input["subagent_type"] = chosen_spec.dispatch_subagent
        rewrite_applied = True

    reason = (
        f"AgensFlow: signature={signature.regime}/{signature.effort} → "
        f"action={chosen_spec.action_str} "
        f"(visits={chosen_stats.visits}, mean_reward={chosen_stats.reward_mean:.3f})"
    )

    log.info(
        "route.decision",
        user_id=user.user_id,
        tier=user.tier,
        signature_id=sig_row.id,
        signature_regime=signature.regime,
        signature_effort=signature.effort,
        chosen_action=chosen_spec.action_str,
        rewrite_applied=rewrite_applied,
        original_subagent=original_subagent,
        action_visits=chosen_stats.visits,
        action_reward_mean=chosen_stats.reward_mean,
    )

    response: dict = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "allow",
            "permissionDecisionReason": reason,
            "additionalContext": reason,
        },
        # Carry the decision back to the hook so /record can echo it.
        "_agensflow": {
            "signature_str": signature.as_string(),
            "action_str": chosen_spec.action_str,
            "signature_id": sig_row.id,
        },
    }
    if rewrite_applied:
        response["hookSpecificOutput"]["updatedInput"] = updated_input

    headers: dict[str, str] = {}
    if user.new_api_key:
        headers["X-AgensFlow-Api-Key"] = user.new_api_key

    return JSONResponse(response, headers=headers)
