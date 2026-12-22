"""Wire types for the storyboard and audio-analysis routes."""

from datetime import datetime
from uuid import UUID

from msgspec import Struct

from src.core.audio_analysis import AudioAnalysis
from src.core.enums import AudioAnalysisSource, StudioStoryboardOrigin
from src.studio.storyboard import StoryboardDocument


class StoryboardCreate(Struct, forbid_unknown_fields=True, kw_only=True):
    content: StoryboardDocument
    timeline_id: UUID
    parent_id: UUID | None = None
    make_current: bool = False


class CurrentStoryboardPut(Struct, forbid_unknown_fields=True, kw_only=True):
    storyboard_id: UUID | None


class StoryboardSummaryOut(Struct, kw_only=True):
    id: UUID
    audio_version_id: UUID
    timeline_id: UUID
    version_number: int
    parent_id: UUID | None
    origin: StudioStoryboardOrigin
    is_complete: bool
    shot_count: int
    duration_ms: int
    created_at: datetime


class StoryboardOut(StoryboardSummaryOut, kw_only=True):
    content: StoryboardDocument


class AudioAnalysisOut(AudioAnalysis, frozen=True, kw_only=True):
    source: AudioAnalysisSource
    """``suno`` or ``apex``. Label ``apex`` with the product brand, never "Apex"."""
    analyzer: str | None
    """What produced an ``apex`` analysis (``"<beat tracker>+<key estimator>"``); ``null`` for
    ``suno``."""
    created_at: datetime
