"""Wire types of the audio-analysis job and analyses routes."""

from datetime import datetime
from uuid import UUID

from msgspec import Struct

from src.api.schemas.studio_storyboards import AudioAnalysisOut
from src.core.enums import (
    AudioAnalysisErrorCode,
    AudioAnalysisJobKind,
    AudioAnalysisJobStatus,
    AudioAnalysisSource,
)


class AudioAnalysisJobOut(Struct, kw_only=True):
    """One "Analyze beats" request. No lease fields and no storage keys."""

    id: UUID
    audio_version_id: UUID | None
    """The audio version it was requested from; ``null`` once that version is deleted."""
    kind: AudioAnalysisJobKind
    status: AudioAnalysisJobStatus
    error_code: AudioAnalysisErrorCode | None
    """Set exactly when ``status`` is ``failed``."""
    analyzer: str | None
    """What produced the analysis; set once it ``succeeded``."""
    analysis_id: UUID | None
    """The stored analysis, once it ``succeeded``."""
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


class AudioAnalysesOut(Struct, kw_only=True):
    """Every analysis an audio version's file has, and which one consumers use."""

    selected_source: AudioAnalysisSource | None
    """The user's choice; ``null`` is automatic."""
    effective: AudioAnalysisOut | None
    """The analysis consumers (storyboards, mastering) get: what the choice and the automatic
    order make of ``analyses``; ``null`` when there is none."""
    analyses: list[AudioAnalysisOut]
    """Newest first; at most one per source."""
    latest_job: AudioAnalysisJobOut | None
    """The newest analysis job of this audio file, whatever its status."""
