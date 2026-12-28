"""Stopping the GPU sessions of a user who is closing their account."""

from __future__ import annotations

from typing import TYPE_CHECKING

import structlog

if TYPE_CHECKING:
    from uuid import UUID

    from src.api.services.gpu_session.service import GpuSessionService

logger = structlog.get_logger(__name__)


class GpuSessionClosure:
    """Best effort: closing an account must work while a GPU provider is down."""

    def __init__(self, sessions: GpuSessionService | None) -> None:
        self._sessions = sessions

    async def stop_all(self, user_id: UUID, product_id: str) -> None:
        """Stop every live session. Call only after the closure is committed. Never raises."""
        if self._sessions is None:
            return
        try:
            live = await self._sessions.list_user_sessions(user_id=user_id, product_id=product_id)
        except Exception:
            logger.exception("account_closure.gpu_list_failed", user_id=str(user_id))
            return
        for session in live:
            try:
                await self._sessions.stop_session(
                    session_id=session.id,
                    user_id=user_id,
                    product_id=product_id,
                    confirmed=True,
                    reason="account_closed",
                )
            except Exception:
                logger.exception(
                    "account_closure.gpu_stop_failed",
                    user_id=str(user_id),
                    session_id=str(session.id),
                )
