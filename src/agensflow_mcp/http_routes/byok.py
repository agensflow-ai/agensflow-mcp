"""POST /auth/byok — register an OpenRouter judge key.
DELETE /auth/byok — remove it.
GET    /auth/byok — check whether one is registered (returns presence only,
                    never the key itself).

The OpenRouter key is hashed (argon2) at rest. The plaintext is held
in memory only for the duration of a single /record call that uses it,
and is provided fresh from the user via this endpoint when registering.

Day 3 simplification: when registering, the user gives us the plaintext
once. We store the argon2 hash AND an AES-encrypted-at-rest copy because
we need to send the plaintext to OpenRouter on every reward call. Day-4
hardening: KMS-backed encryption + envelope key rotation. For Day 3,
encryption uses a config-derived symmetric key.
"""

from __future__ import annotations

import base64
import os
from typing import Optional

import structlog
from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import select

from agensflow_mcp.auth.api_key import hash_key
from agensflow_mcp.auth.middleware import CurrentUser, get_current_user
from agensflow_mcp.config import get_settings
from agensflow_mcp.db import audit
from agensflow_mcp.db.models import User
from agensflow_mcp.db.session import get_session_factory

log = structlog.get_logger()

router = APIRouter(prefix="/auth/byok")


def _fernet() -> Fernet:
    """Derive a Fernet key from JWT_SECRET (Day 3 — replace with KMS in Week 2)."""
    settings = get_settings()
    raw = settings.jwt_secret.encode("utf-8").ljust(32, b"_")[:32]
    # Fernet wants url-safe base64 of 32 bytes.
    return Fernet(base64.urlsafe_b64encode(raw))


def _encrypt_byok(plaintext: str) -> str:
    return _fernet().encrypt(plaintext.encode("utf-8")).decode("utf-8")


def _decrypt_byok(ciphertext: str) -> Optional[str]:
    try:
        return _fernet().decrypt(ciphertext.encode("utf-8")).decode("utf-8")
    except InvalidToken:
        return None


class BYOKRegister(BaseModel):
    """User registers their OpenRouter key. Plaintext flows once over TLS."""

    openrouter_key: str
    model: str = "anthropic/claude-haiku-4.5"


@router.post("")
async def register_byok(
    body: BYOKRegister,
    req: Request,
    user: CurrentUser = Depends(get_current_user),
) -> JSONResponse:
    if not body.openrouter_key or not body.openrouter_key.startswith("sk-or-"):
        raise HTTPException(
            status_code=400,
            detail="openrouter_key must be a non-empty key starting with sk-or-",
        )

    factory = get_session_factory()
    async with factory() as session:
        try:
            db_user = await session.get(User, user.user_id)
            if db_user is None:
                raise HTTPException(status_code=404, detail="user not found")
            db_user.byok_judge_key_hash = hash_key(body.openrouter_key)
            # Encrypted plaintext is stored on a separate column so we can
            # use it at reward-compute time. Argon2 hash stays for tamper-
            # detection ("did the user re-register the same key?").
            # Encode encrypted blob into the same column with a prefix.
            db_user.byok_judge_key_hash = (
                "enc:" + _encrypt_byok(body.openrouter_key) + "|h:" + db_user.byok_judge_key_hash
            )
            await audit.record_audit(
                session,
                user_id=user.user_id,
                kind="byok.registered",
                actor_ip=req.client.host if req.client else None,
                details={"model": body.model},
            )
            await session.commit()
        except HTTPException:
            await session.rollback()
            raise
        except Exception:
            await session.rollback()
            raise

    log.info("byok.registered", user_id=user.user_id, model=body.model)
    return JSONResponse({"status": "registered", "model": body.model})


@router.delete("")
async def remove_byok(
    req: Request,
    user: CurrentUser = Depends(get_current_user),
) -> JSONResponse:
    factory = get_session_factory()
    async with factory() as session:
        try:
            db_user = await session.get(User, user.user_id)
            if db_user is None:
                raise HTTPException(status_code=404, detail="user not found")
            db_user.byok_judge_key_hash = None
            await audit.record_audit(
                session,
                user_id=user.user_id,
                kind="byok.removed",
                actor_ip=req.client.host if req.client else None,
            )
            await session.commit()
        except HTTPException:
            await session.rollback()
            raise
        except Exception:
            await session.rollback()
            raise

    log.info("byok.removed", user_id=user.user_id)
    return JSONResponse({"status": "removed"})


@router.get("")
async def get_byok_status(user: CurrentUser = Depends(get_current_user)) -> JSONResponse:
    factory = get_session_factory()
    async with factory() as session:
        db_user = await session.get(User, user.user_id)
        if db_user is None:
            raise HTTPException(status_code=404, detail="user not found")
        registered = db_user.byok_judge_key_hash is not None
    return JSONResponse({"registered": registered, "tier": user.tier})


async def load_byok_plaintext(session, user_id: int) -> Optional[str]:
    """Decrypt the user's stored OpenRouter key (or None if not set).

    Used by the reward path. Lives here because it's BYOK-domain logic.
    """
    result = await session.execute(select(User).where(User.id == user_id))
    db_user = result.scalar_one_or_none()
    if db_user is None or not db_user.byok_judge_key_hash:
        return None
    stored = db_user.byok_judge_key_hash
    if not stored.startswith("enc:"):
        return None
    try:
        enc_part = stored.split("|h:", 1)[0][len("enc:") :]
    except IndexError:
        return None
    return _decrypt_byok(enc_part)
