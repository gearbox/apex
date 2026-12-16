"""MCP Studio catalog result DTOs.

Field descriptions are surfaced in the output schemas advertised to connected MCP clients.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal
from uuid import UUID

import msgspec

from src.core.audio_analysis import AudioAnalysisSection
from src.core.enums import StudioArtworkSource, StudioReleaseDestination, TrackInclude
from src.studio.documents import (
    LanguageTag,
    LyricLine,
    PlanDocument,
    SunoPlanOptions,
    SyllableRange,
)


class ArtistItem(msgspec.Struct, kw_only=True):
    """One artist in a catalog page."""

    id: UUID
    """Artist identifier, scoped to the connected user's product."""
    name: str
    """Artist name."""
    style_tags: list[str]
    """Style tags used when rendering this artist's songs."""
    active_memory_count: int
    """Number of active memories belonging to the artist."""
    project_count: int
    """Number of projects associated with the artist."""


class ArtistPage(msgspec.Struct, kw_only=True):
    """A page of artists."""

    items: list[ArtistItem]
    """Artists in newest-first order."""
    limit: int
    """Maximum number of items requested for this page."""
    has_more: bool
    """Whether another page is available."""
    next_cursor: str | None
    """Opaque cursor to pass to the next list_artists call, or null on the last page."""


class LatestMemoryItem(msgspec.Struct, kw_only=True):
    """A recent active memory linked from an artist profile."""

    id: UUID
    """Memory identifier."""
    title: str
    """Memory title."""
    occurred_on: date | None
    """Fictional date of the event, or null when undated."""


class ArtistDetail(msgspec.Struct, kw_only=True):
    """An artist profile and its active memory and project counts."""

    id: UUID
    """Artist identifier."""
    name: str
    """Artist name."""
    persona: str | None
    """The artist's persona."""
    voice_notes: str | None
    """Private voice and performance notes."""
    default_language: str | None
    """Default language tag for this artist."""
    aesthetic_references: list[str]
    """The artist's aesthetic references."""
    style_tags: list[str]
    """Style tags used for exports."""
    global_avoid: list[str]
    """Style elements to avoid in exports."""
    has_default_suno_voice: bool
    """Whether a default Suno voice is configured; the voice identifier is never exposed."""
    active_memory_count: int
    """Number of active memories."""
    latest_memories: list[LatestMemoryItem]
    """Up to ten active memories in diary order, with ids and dates for follow-up."""
    project_count: int
    """Number of projects associated with this artist."""
    created_at: datetime
    """When the artist was created."""
    updated_at: datetime
    """When the artist profile was last changed."""


class MemoryItem(msgspec.Struct, kw_only=True):
    """One active artist memory in diary order."""

    id: UUID
    """Memory identifier."""
    artist_id: UUID
    """Owning artist identifier."""
    title: str
    """Memory title."""
    body: str
    """Full memory text."""
    occurred_on: date | None
    """Fictional date of the event, or null when undated."""
    themes: list[str]
    """Themes attached to the memory."""
    imagery: list[str]
    """Imagery attached to the memory."""
    salience: int
    """Memory salience from 1 to 5."""
    created_at: datetime
    """When the memory was recorded."""


class MemoryPage(msgspec.Struct, kw_only=True):
    """A page of active artist memories."""

    items: list[MemoryItem]
    """Memories in diary order."""
    limit: int
    """Maximum number of items requested for this page."""
    has_more: bool
    """Whether another page is available."""
    next_cursor: str | None
    """Opaque cursor for the next list_artist_memories call, or null on the last page."""


class ProjectItem(msgspec.Struct, kw_only=True):
    """A Studio project in a catalog page."""

    id: UUID
    """Project identifier."""
    name: str
    """Project name."""
    release_kind: str
    """Release kind: single, EP, or album."""
    artist_id: UUID | None
    """Associated artist identifier, or null."""
    artist_name: str | None
    """Associated artist name, or null."""
    track_count: int
    """Number of tracks in the project."""


class ProjectPage(msgspec.Struct, kw_only=True):
    """A page of Studio projects."""

    items: list[ProjectItem]
    """Projects in newest-first order."""
    limit: int
    """Maximum number of items requested for this page."""
    has_more: bool
    """Whether another page is available."""
    next_cursor: str | None
    """Opaque cursor for the next list_projects call, or null on the last page."""


class ProjectTrackItem(msgspec.Struct, kw_only=True):
    """A track in a project detail result."""

    id: UUID
    """Track identifier."""
    title: str
    """Track title."""
    position: int
    """Zero-based position in the project."""
    has_audio: bool
    """Whether the track has a current audio version."""


