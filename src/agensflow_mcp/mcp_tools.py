"""FastMCP tool registrations — the in-conversation surface.

These tools let Claude (or any MCP client) ask AgensFlow about the
calling user's policy state, recent decisions, and BYOK posture
without going through the hook path. They are read-only — mutating
operations (register BYOK, etc.) stay on the HTTP surface where
users invoke them explicitly via the CLI or curl.

Auth is enforced by the Starlette middleware in front of the /mcp
mount (see app.py::_mcp_auth_middleware). By the time a tool runs,
request.state.current_user is guaranteed to be a CurrentUser instance
or the middleware already returned 401.
"""

from __future__ import annotations

from typing import Any

import structlog
from fastmcp import Context, FastMCP
from sqlalchemy import desc, select

from agensflow_mcp.db.models import OutcomeEvent, Signature, User
from agensflow_mcp.db.policy_graph import read_user_policy
from agensflow_mcp.db.session import get_session_factory

log = structlog.get_logger()

mcp = FastMCP("AgensFlow")


def _user_id_from_ctx(ctx: Context) -> int:
    """Extract user_id stashed by the auth middleware on request.state.

    Raises if missing — should never happen in practice because the
    middleware returns 401 before the tool dispatches.
    """
    request = ctx.request_context.request
    current = getattr(request.state, "current_user", None)
    if current is None:
        raise RuntimeError("auth middleware did not set request.state.current_user")
    return int(current.user_id)


@mcp.tool()
async def get_my_policy(ctx: Context) -> dict[str, Any]:
    """Return the calling user's full policy graph.

    For each signature the user has touched, return the regime, total
    visits, and per-action stats (visits, reward_mean, failure_count).
    This is the in-conversation equivalent of GET /policy/me.
    """
    user_id = _user_id_from_ctx(ctx)
    factory = get_session_factory()
    async with factory() as session:
        return await read_user_policy(session, user_id=user_id)


@mcp.tool()
async def recent_decisions(ctx: Context, limit: int = 10) -> list[dict[str, Any]]:
    """Return the calling user's most recent routing outcomes.

    Each entry has the signature regime, action picked, reward
    achieved, and cost. Useful for explaining "why did the system
    pick X for my last task".
    """
    user_id = _user_id_from_ctx(ctx)
    limit = max(1, min(100, int(limit)))
    factory = get_session_factory()
    async with factory() as session:
        rows = (
            await session.execute(
                select(OutcomeEvent, Signature)
                .join(Signature, OutcomeEvent.signature_id == Signature.id)
                .where(OutcomeEvent.user_id == user_id)
                .order_by(desc(OutcomeEvent.ts))
                .limit(limit)
            )
        ).all()
        return [
            {
                "ts": ev.ts.isoformat() if ev.ts else None,
                "regime": sig.regime,
                "session_id": ev.session_id,
                "agent_type": ev.agent_type,
                "reward": ev.reward,
                "quality_signal": ev.quality_signal,
                "cost_usd": ev.cost_micro_usd / 1_000_000.0,
                "success": ev.success,
                "retries": ev.retries,
            }
            for ev, sig in rows
        ]


@mcp.tool()
async def byok_status(ctx: Context) -> dict[str, Any]:
    """Return whether the calling user has a BYOK judge key registered.

    Read-only — to register or remove a key, use the HTTP endpoints
    (POST/DELETE /auth/byok) or the `agensflow-mcp byok` CLI commands.
    The MCP surface never accepts secrets.
    """
    user_id = _user_id_from_ctx(ctx)
    factory = get_session_factory()
    async with factory() as session:
        db_user = await session.get(User, user_id)
        if db_user is None:
            return {"registered": False, "tier": "free"}
        return {
            "registered": db_user.byok_judge_key_hash is not None,
            "tier": "enterprise" if db_user.is_enterprise else ("pro" if db_user.is_pro else "free"),
        }


@mcp.tool()
async def whoami(ctx: Context) -> dict[str, Any]:
    """Quick auth check — confirms the MCP client is connected to AgensFlow
    with a valid API key. Returns user_id and tier; useful as a smoke
    test from `claude` or any MCP client.
    """
    user_id = _user_id_from_ctx(ctx)
    factory = get_session_factory()
    async with factory() as session:
        db_user = await session.get(User, user_id)
        if db_user is None:
            return {"user_id": user_id, "tier": "unknown"}
        return {
            "user_id": user_id,
            "tier": "enterprise" if db_user.is_enterprise else ("pro" if db_user.is_pro else "free"),
            "scope": db_user.scope,
        }
