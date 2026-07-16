"""Audit log writer — small JSON-ish payload, indexed by user + time."""

from __future__ import annotations

import json
from typing import Any, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from agensflow_mcp.db.models import AuditEvent


async def record_audit(
    session: AsyncSession,
    *,
    user_id: Optional[int],
    kind: str,
    actor_ip: Optional[str] = None,
    details: Optional[dict[str, Any]] = None,
) -> None:
    """Append one audit event. Caller commits."""
    details_str = json.dumps(details, default=str) if details else None
    if details_str and len(details_str) > 1024:
        # Truncate before insert rather than blow the column.
        details_str = details_str[:1020] + "..."
    session.add(
        AuditEvent(
            user_id=user_id,
            kind=kind,
            actor_ip=actor_ip,
            details=details_str,
        )
    )