class ArtworkInfo(msgspec.Struct, kw_only=True):
    """Artwork facts; never a URL or an asset reference."""

    source: StudioArtworkSource
    """``track`` for the track's own artwork, ``project`` for the album's (track fallback)."""
    width: int
    """Stored image width in pixels."""
    height: int
    """Stored image height in pixels."""
    content_type: str
    """Stored image media type, such as ``image/jpeg`` or ``image/png``."""
    distribution_ready: bool
    """True when the square edge is at least 3000 px (digital-store minimum)."""


class ReleaseKitSection(msgspec.Struct, kw_only=True):
    caption: str | None
    """One-line promotion caption, at most 140 characters."""
    story: str | None
    """The "behind this track" text, at most 4,000 characters, line breaks kept."""
    artwork: ArtworkInfo | None
    """Artwork facts resolved from the track or its project, or null."""


class ProjectDetail(msgspec.Struct, kw_only=True):
    """A project profile and its first one hundred tracks."""

    id: UUID
    """Project identifier."""
    name: str
    """Project name."""
    description: str | None
    """Library project description."""
    concept: str | None
    """Studio concept for this release."""
    release_kind: str
    """Release kind: single, EP, or album."""
    artist_id: UUID | None
    """Associated artist identifier, or null."""
    artist_name: str | None
    """Associated artist name, or null."""
    artwork: ArtworkInfo | None
    """Artwork facts for the project, or null when no artwork is set."""
    tracks: list[ProjectTrackItem]
    """Tracks in project position order, up to one hundred."""
    tracks_truncated: bool
    """Whether the project contains more than one hundred tracks."""


class TrackItem(msgspec.Struct, kw_only=True):
    """A track summary in a catalog page."""

    id: UUID
    """Track identifier."""
    title: str
    """Track title."""
    project_id: UUID
    """Owning project identifier."""
    project_name: str
    """Owning project name."""
    artist_id: UUID | None
    """Associated artist identifier, or null."""
    artist_name: str | None
    """Associated artist name, or null."""
    position: int
    """Zero-based position within the project."""
    has_audio: bool
    """Whether the track has a current audio version."""
    release_count: int
    """Number of releases recorded for this track."""
    created_at: datetime
    """When the track was created."""


class TrackPage(msgspec.Struct, kw_only=True):
    """A page of tracks."""

    items: list[TrackItem]
    """Tracks in newest-first order."""
    limit: int
    """Maximum number of items requested for this page."""
    has_more: bool
    """Whether another page is available."""
    next_cursor: str | None
    """Opaque cursor for the next list_tracks call, or null on the last page."""


class TrackReleaseTrackRef(msgspec.Struct, kw_only=True):
    id: UUID
    title: str


class TrackReleaseProjectRef(msgspec.Struct, kw_only=True):
    id: UUID
    name: str


class TrackReleaseArtistRef(msgspec.Struct, kw_only=True):
    id: UUID
    name: str


class TrackReleaseSummary(msgspec.Struct, kw_only=True):
    """Release fields returned inside get_track without repeating related catalog blocks."""

    id: UUID
    destination: StudioReleaseDestination
    label: str | None
    url: str | None
    released_on: date | None
    audio_version_number: int | None
    external_id: str | None
    note: str | None
    created_at: datetime
    updated_at: datetime


class TrackReleaseItem(TrackReleaseSummary):
    """One release record enriched with related catalog names."""

    track_id: UUID
    track: TrackReleaseTrackRef
    project: TrackReleaseProjectRef
    artist: TrackReleaseArtistRef | None


class TrackReleasePage(msgspec.Struct, kw_only=True):
    items: list[TrackReleaseItem]
    limit: int
    has_more: bool
    next_cursor: str | None


class PlanVersionItem(msgspec.Struct, kw_only=True):
    """The current version of a track plan."""

    version_number: int
    """Plan version number."""
    origin: str
    """Whether the plan came from the user, a planner, or an import."""
    created_at: datetime
    """When this plan version was created."""
    content: PlanDocument
    """Full plan, including the idea, references, and section notes."""


class LyricsSectionItem(msgspec.Struct, kw_only=True):
    """One lyrics section with plan section metadata."""

    section_id: UUID
    """Stable identifier shared with the corresponding plan section."""
    kind: str | None
    """Section kind from the current plan, or null when no matching section exists."""
    label: str | None
    """Section label from the current plan."""
    lines: list[LyricLine]
    """Full lines and delivery tags stored in the lyrics document."""


