"""FastAPI dependency for Bearer-token API key auth.

Flow:
  1. Read Authorization: Bearer <key> from the request.
  2. SHA-256 lookup against users.api_key_lookup (indexed).
  3. argon2 verify the candidate row's api_key_hash.
  4. Auto-issue a fresh anonymous key if the header is missing or invalid
     and the request is to a write endpoint (Day 2: /route, /record).

Returns a typed `CurrentUser` carrying user_id + tier + scope for the
route handler to consume.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from fastapi import Depends, Header, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agensflow_mcp.auth.api_key import (
    generate_api_key,
    hash_key,
    lookup_hash,
    verify_key,
)
from agensflow_mcp.db import audit
from agensflow_mcp.db.models import User
from agensflow_mcp.db.session import get_session_factory


@dataclass(frozen=True)
class CurrentUser:
    user_id: int
    scope: str
    is_pro: bool
    is_enterprise: bool
    # Set only when this request triggered auto-issuance. Hooks read this
    # from the response header and stash it for subsequent calls.
    new_api_key: Optional[str] = None

    @property
    def tier(self) -> str:
        if self.is_enterprise:
            return "enterprise"
        if self.is_pro:
            return "pro"
        return "free"


def _strip_bearer(authorization: Optional[str]) -> Optional[str]:
    if not authorization:
        return None
    parts = authorization.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    return parts[1].strip()


async def _resolve_user(session: AsyncSession, presented_key: str) -> Optional[User]:
    """Two-step lookup: indexed SHA-256 match, then argon2 verify."""
    lookup = lookup_hash(presented_key)
    result = await session.execute(select(User).where(User.api_key_lookup == lookup))
    candidate = result.scalar_one_or_none()
    if candidate is None:
        return None
    if not verify_key(presented_key, candidate.api_key_hash):
        return None
    return candidate


async def _issue_anonymous(
    session: AsyncSession, actor_ip: Optional[str]
) -> tuple[User, str]:
    plaintext = generate_api_key()
    user = User(
        api_key_lookup=lookup_hash(plaintext),
        api_key_hash=hash_key(plaintext),
        scope="write",
        is_pro=False,
        is_enterprise=False,
    )
    session.add(user)
    await session.flush()  # populate user.id
    await audit.record_audit(
        session,
        user_id=user.id,
        kind="api_key.issued",
        actor_ip=actor_ip,
        details={"path": "auto"},
    )
    return user, plaintext


async def get_current_user(
    request: Request,
    authorization: Optional[str] = Header(default=None),
) -> CurrentUser:
    """FastAPI dependency: resolve current user or auto-issue an anonymous key."""
    presented = _strip_bearer(authorization)
    factory = get_session_factory()
    async with factory() as session:
        try:
            user: Optional[User] = None
            issued_key: Optional[str] = None

            if presented:
                user = await _resolve_user(session, presented)

            if user is None:
                # Auto-issue: Day 2 simplification — every unknown caller
                # gets a fresh free-tier key. Later we gate this behind
                # a flag for the read-only endpoints.
                actor_ip = request.client.host if request.client else None
                user, issued_key = await _issue_anonymous(session, actor_ip)

            await session.commit()

            current = CurrentUser(
                user_id=user.id,
                scope=user.scope,
                is_pro=user.is_pro,
                is_enterprise=user.is_enterprise,
                new_api_key=issued_key,
            )
            # Stash on request.state so middleware-level concerns
            # (rate limiting, telemetry) can read without redoing the lookup.
            request.state.current_user = current
            return current
        except Exception:
            await session.rollback()
            raise
