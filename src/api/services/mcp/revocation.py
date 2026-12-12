"""Ending a user's connected apps along with their sessions."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from src.db.repositories.mcp_oauth import McpOAuthRepository

if TYPE_CHECKING:
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession

    from src.core.enums import McpGrantRevokedReason


async def revoke_user_mcp_grants(
    session: AsyncSession, user_id: UUID, *, reason: McpGrantRevokedReason
) -> int:
    """Revoke every live MCP grant of a user, in the caller's transaction.

    Every token a grant issued stops working with it.

    Args:
        session: Caller-owned session; nothing is committed.
        user_id: The user (a user belongs to one product).
        reason: Why.

    Returns:
        How many grants were revoked.
    """
    return await McpOAuthRepository(session).revoke_user_grants(
        user_id, reason=reason, now=datetime.now(UTC)
    )
