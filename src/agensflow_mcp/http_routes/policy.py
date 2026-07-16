"""GET /policy — auditable per-user policy graph."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse

from agensflow_mcp.auth.middleware import CurrentUser, get_current_user
from agensflow_mcp.db import policy_graph as pg
from agensflow_mcp.db.session import get_session_factory

router = APIRouter()


@router.get("/policy/me")
async def get_my_policy(user: CurrentUser = Depends(get_current_user)) -> JSONResponse:
    """Return the policy graph for the authenticated user."""
    factory = get_session_factory()
    async with factory() as session:
        policy = await pg.read_user_policy(session, user.user_id)
    policy["tier"] = user.tier
    return JSONResponse(policy)


@router.get("/policy/{user_id}")
async def get_policy(
    user_id: int,
    user: CurrentUser = Depends(get_current_user),
) -> JSONResponse:
    """Return the policy graph for a specific user. Day 2: own-user only."""
    if user_id != user.user_id and not user.is_enterprise:
        raise HTTPException(status_code=403, detail="cross-user policy access requires enterprise tier")
    factory = get_session_factory()
    async with factory() as session:
        policy = await pg.read_user_policy(session, user_id)
    return JSONResponse(policy)
