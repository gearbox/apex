"""Publishing Suno generation events - strictly after the transaction that wrote them committed.

Delivery is best-effort UX: the rows are already durable, so a Redis failure is logged and
swallowed, never surfaced to the request or the worker. Payloads carry ids, statuses, the
revision and the error code only: never a title, a URL or the text that was sent.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import structlog

from src.api.schemas.events import (
    EventType,
    SunoGenerationUpdatedPayload,
    SunoSongStatePayload,
)

if TYPE_CHECKING:
    from collections.abc import Sequence
    from uuid import UUID

    from src.api.services.event_bus import EventBus
    from src.db.models.studio import StudioSunoGeneration

__all__ = ["SunoGenerationEvents"]

logger = structlog.get_logger(__name__)


class SunoGenerationEvents:
    """Post-commit publisher of ``studio.suno_generation.updated``."""

    def __init__(self, event_bus: EventBus | None) -> None:
        self._bus = event_bus

    async def updated(
        self, generation: StudioSunoGeneration, songs: Sequence[tuple[UUID, str]]
    ) -> None:
        """Publish the generation's committed state, with ``(song id, status)`` of its songs, to
        its owner. Never raises."""
        if self._bus is None:
            return
        try:
            await self._bus.publish(
                user_id=generation.user_id,
                event_type=EventType.STUDIO_SUNO_GENERATION_UPDATED,
                payload=SunoGenerationUpdatedPayload(
                    generation_id=generation.id,
                    track_id=generation.track_id,
                    status=generation.status,
                    revision=generation.revision,
                    error_code=generation.error_code,
                    songs=[SunoSongStatePayload(id=song_id, status=s) for song_id, s in songs],
                ),
            )
        except Exception:
            logger.warning(
                "studio.suno_generation.event_publish_failed", generation_id=str(generation.id)
            )