class LyricsVersionItem(msgspec.Struct, kw_only=True):
    """The current version of a track's lyrics."""

    version_number: int
    """Lyrics version number."""
    origin: str
    """Whether the lyrics came from the user, a planner, or an import."""
    created_at: datetime
    """When this lyrics version was created."""
    language: LanguageTag
    """Language tag for the lyrics."""
    line_syllables: SyllableRange | None
    """Optional target syllable range for each line."""
    sections: list[LyricsSectionItem]
    """Lyrics sections enriched with their current plan's kind and label."""


class AudioVersionItem(msgspec.Struct, kw_only=True):
    """The current audio version and total audio-version count."""

    version_number: int
    """Audio version number."""
    label: str | None
    """Optional user label."""
    origin: str
    """Audio origin such as upload, generated, or Suno import."""
    duration_ms: int
    """Audio duration in milliseconds."""
    created_at: datetime
    """When the audio version was added."""
    version_count: int
    """Total audio versions belonging to the track."""


class SunoSongItem(msgspec.Struct, kw_only=True):
    """A recent Suno candidate for this track."""

    title: str | None
    """Song title returned by Suno."""
    status: str
    """Candidate status."""
    duration_ms: int | None
    """Song duration in milliseconds, when known."""
    song_url: str | None
    """HTTPS song URL, or null when missing or not HTTPS."""
    kept: bool
    """Whether this candidate has been imported as one of the track's audio versions."""


class SunoSection(msgspec.Struct, kw_only=True):
    """Rendered Suno fields, plan options, and recent generated songs."""

    style: str
    """Rendered Suno style field."""
    exclude: str
    """Rendered Suno exclude field."""
    lyrics: str
    """Rendered lyrics field."""
    instrumental: bool
    """Whether the current plan marks the track instrumental."""
    warnings: list[str]
    """Stable renderer warning codes for content Suno cannot express."""
    plan_options: SunoPlanOptions | None
    """Suno options stored in the current plan."""
    songs: list[SunoSongItem]
    """Up to twenty most recent Suno candidates."""
    suno_songs_total: int
    """Total Suno candidates associated with the track."""


class AnalysisSection(msgspec.Struct, kw_only=True):
    """Audio analysis for the current audio version, without beat-level data."""

    bpm: float | None
    """Tempo in BPM."""
    key: str | None
    """Detected musical key."""
    time_signature: int | None
    """Detected time signature numerator."""
    sections: list[AudioAnalysisSection]
    """Detected high-level audio sections with start, end, and label fields."""
    partial: bool
    """Whether this is a partial analysis."""


class TrackDetail(msgspec.Struct, kw_only=True):
    """A track and the requested current plan, lyrics, audio, Suno, and analysis sections."""

    id: UUID
    """Track identifier."""
    title: str
    """Track title."""
    project_id: UUID
    """Owning project identifier."""
    project_name: str
    """Owning project name."""
    artist_id: UUID | None
    """Associated artist identifier, or null."""
    artist_name: str | None
    """Associated artist name, or null."""
    position: int
    """Zero-based position within the project."""
    included: list[TrackInclude]
    """Requested sections; a null section may be omitted or have no stored value."""
    plan: PlanVersionItem | None
    """Current plan when requested and available."""
    lyrics: LyricsVersionItem | None
    """Current lyrics when requested and available."""
    audio: AudioVersionItem | None
    """Current audio version and count when requested and available."""
    suno: SunoSection | None
    """Rendered Suno fields and recent candidates when requested and available."""
    analysis: AnalysisSection | None
    """High-level analysis for current audio when requested and available."""
    releases: list[TrackReleaseSummary] | None
    """Track releases when requested; included in the default track sections."""
    release_kit: ReleaseKitSection | None
    """Promotion caption, story and resolved artwork facts when requested."""


class SearchHit(msgspec.Struct, kw_only=True):
    """One typed Studio search match."""

    kind: Literal["artist", "project", "track", "memory", "lyrics"]
    """Catalog kind that matched."""
    id: UUID
    """Identifier of the matched artist, project, track, or memory."""
    title: str
    """Display title of the match."""
    snippet: str
    """At most 160 characters around the matching text."""
    artist_id: UUID | None
    """Related artist identifier when the result belongs to an artist."""
    project_id: UUID | None
    """Related project identifier when the result belongs to a project."""
    track_id: UUID | None
    """Related track identifier; lyric hits identify their track here and as id."""


class SearchResult(msgspec.Struct, kw_only=True):
    """Search results grouped in the fixed catalog-kind order."""

    hits: list[SearchHit]
    """Matches, grouped by artist, project, track, memory, then lyrics."""
    truncated_kinds: list[Literal["artist", "project", "track", "memory", "lyrics"]]
    """Kinds with more matches than the per-kind limit."""
    limit: int
    """Maximum results returned per kind."""
