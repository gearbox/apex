"""The wire form of a final-cut row."""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.api.schemas.studio_final_cuts import FinalCutOut, FinalCutVideoOut
from src.api.services.media import UPLOAD_PREFIX
from src.core.enums import StudioFinalCutErrorCode, StudioFinalCutStatus, VideoResolution

if TYPE_CHECKING:
    from src.db.models.studio import StudioFinalCut

__all__ = ["final_cut_out"]


def final_cut_out(row: StudioFinalCut) -> FinalCutOut:
    """``video`` is set only for a completed cut, with the content proxy URL uploads use."""
    status = StudioFinalCutStatus(row.status)
    video = None
    if status is StudioFinalCutStatus.COMPLETED and row.video_upload_id is not None:
        video = FinalCutVideoOut(
            id=row.video_upload_id, content_url=f"{UPLOAD_PREFIX}/{row.video_upload_id}"
        )
    return FinalCutOut(
        id=row.id,
        audio_version_id=row.audio_version_id,
        storyboard_id=row.storyboard_id,
        status=status,
        error_code=(
            StudioFinalCutErrorCode(row.error_code) if row.error_code is not None else None
        ),
        resolution=VideoResolution(row.resolution),
        width=row.width,
        height=row.height,
        duration_ms=row.duration_ms,
        shot_count=len(row.plan),
        price_tokens=row.price_tokens,
        video=video,
        created_at=row.created_at,
        completed_at=row.completed_at,
    )
