"""Read library analysis through an owned audio version and its asset hold."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import and_, or_, select

from src.db.models.library import LibraryAssetHold, LibraryAudioAnalysis
from src.db.models.studio import StudioTrackAudio

if TYPE_CHECKING:
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession


async def read_audio_analysis(
    session: AsyncSession, audio_id: UUID, user_id: UUID, product_id: str
) -> tuple[bool, LibraryAudioAnalysis | None]:
    """Resolve audio ownership and the analysis to use, in one statement.

    This is **the** place that picks an analysis for an audio version; every consumer (the
    storyboard run, ``GET …/analysis``, the track-audio repository) goes through it.

    * The user chose a source (``studio_track_audio.analysis_source``): only that source's row.
      There is no fallback to the other one; without a row the answer is "none".
    * Otherwise (automatic): a complete analysis before a partial one, then Suno's before
      Synthara's (``apex``).
    """
    result = await session.execute(
        select(StudioTrackAudio.id, LibraryAudioAnalysis)
        .select_from(StudioTrackAudio)
        .join(LibraryAssetHold, LibraryAssetHold.id == StudioTrackAudio.hold_id)
        .outerjoin(
            LibraryAudioAnalysis,
            and_(
                or_(
                    LibraryAssetHold.upload_id == LibraryAudioAnalysis.upload_id,
                    LibraryAssetHold.output_id == LibraryAudioAnalysis.output_id,
                ),
                or_(
                    StudioTrackAudio.analysis_source.is_(None),
                    LibraryAudioAnalysis.source == StudioTrackAudio.analysis_source,
                ),
            ),
        )
        .where(
            StudioTrackAudio.id == audio_id,
            StudioTrackAudio.user_id == user_id,
            StudioTrackAudio.product_id == product_id,
        )
        .order_by(LibraryAudioAnalysis.partial, LibraryAudioAnalysis.source.desc())
        .limit(1)
        .execution_options(populate_existing=True)
    )
    row = result.one_or_none()
    return (False, None) if row is None else (True, row[1])
