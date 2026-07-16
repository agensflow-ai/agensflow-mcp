"""POST /auth/anonymous — mint + persist a fresh anonymous API key."""

from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from fastapi import Request

from agensflow_mcp.auth.api_key import generate_api_key, hash_key, lookup_hash
from agensflow_mcp.db import audit
from agensflow_mcp.db.models import User
from agensflow_mcp.db.session import get_session_factory

router = APIRouter(prefix="/auth")


@router.post("/anonymous")
async def issue_anonymous_key(req: Request) -> JSONResponse:
    """Issue a new anonymous free-tier API key."""
    plaintext = generate_api_key()
    factory = get_session_factory()
    async with factory() as session:
        try:
            user = User(
                api_key_lookup=lookup_hash(plaintext),
                api_key_hash=hash_key(plaintext),
                scope="write",
                is_pro=False,
                is_enterprise=False,
            )
            session.add(user)
            await session.flush()
            await audit.record_audit(
                session,
                user_id=user.id,
                kind="api_key.issued",
                actor_ip=req.client.host if req.client else None,
                details={"path": "explicit"},
            )
            await session.commit()
            user_id = user.id
        except Exception:
            await session.rollback()
            raise

    return JSONResponse(
        {
            "api_key": plaintext,
            "user_id": user_id,
            "scope": "write",
            "tier": "free",
        }
    )
