"""The wire form of an analysis and of an analysis job. The one place either is built."""

from __future__ import annotations

from typing import TYPE_CHECKING

import msgspec

from src.api.schemas.studio_audio_analysis import AudioAnalysisJobOut
from src.api.schemas.studio_storyboards import AudioAnalysisOut
from src.core.enums import (
    AudioAnalysisErrorCode,
    AudioAnalysisJobKind,
    AudioAnalysisJobStatus,
    AudioAnalysisSource,
)
from src.db.repositories.library_audio_analysis import analysis_content

if TYPE_CHECKING:
    from src.db.models.library import AudioAnalysisJob, LibraryAudioAnalysis

__all__ = ["audio_analysis_out", "job_out"]


def audio_analysis_out(row: LibraryAudioAnalysis) -> AudioAnalysisOut:
    """A cached analysis, whoever made it."""
    return AudioAnalysisOut(
        **msgspec.structs.asdict(analysis_content(row)),
        source=AudioAnalysisSource(row.source),
        analyzer=row.analyzer,
        created_at=row.created_at,
    )


def job_out(row: AudioAnalysisJob) -> AudioAnalysisJobOut:
    """A job without its lease or anything about storage."""
    return AudioAnalysisJobOut(
        id=row.id,
        audio_version_id=row.audio_version_id,
        kind=AudioAnalysisJobKind(row.kind),
        status=AudioAnalysisJobStatus(row.status),
        error_code=AudioAnalysisErrorCode(row.error_code) if row.error_code is not None else None,
        analyzer=row.analyzer,
        analysis_id=row.analysis_id,
        created_at=row.created_at,
        started_at=row.started_at,
        finished_at=row.finished_at,
    )
