"""Publishing take events - strictly after the transaction that wrote them committed.

Delivery is best-effort UX: the row is already durable, so a Redis failure is logged and swallowed,
never surfaced to the request or the worker. Payloads carry ids, a status and a code only: never
the prompt.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import structlog

from src.api.schemas.events import EventType, StudioTakeUpdatedPayload

if TYPE_CHECKING:
    from src.api.services.event_bus import EventBus
    from src.db.models.studio import StudioShotTake

__all__ = ["StudioTakeEvents"]

logger = structlog.get_logger(__name__)


class StudioTakeEvents:
    """Post-commit publisher of ``studio.take.updated``."""

    def __init__(self, event_bus: EventBus | None) -> None:
        self._bus = event_bus

    async def take_updated(self, take: StudioShotTake) -> None:
        """Publish the take's own state (queued, submitted, failed) to its owner. Never raises."""
        if self._bus is None:
            return
        try:
            await self._bus.publish(
                user_id=take.user_id,
                event_type=EventType.STUDIO_TAKE_UPDATED,
                payload=StudioTakeUpdatedPayload(
                    take_id=take.id,
                    audio_version_id=take.audio_version_id,
                    shot_id=take.shot_id,
                    status=take.status,
                    job_id=take.job_id,
                    error_code=take.error_code,
                ),
            )
        except Exception:
            logger.warning("studio.take.event_publish_failed", take_id=str(take.id))
