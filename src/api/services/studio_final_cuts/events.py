"""Publishing final-cut events - strictly after the transaction that wrote them committed.

Delivery is best-effort UX: the row is already durable, so a Redis failure is logged and swallowed,
never surfaced to the request or the worker. Payloads carry ids, a status and a code only.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import structlog

from src.api.schemas.events import EventType, StudioFinalCutUpdatedPayload

if TYPE_CHECKING:
    from src.api.services.billing import BalanceEvent
    from src.api.services.event_bus import EventBus
    from src.db.models.studio import StudioFinalCut

__all__ = ["StudioFinalCutEvents"]

logger = structlog.get_logger(__name__)


class StudioFinalCutEvents:
    """Post-commit publisher of ``studio.final_cut.updated`` and the balance it moved."""

    def __init__(self, event_bus: EventBus | None) -> None:
        self._bus = event_bus

    async def cut_updated(self, cut: StudioFinalCut) -> None:
        """Publish the cut's state to its owner. Never raises."""
        if self._bus is None:
            return
        try:
            await self._bus.publish(
                user_id=cut.user_id,
                event_type=EventType.STUDIO_FINAL_CUT_UPDATED,
                payload=StudioFinalCutUpdatedPayload(
                    final_cut_id=cut.id,
                    audio_version_id=cut.audio_version_id,
                    status=cut.status,
                    error_code=cut.error_code,
                    video_id=cut.video_upload_id,
                ),
            )
        except Exception:
            logger.warning("studio.final_cut.event_publish_failed", final_cut_id=str(cut.id))

    async def balance_changed(self, event: BalanceEvent | None) -> None:
        """Publish a reservation or a refund (``EventBus.publish_balance`` never raises)."""
        if self._bus is None:
            return
        await self._bus.publish_balance(event)
