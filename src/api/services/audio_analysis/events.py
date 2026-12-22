"""Publishing audio-analysis events - strictly after the transaction that wrote them committed.

Delivery is best-effort UX: the row is already durable, so a failing bus is logged and swallowed,
never surfaced to the request or the analyzer. Payloads carry ids, a status and a code only. The
publisher takes the bus it is given, so the analyzer process can publish over Redis with the same
code the API uses.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import structlog

from src.api.schemas.events import EventType, StudioAudioAnalysisUpdatedPayload

if TYPE_CHECKING:
    from src.api.services.event_bus import EventBus
    from src.db.models.library import AudioAnalysisJob

__all__ = ["AudioAnalysisEvents"]

logger = structlog.get_logger(__name__)


class AudioAnalysisEvents:
    """Post-commit publisher of ``studio.audio_analysis.updated``."""

    def __init__(self, event_bus: EventBus | None) -> None:
        self._bus = event_bus

    async def job_updated(self, job: AudioAnalysisJob) -> None:
        """Publish the job's state to its owner. Never raises."""
        if self._bus is None:
            return
        try:
            await self._bus.publish(
                user_id=job.user_id,
                event_type=EventType.STUDIO_AUDIO_ANALYSIS_UPDATED,
                payload=StudioAudioAnalysisUpdatedPayload(
                    job_id=job.id,
                    audio_version_id=job.audio_version_id,
                    status=job.status,
                    error_code=job.error_code,
                    analysis_id=job.analysis_id,
                ),
            )
        except Exception:
            logger.warning("audio_analysis.event_publish_failed", job_id=str(job.id))
