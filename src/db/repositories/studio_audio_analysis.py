"""Read library analysis through an owned audio version and its asset hold."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import or_, select

from src.db.models.library import LibraryAssetHold, LibraryAudioAnalysis
from src.db.models.studio import StudioTrackAudio

if TYPE_CHECKING:
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession


async def read_audio_analysis(
    session: AsyncSession, audio_id: UUID, user_id: UUID, product_id: str
) -> tuple[bool, LibraryAudioAnalysis | None]:
    """Resolve audio ownership and analysis together. Prefer a complete analysis if there are two."""
    result = await session.execute(
        select(StudioTrackAudio.id, LibraryAudioAnalysis)
        .select_from(StudioTrackAudio)
        .join(LibraryAssetHold, LibraryAssetHold.id == StudioTrackAudio.hold_id)
        .outerjoin(
            LibraryAudioAnalysis,
            or_(
                LibraryAssetHold.upload_id == LibraryAudioAnalysis.upload_id,
                LibraryAssetHold.output_id == LibraryAudioAnalysis.output_id,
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
