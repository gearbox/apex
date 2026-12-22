"""Database models for the Media Project Studio (``src/studio``).

Graph::

    users ─┬─< studio_artists ─< studio_artist_memories   (CASCADE; composite FK keeps owner = artist's owner)
           ├─< library_projects ─1:1─ studio_project_profiles >── artist (NO ACTION)
           │                                   │ NO ACTION
           │                                   └─< studio_tracks ─┬─< studio_document_versions
           │                                            │            │      composite FKs (current_plan / current_lyrics)
           │                                            │            └─< studio_track_audio >── library_asset_holds
           │                                            └─────────────────┘ composite FK (current_audio) + (plan, lyrics) links
           └─< (every studio table also carries user_id / product_id)

    studio_track_audio ─< studio_audio_timelines   (CASCADE; current_timeline_id and parent_id are
                                                    composite same-audio FKs, NO ACTION)

    studio_tracks ─< studio_suno_generations ─< studio_suno_songs   (CASCADE; a generation's plan /
                                                    lyrics pins are ON DELETE SET NULL)

Design notes (see ``docs/contracts/studio-contract.md``):

* Versions are **immutable full snapshots** in a per-(track, kind) tree. The table has no
  ``updated_at``; the only mutation is deletion.
* Same-track integrity lives in the database: every cross-row pointer is a *composite* FK that
  includes ``track_id`` (``parent``, ``based_on_plan``, ``current_*``), so another track's version
  is unrepresentable. With MATCH SIMPLE a NULL pointer skips the check, which is intended.
* ``tracks -> profile`` and ``profile -> artist`` are NO ACTION (end-of-statement check), not
  RESTRICT: RESTRICT fires immediately and would make the user hard-delete cascade order-dependent.
* Version numbers come from per-track counters and are never reused (no ``max()+1``).
* ``studio_track_audio`` (S2a) is a track's numbered audio versions; each pins its library asset through
  ``hold_id`` (no ``asset_ref`` of its own) and may link the plan / lyrics version it realizes with
  composite ``(version, track_id)`` FKs, so another track's version is unrepresentable.
* ``studio_audio_timelines`` (S3a) are immutable realized timelines of an audio version, numbered
  from that version's own counter.
* ``studio_runs`` (planner runs, P2a) hangs off a track (``ON DELETE CASCADE``) and points at the
  versions it produced with ``ON DELETE SET NULL``. A run is terminal once: the CHECKs tie
  ``finished_at`` to the terminal statuses and a ``failed`` run to its ``error_code``.
* ``studio_suno_generations`` (S2b) is a Suno generation job: the request body is frozen in
  ``payload`` when it is accepted, and a worker submits and polls it. Its songs
  (``studio_suno_songs``) are candidates: nothing is downloaded until one is kept, and "kept" is
  **derived** by joining ``studio_track_audio`` on the Suno song id, never stored.
"""

from __future__ import annotations

from datetime import date, datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from src.core.enums import (
    AudioAnalysisSource,
    StudioDocumentKind,
    StudioDocumentOrigin,
    StudioFinalCutErrorCode,
    StudioFinalCutStatus,
    StudioMemoryOrigin,
    StudioMemoryStatus,
    StudioReleaseDestination,
    StudioReleaseKind,
    StudioRunKind,
    StudioRunStage,
    StudioRunStatus,
    StudioStoryboardOrigin,
    StudioTakeErrorCode,
    StudioTakeMode,
    StudioTakePromptSource,
    StudioTakeStatus,
    StudioTimelineOrigin,
    StudioTrackAudioOrigin,
    StudioUsageKind,
    SunoGenerationStatus,
    SunoSongStatus,
    SunoVoiceSource,
    VideoResolution,
)
from src.core.uid import new_id
from src.db.models.base import Base
from src.studio.constraints import (
    AUDIO_LABEL_MAX,
    MEMORY_IMAGE_MAX,
    MEMORY_THEME_MAX,
    MEMORY_TITLE_MAX,
    RELEASE_LABEL_MAX,
    RELEASE_NOTE_MAX,
    RELEASE_URL_MAX,
    SUNO_CLIP_TITLE_MAX,
    TRACK_CAPTION_MAX,
)

__all__ = [
    "CAST_PERFORMER_FK",
    "FINAL_CUT_HOLDER_KIND",
    "FINAL_CUT_HOLD_FK",
    "FINAL_CUT_REQUEST_USER_IDEMPOTENCY",
    "PROJECT_ARTWORK_HOLDER_KIND",
    "PROJECT_ARTWORK_HOLD_FK",
    "RUN_ONE_ACTIVE_PER_TRACK",
    "RUN_ONE_ACTIVE_PROMO",
    "RUN_ONE_ACTIVE_SHOT_PROMPT",
    "RUN_USER_IDEMPOTENCY",
    "SHOT_PICK_HOLDER_KIND",
    "SHOT_PICK_HOLD_FK",
    "SHOT_PICK_TAKE_FK",
    "STORYBOARD_PARENT_FK",
    "STORYBOARD_TIMELINE_FK",
    "SUNO_GENERATION_USER_IDEMPOTENCY",
    "SUNO_SONG_EXTERNAL_REF",
    "TAKE_REQUEST_USER_IDEMPOTENCY",
    "TIMELINE_PARENT_FK",
    "TRACK_ARTWORK_HOLDER_KIND",
    "TRACK_ARTWORK_HOLD_FK",
    "TRACK_AUDIO_CURRENT_STORYBOARD_FK",
    "TRACK_AUDIO_CURRENT_TIMELINE_FK",
    "TRACK_AUDIO_HOLDER_KIND",
    "TRACK_AUDIO_HOLD_FK",
    "TRACK_AUDIO_LYRICS_FK",
    "TRACK_AUDIO_PLAN_FK",
    "StudioArtist",
    "StudioArtistMemory",
    "StudioAudioTimeline",
    "StudioDocumentVersion",
    "StudioFinalCut",
    "StudioFinalCutRequest",
    "StudioProjectProfile",
    "StudioRun",
    "StudioShotPick",
    "StudioShotTake",
    "StudioStoryboard",
    "StudioSunoGeneration",
    "StudioSunoSong",
    "StudioTakeRequest",
    "StudioTrack",
    "StudioTrackAudio",
    "StudioTrackRelease",
    "StudioUsage",
]

CAST_PERFORMER_FK = "fk_studio_artists_performer"
"""The artist → cast member foreign key (``NO ACTION``). Its violation means "this member is an
artist's performer" (deleting a member) or "this member vanished" (linking one)."""
TRACK_AUDIO_HOLDER_KIND = "studio.track_audio"
"""``holder_kind`` of the library hold behind every track audio version (``holder_id`` = the row)."""
TRACK_AUDIO_HOLD_FK = "fk_studio_track_audio_hold"
"""The audio version → hold foreign key (``NO ACTION``): the hold cannot be deleted under its row."""
TRACK_AUDIO_PLAN_FK = "fk_studio_track_audio_plan_version"
TRACK_AUDIO_LYRICS_FK = "fk_studio_track_audio_lyrics_version"
"""The composite same-track foreign keys of the realized plan / lyrics links (``NO ACTION``): a
violation on a document-version delete means "an audio version realizes this version"."""
TRACK_AUDIO_CURRENT_TIMELINE_FK = "fk_studio_track_audio_current_timeline"
"""The audio version's current-timeline pointer (``NO ACTION``): violated by deleting the current
timeline, or by pointing at a timeline of another audio version (or one that is gone)."""
TIMELINE_PARENT_FK = "fk_studio_audio_timelines_parent"
"""A timeline's parent (``NO ACTION``): violated by deleting a timeline that has children."""
STORYBOARD_PARENT_FK = "fk_studio_storyboards_parent"
STORYBOARD_TIMELINE_FK = "fk_studio_storyboards_timeline"
TRACK_AUDIO_CURRENT_STORYBOARD_FK = "fk_studio_track_audio_current_storyboard"
TRACK_ARTWORK_HOLDER_KIND = "studio.track_artwork"
"""``holder_kind`` of the hold behind a track's artwork (``holder_id`` = the track)."""
PROJECT_ARTWORK_HOLDER_KIND = "studio.project_artwork"
"""``holder_kind`` of the hold behind a project's artwork (``holder_id`` = library project)."""
TRACK_ARTWORK_HOLD_FK = "fk_studio_tracks_artwork_hold"
PROJECT_ARTWORK_HOLD_FK = "fk_studio_project_profiles_artwork_hold"
RUN_ONE_ACTIVE_PER_TRACK = "uq_studio_runs_one_active_per_track"
"""Partial unique index: at most one queued/running run per track, except ``shot_prompt`` and
``promo``. Those kinds have their own per-track active indexes. The authority for 409."""
RUN_ONE_ACTIVE_SHOT_PROMPT = "uq_studio_runs_one_active_shot_prompt"
"""Partial unique index: at most one queued/running ``shot_prompt`` run per ``(track, storyboard,
shot)``. Such runs do not hold the track (``RUN_ONE_ACTIVE_PER_TRACK`` leaves them out)."""
RUN_ONE_ACTIVE_PROMO = "uq_studio_runs_one_active_promo"
"""Partial unique index: at most one queued/running promo run per track."""
RUN_USER_IDEMPOTENCY = "uq_studio_runs_user_idempotency"
"""``UNIQUE (user_id, idempotency_key)``: a replayed submit is the same run."""
SUNO_GENERATION_USER_IDEMPOTENCY = "uq_studio_suno_generations_user_idempotency"
"""``UNIQUE (user_id, idempotency_key)``: a replayed submit is the same generation."""
SUNO_SONG_EXTERNAL_REF = "uq_studio_suno_songs_owner_external_ref"
"""One row per Suno song and owner: a violation means a submit wrote its songs twice."""
TAKE_REQUEST_USER_IDEMPOTENCY = "uq_studio_take_requests_user_idempotency"
"""``UNIQUE (user_id, idempotency_key)``: a replayed render request is the same request."""
SHOT_PICK_HOLDER_KIND = "studio.shot_pick"
"""``holder_kind`` of the library hold behind every shot pick (``holder_id`` = the pick row)."""
SHOT_PICK_HOLD_FK = "fk_studio_shot_picks_hold"
"""The pick → hold foreign key (``NO ACTION``): the hold cannot be deleted under its pick."""
SHOT_PICK_TAKE_FK = "fk_studio_shot_picks_take"
"""The pick → take foreign key (``NO ACTION``): a picked take cannot be deleted while picked."""
FINAL_CUT_HOLDER_KIND = "studio.final_cut"
"""``holder_kind`` of the library hold behind a completed final cut (``holder_id`` = the cut)."""
FINAL_CUT_HOLD_FK = "fk_studio_final_cuts_hold"
"""The cut → hold foreign key (``NO ACTION``): the hold cannot be deleted under its cut."""
FINAL_CUT_REQUEST_USER_IDEMPOTENCY = "uq_studio_final_cut_requests_user_idempotency"
"""``UNIQUE (user_id, idempotency_key)``: a replayed final-cut request is the same request."""


def _in_list(column: str, members: type[StrEnum]) -> str:
    """Render ``column IN ('a', 'b')`` from a StrEnum's wire values."""
    rendered = ", ".join(f"'{member.value}'" for member in members)
    return f"{column} IN ({rendered})"


def _created_at() -> Mapped[datetime]:
    return mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
    )


def _updated_at() -> Mapped[datetime]:
    return mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
        onupdate=text("CURRENT_TIMESTAMP"),
    )


class StudioArtist(Base):
    """A reusable artist persona. Mutable; versions of plans do not snapshot it (P2 snapshots per run)."""

    __tablename__ = "studio_artists"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=new_id)
    product_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )

    name: Mapped[str] = mapped_column(String(100), nullable=False)
    persona: Mapped[str | None] = mapped_column(Text, nullable=True)
    voice_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    default_language: Mapped[str | None] = mapped_column(String(35), nullable=True)
    aesthetic_references: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default=text("'{}'")
    )
    """Planner-only context. Never exported."""
    style_tags: Mapped[list[str]] = mapped_column(
        ARRAY(String(1000)), nullable=False, server_default=text("'{}'")
    )
    """Exportable: merged into the Suno Style field after the plan's own tags."""
    global_avoid: Mapped[list[str]] = mapped_column(
        ARRAY(String(1000)), nullable=False, server_default=text("'{}'")
    )
    """Exportable: merged into the Suno Exclude field after the plan's own avoid list."""
    performer_cast_member_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), nullable=True
    )
    """Optional link to the cast member who performs this artist (S1-P3). The FK is composite
    (see ``__table_args__``): it also pins ``user_id`` / ``product_id``. ``NO ACTION``: deleting the
    member is refused (409), never silently unlinked."""
    suno_voice_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    """The Suno voice every generation of this artist uses unless the request says otherwise
    (S2b, SG-3). Only its format is checked: Suno decides at generation, and a voice can be
    deleted on suno.com at any time. Never given to the planner or a renderer."""

    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()

    __table_args__ = (
        CheckConstraint(
            "suno_voice_id ~ '^[A-Za-z0-9-]{1,64}$'", name="ck_studio_artists_suno_voice_id"
        ),
        ForeignKeyConstraint(
            ["performer_cast_member_id", "user_id", "product_id"],
            [
                "studio_cast_members.id",
                "studio_cast_members.user_id",
                "studio_cast_members.product_id",
            ],
            name=CAST_PERFORMER_FK,
            ondelete="NO ACTION",
        ),
        Index(
            "ix_studio_artists_performer",
            "performer_cast_member_id",
            postgresql_where=text("performer_cast_member_id IS NOT NULL"),
        ),
        Index(
            "uq_studio_artists_owner_name",
            "product_id",
            "user_id",
            text("lower(name)"),
            unique=True,
        ),
        Index("ix_studio_artists_owner_created", "user_id", "product_id", "created_at", "id"),
        # The target of ``fk_studio_artist_memories_artist_owner`` (and of any later per-artist
        # table that must carry the artist's owner): ``id`` alone is already unique, the
        # constraint exists because a composite FK needs a unique key over exactly its columns.
        UniqueConstraint("id", "user_id", "product_id", name="uq_studio_artists_id_owner"),
    )

    def __repr__(self) -> str:
        return f"<StudioArtist {self.id} user={self.user_id}>"


class StudioArtistMemory(Base):
    """One episode of an artist's (fictional) life, used by planner runs as inspiration (P2b).

    Mutable, like the artist it belongs to. It carries its own ``user_id`` / ``product_id`` like
    every other studio table, so every repository query scopes the row itself (a caller that passes
    an unchecked ``artist_id`` reads nothing of another tenant's). The composite FK
    ``(artist_id, user_id, product_id) -> studio_artists (id, user_id, product_id)`` makes a memory
    whose owner differs from its artist's owner unrepresentable. A user hard-delete reaches a
    memory by two cascade paths (``users -> memories`` and ``users -> artists -> memories``);
    both delete the same row. Planner runs copy the text they use into their snapshot (P2-M4), so
    editing or deleting a memory never changes a run that has started. Lock order: artist, then
    memory.
    """

    __tablename__ = "studio_artist_memories"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=new_id)
    product_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    # Indexed: the users ON DELETE CASCADE finds this table's rows by user_id.
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    artist_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    """The FK is composite (see ``__table_args__``): it also pins ``user_id`` / ``product_id``."""
    title: Mapped[str] = mapped_column(String(MEMORY_TITLE_MAX), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    """At most ``MEMORY_BODY_MAX`` characters, enforced by the service (the column is ``text``)."""
    occurred_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    """A fictional date. The diary order (``GET .../memories``) and the selection order use it."""
    themes: Mapped[list[str]] = mapped_column(
        ARRAY(String(MEMORY_THEME_MAX)), nullable=False, server_default=text("'{}'")
    )
    imagery: Mapped[list[str]] = mapped_column(
        ARRAY(String(MEMORY_IMAGE_MAX)), nullable=False, server_default=text("'{}'")
    )
    salience: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default=text("3"))
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default=StudioMemoryStatus.ACTIVE.value
    )
    origin: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default=StudioMemoryOrigin.USER.value
    )

    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()

    __table_args__ = (
        # The memory's owner and product ARE its artist's: a mismatch is unrepresentable.
        ForeignKeyConstraint(
            ["artist_id", "user_id", "product_id"],
            ["studio_artists.id", "studio_artists.user_id", "studio_artists.product_id"],
            name="fk_studio_artist_memories_artist_owner",
            ondelete="CASCADE",
        ),
        CheckConstraint("salience BETWEEN 1 AND 5", name="ck_studio_artist_memories_salience"),
        CheckConstraint(
            _in_list("status", StudioMemoryStatus), name="ck_studio_artist_memories_status"
        ),
        CheckConstraint(
            _in_list("origin", StudioMemoryOrigin), name="ck_studio_artist_memories_origin"
        ),
        # The list, in diary order (D18): the episode date (undated last), then newest written.
        Index(
            "ix_studio_artist_memories_list",
            "artist_id",
            "status",
            text("occurred_on DESC NULLS LAST"),
            text("created_at DESC"),
            text("id DESC"),
        ),
        # Selection (P2-M2): active memories by salience, then recency (undated last), then id.
        Index(
            "ix_studio_artist_memories_selection",
            "artist_id",
            text("salience DESC"),
            text("occurred_on DESC NULLS LAST"),
            "id",
            postgresql_where=text("status = 'active'"),
        ),
    )

    def __repr__(self) -> str:
        return f"<StudioArtistMemory {self.id} artist={self.artist_id}>"


class StudioProjectProfile(Base):
    """Studio extension of a ``LibraryProject`` (1:1, the PK *is* the library project id)."""

    __tablename__ = "studio_project_profiles"

    library_project_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("library_projects.id", ondelete="CASCADE"),
        primary_key=True,
    )
    product_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    artist_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("studio_artists.id"),  # NO ACTION: the 409 artist_in_use backstop
        nullable=True,
        index=True,
    )
    release_kind: Mapped[str] = mapped_column(String(10), nullable=False)
    concept: Mapped[str | None] = mapped_column(Text, nullable=True)
    artwork_hold_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("library_asset_holds.id", name=PROJECT_ARTWORK_HOLD_FK, ondelete="NO ACTION"),
        nullable=True,
    )

    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()

    __table_args__ = (
        UniqueConstraint("artwork_hold_id", name="uq_studio_project_profiles_artwork_hold"),
        CheckConstraint(
            _in_list("release_kind", StudioReleaseKind),
            name="ck_studio_project_profiles_release_kind",
        ),
        Index(
            "ix_studio_project_profiles_owner_created",
            "user_id",
            "product_id",
            "created_at",
            "library_project_id",
        ),
    )

    def __repr__(self) -> str:
        return f"<StudioProjectProfile {self.library_project_id} user={self.user_id}>"


class StudioTrack(Base):
    """One track of a studio project, with its current (plan, lyrics) pair."""

    __tablename__ = "studio_tracks"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=new_id)
    product_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    # Indexed: the users ON DELETE CASCADE finds this table's rows by user_id.
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    library_project_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("studio_project_profiles.library_project_id"),  # NO ACTION backstop
        nullable=False,
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    caption: Mapped[str | None] = mapped_column(String(TRACK_CAPTION_MAX), nullable=True)
    story: Mapped[str | None] = mapped_column(Text, nullable=True)
    """The service enforces ``TRACK_STORY_MAX`` after normalization."""
    artwork_hold_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("library_asset_holds.id", name=TRACK_ARTWORK_HOLD_FK, ondelete="NO ACTION"),
        nullable=True,
    )

    next_plan_version_number: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("1")
    )
    next_lyrics_version_number: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("1")
    )

    next_audio_version_number: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("1")
    )

    current_plan_version_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), nullable=True
    )
    current_lyrics_version_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), nullable=True
    )
    current_audio_version_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), nullable=True
    )

    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()

    __table_args__ = (
        UniqueConstraint("artwork_hold_id", name="uq_studio_tracks_artwork_hold"),
        # The target of the audio versions' composite owner FK (S2a).
        UniqueConstraint("id", "user_id", "product_id", name="uq_studio_tracks_id_owner"),
        UniqueConstraint(
            "library_project_id",
            "position",
            name="uq_studio_tracks_project_position",
            deferrable=True,
            initially="DEFERRED",
        ),
        CheckConstraint("position >= 0", name="ck_studio_tracks_position"),
        CheckConstraint(
            "current_lyrics_version_id IS NULL OR current_plan_version_id IS NOT NULL",
            name="ck_studio_tracks_lyrics_need_plan",
        ),
        # Composite so the pointed-to version must belong to *this* track.
        ForeignKeyConstraint(
            ["current_plan_version_id", "id"],
            ["studio_document_versions.id", "studio_document_versions.track_id"],
            name="fk_studio_tracks_current_plan_version",
            use_alter=True,
        ),
        ForeignKeyConstraint(
            ["current_lyrics_version_id", "id"],
            ["studio_document_versions.id", "studio_document_versions.track_id"],
            name="fk_studio_tracks_current_lyrics_version",
            use_alter=True,
        ),
        ForeignKeyConstraint(
            ["current_audio_version_id", "id"],
            ["studio_track_audio.id", "studio_track_audio.track_id"],
            name="fk_studio_tracks_current_audio_version",
            use_alter=True,
        ),
    )

    def __repr__(self) -> str:
        return f"<StudioTrack {self.id} project={self.library_project_id} pos={self.position}>"


class StudioTrackAudio(Base):
    """A numbered audio version of a track; pins its library asset through ``hold_id`` (S2a).

    The asset lives only on the hold row (``library_asset_holds``): the row stores no
    ``asset_ref`` of its own, so there is one source of truth and the asset is read through a join.
    ``hold_id`` is ``NOT NULL UNIQUE``: "every audio version is pinned" is a database invariant.
    The asset is **immutable** (a new file is a new version); ``label`` and the two realized-
    version links are editable.

    The links name the plan / lyrics version this audio *realizes* and are composite FKs with
    ``track_id``, so another track's version is unrepresentable (the service checks first for the
    typed ``404`` / ``422``; the keys are the backstop). They are ``NO ACTION``: deleting a
    realized version is refused (``409 version_has_audio``).

    ``external_provider`` / ``external_ref`` name what an imported version came from (the Suno
    song id), set exactly when ``origin = 'suno'``. The import looks a user's versions up by them
    to reuse the stored file instead of downloading it again.
    """

    __tablename__ = "studio_track_audio"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=new_id)
    product_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    # Indexed: the users ON DELETE CASCADE finds this table's rows by user_id.
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    track_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    """The FK is composite (see ``__table_args__``): it also pins ``user_id`` / ``product_id``."""
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    label: Mapped[str | None] = mapped_column(String(AUDIO_LABEL_MAX), nullable=True)
    origin: Mapped[str] = mapped_column(String(10), nullable=False)
    hold_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("library_asset_holds.id", name=TRACK_AUDIO_HOLD_FK, ondelete="NO ACTION"),
        nullable=False,
        unique=True,
    )
    plan_version_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    lyrics_version_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    """A snapshot of the asset's duration at attach time (the asset is immutable)."""
    external_provider: Mapped[str | None] = mapped_column(String(16), nullable=True)
    external_ref: Mapped[str | None] = mapped_column(String(64), nullable=True)

    next_timeline_number: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("1")
    )
    """The counter of this audio version's timeline numbers (never reused; S3a)."""
    current_timeline_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    """The current timeline: a composite ``(current_timeline_id, id)`` FK, so it can only name a
    timeline of **this** audio version."""
    next_storyboard_number: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("1")
    )
    current_storyboard_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    analysis_source: Mapped[str | None] = mapped_column(String(10), nullable=True)
    """The analysis the user chose for this audio (``suno`` / ``apex``); ``NULL`` = automatic.
    ``read_audio_analysis`` is the one reader that honours it."""

    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()

    __table_args__ = (
        ForeignKeyConstraint(
            ["track_id", "user_id", "product_id"],
            ["studio_tracks.id", "studio_tracks.user_id", "studio_tracks.product_id"],
            name="fk_studio_track_audio_track_owner",
            ondelete="CASCADE",
        ),
        UniqueConstraint("track_id", "version_number", name="uq_studio_track_audio_number"),
        # The target of the track's current-audio pointer (composite, so it is the same track's).
        UniqueConstraint("id", "track_id", name="uq_studio_track_audio_id_track"),
        # The target of the shot takes' and picks' composite owner FKs (S4b).
        UniqueConstraint("id", "user_id", "product_id", name="uq_studio_track_audio_id_owner"),
        ForeignKeyConstraint(
            ["plan_version_id", "track_id"],
            ["studio_document_versions.id", "studio_document_versions.track_id"],
            name=TRACK_AUDIO_PLAN_FK,
        ),
        ForeignKeyConstraint(
            ["lyrics_version_id", "track_id"],
            ["studio_document_versions.id", "studio_document_versions.track_id"],
            name=TRACK_AUDIO_LYRICS_FK,
        ),
        CheckConstraint(
            _in_list("analysis_source", AudioAnalysisSource),
            name="ck_studio_track_audio_analysis_source",
        ),
        CheckConstraint("version_number >= 1", name="ck_studio_track_audio_number"),
        CheckConstraint("duration_ms > 0", name="ck_studio_track_audio_duration"),
        CheckConstraint(
            "lyrics_version_id IS NULL OR plan_version_id IS NOT NULL",
            name="ck_studio_track_audio_lyrics_need_plan",
        ),
        CheckConstraint(
            _in_list("origin", StudioTrackAudioOrigin), name="ck_studio_track_audio_origin"
        ),
        CheckConstraint(
            f"(origin = '{StudioTrackAudioOrigin.SUNO.value}') = (external_provider IS NOT NULL)"
            " AND (external_provider IS NULL) = (external_ref IS NULL)",
            name="ck_studio_track_audio_external",
        ),
        Index(
            "ix_studio_track_audio_external",
            "user_id",
            "product_id",
            "external_provider",
            "external_ref",
            postgresql_where=text("external_ref IS NOT NULL"),
        ),
        Index(
            "ix_studio_track_audio_plan_version",
            "plan_version_id",
            postgresql_where=text("plan_version_id IS NOT NULL"),
        ),
        Index(
            "ix_studio_track_audio_lyrics_version",
            "lyrics_version_id",
            postgresql_where=text("lyrics_version_id IS NOT NULL"),
        ),
        ForeignKeyConstraint(
            ["current_timeline_id", "id"],
            ["studio_audio_timelines.id", "studio_audio_timelines.audio_version_id"],
            name=TRACK_AUDIO_CURRENT_TIMELINE_FK,
            use_alter=True,
        ),
        ForeignKeyConstraint(
            ["current_storyboard_id", "id"],
            ["studio_storyboards.id", "studio_storyboards.audio_version_id"],
            name=TRACK_AUDIO_CURRENT_STORYBOARD_FK,
            use_alter=True,
        ),
    )

    def __repr__(self) -> str:
        return f"<StudioTrackAudio {self.id} track={self.track_id} v{self.version_number}>"


class StudioTrackRelease(Base):
    """A destination where a track was released, optionally naming the published audio.

    The owner FK cascades with the track, so release records disappear with their track. The
    composite audio FK requires a linked version to belong to that same track. It is NO ACTION,
    checked at statement end: deleting a track can cascade away both releases and audio without
    making cascade row order observable, while deleting only a referenced audio version is
    refused.
    """

    __tablename__ = "studio_track_releases"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=new_id)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    product_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    track_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    destination: Mapped[str] = mapped_column(String(16), nullable=False)
    label: Mapped[str | None] = mapped_column(String(RELEASE_LABEL_MAX), nullable=True)
    url: Mapped[str | None] = mapped_column(String(RELEASE_URL_MAX), nullable=True)
    released_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    audio_version_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    external_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    note: Mapped[str | None] = mapped_column(String(RELEASE_NOTE_MAX), nullable=True)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()

    __table_args__ = (
        ForeignKeyConstraint(
            ["track_id", "user_id", "product_id"],
            ["studio_tracks.id", "studio_tracks.user_id", "studio_tracks.product_id"],
            name="fk_studio_track_releases_track_owner",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["audio_version_id", "track_id"],
            ["studio_track_audio.id", "studio_track_audio.track_id"],
            name="fk_studio_track_releases_audio_version",
            ondelete="NO ACTION",
        ),
        CheckConstraint(
            _in_list("destination", StudioReleaseDestination),
            name="ck_studio_track_releases_destination",
        ),
        CheckConstraint(
            "destination <> 'offline' OR url IS NULL",
            name="ck_studio_track_releases_offline_url",
        ),
        CheckConstraint(
            "destination = 'offline' OR url IS NOT NULL",
            name="ck_studio_track_releases_online_url",
        ),
        CheckConstraint(
            "destination NOT IN ('other', 'offline') OR label IS NOT NULL",
            name="ck_studio_track_releases_label_required",
        ),
        Index(
            "uq_studio_track_releases_url",
            "track_id",
            "destination",
            "url",
            unique=True,
            postgresql_where=text("url IS NOT NULL"),
        ),
        Index("ix_studio_track_releases_track_id", "track_id"),
        Index(
            "ix_studio_track_releases_owner_order",
            "user_id",
            "product_id",
            released_on.desc().nulls_last(),
            created_at.desc(),
            id.desc(),
        ),
    )

    def __repr__(self) -> str:
        return f"<StudioTrackRelease {self.id} track={self.track_id} {self.destination}>"


class StudioAudioTimeline(Base):
    """An immutable snapshot of one audio version's realized timeline (S3a).

    Numbered per **audio version** from ``studio_track_audio.next_timeline_number`` and arranged in
    a parent tree, like document versions; the only mutation is deletion. ``content`` is the
    ``TimelineDocument`` JSONB (``src/studio/timeline.py``); it names no plan or lyrics version,
    because those are the audio version's links, which freeze once it has a timeline.
    ``is_complete`` is computed once at write time: all of its inputs are immutable from then on.

    The composite owner FK ties the row's ``user_id`` / ``product_id`` to its track, and
    ``(audio_version_id, track_id)`` to an audio version of that track (``CASCADE``: an audio
    delete takes its timelines with it). The parent FK is ``NO ACTION`` (checked at the end of the
    statement), so one parent cannot be deleted on its own while a whole cascade can.
    """

    __tablename__ = "studio_audio_timelines"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=new_id)
    product_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    # Indexed: the users ON DELETE CASCADE finds this table's rows by user_id.
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # Indexed: the studio_tracks cascade of the composite owner FK finds rows by track_id.
    track_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False, index=True)
    """The FKs are composite (see ``__table_args__``)."""
    audio_version_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    parent_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    origin: Mapped[str] = mapped_column(String(10), nullable=False)
    schema_version: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    content: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    is_complete: Mapped[bool] = mapped_column(Boolean, nullable=False)

    created_at: Mapped[datetime] = _created_at()

    __table_args__ = (
        ForeignKeyConstraint(
            ["track_id", "user_id", "product_id"],
            ["studio_tracks.id", "studio_tracks.user_id", "studio_tracks.product_id"],
            name="fk_studio_audio_timelines_track_owner",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["audio_version_id", "track_id"],
            ["studio_track_audio.id", "studio_track_audio.track_id"],
            name="fk_studio_audio_timelines_audio",
            ondelete="CASCADE",
        ),
        # The target of the parent FK and of the audio version's current pointer.
        UniqueConstraint("id", "audio_version_id", name="uq_studio_audio_timelines_id_audio"),
        ForeignKeyConstraint(
            ["parent_id", "audio_version_id"],
            ["studio_audio_timelines.id", "studio_audio_timelines.audio_version_id"],
            name=TIMELINE_PARENT_FK,
        ),
        UniqueConstraint(
            "audio_version_id", "version_number", name="uq_studio_audio_timelines_number"
        ),
        # Natural idempotency: an identical sibling is the same version. NULLS NOT DISTINCT makes
        # root versions (parent NULL) collide too.
        UniqueConstraint(
            "audio_version_id",
            "parent_id",
            "content_hash",
            name="uq_studio_audio_timelines_content",
            postgresql_nulls_not_distinct=True,
        ),
        CheckConstraint("version_number >= 1", name="ck_studio_audio_timelines_number"),
        CheckConstraint(
            _in_list("origin", StudioTimelineOrigin), name="ck_studio_audio_timelines_origin"
        ),
        Index(
            "ix_studio_audio_timelines_list",
            "audio_version_id",
            text("version_number DESC"),
        ),
    )

    def __repr__(self) -> str:
        return (
            f"<StudioAudioTimeline {self.id} audio={self.audio_version_id} v{self.version_number}>"
        )


class StudioStoryboard(Base):
    """An immutable shot list for an audio version and one of its complete timelines."""

    __tablename__ = "studio_storyboards"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=new_id)
    product_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    # Indexed: the users ON DELETE CASCADE finds this table's rows by user_id.
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # Indexed: the studio_tracks cascade of the composite owner FK finds rows by track_id.
    track_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False, index=True)
    """The FKs are composite (see ``__table_args__``)."""
    audio_version_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    timeline_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    parent_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    origin: Mapped[str] = mapped_column(String(10), nullable=False)
    schema_version: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    content: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    is_complete: Mapped[bool] = mapped_column(Boolean, nullable=False)

    created_at: Mapped[datetime] = _created_at()

    __table_args__ = (
        ForeignKeyConstraint(
            ["track_id", "user_id", "product_id"],
            ["studio_tracks.id", "studio_tracks.user_id", "studio_tracks.product_id"],
            name="fk_studio_storyboards_track_owner",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["audio_version_id", "track_id"],
            ["studio_track_audio.id", "studio_track_audio.track_id"],
            name="fk_studio_storyboards_audio",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["timeline_id", "audio_version_id"],
            ["studio_audio_timelines.id", "studio_audio_timelines.audio_version_id"],
            name=STORYBOARD_TIMELINE_FK,
            ondelete="NO ACTION",
        ),
        Index("ix_studio_storyboards_timeline", "timeline_id"),
        # The target of the parent FK and of the audio version's current pointer.
        UniqueConstraint("id", "audio_version_id", name="uq_studio_storyboards_id_audio"),
        ForeignKeyConstraint(
            ["parent_id", "audio_version_id"],
            ["studio_storyboards.id", "studio_storyboards.audio_version_id"],
            name=STORYBOARD_PARENT_FK,
        ),
        UniqueConstraint("audio_version_id", "version_number", name="uq_studio_storyboards_number"),
        # Natural idempotency: an identical sibling is the same version. NULLS NOT DISTINCT makes
        # root versions (parent NULL) collide too.
        UniqueConstraint(
            "audio_version_id",
            "parent_id",
            "content_hash",
            name="uq_studio_storyboards_content",
            postgresql_nulls_not_distinct=True,
        ),
        CheckConstraint("version_number >= 1", name="ck_studio_storyboards_number"),
        CheckConstraint(
            _in_list("origin", StudioStoryboardOrigin), name="ck_studio_storyboards_origin"
        ),
        Index(
            "ix_studio_storyboards_list",
            "audio_version_id",
            text("version_number DESC"),
        ),
    )

    def __repr__(self) -> str:
        return f"<StudioStoryboard {self.id} audio={self.audio_version_id} v{self.version_number}>"


class StudioTakeRequest(Base):
    """One render request, including an empty result, retained for idempotent replay (S4b).

    There is no retention job: keeping this row is what reserves the key after its takes are
    deleted or its storyboard is gone. ``storyboard_id`` is provenance only and deliberately has
    no foreign key. The unique owner/key constraint is the serialization point for concurrent
    submissions.
    """

    __tablename__ = "studio_take_requests"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=new_id)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    product_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    storyboard_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    created_at: Mapped[datetime] = _created_at()

    __table_args__ = (
        UniqueConstraint("user_id", "idempotency_key", name=TAKE_REQUEST_USER_IDEMPOTENCY),
    )


class StudioFinalCutRequest(Base):
    """One accepted final-cut request and the cut it answered with.

    Keys cascade with their cut so a retry after cut deletion can create a new cut.
    """

    __tablename__ = "studio_final_cut_requests"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=new_id)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    product_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    final_cut_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("studio_final_cuts.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    created_at: Mapped[datetime] = _created_at()

    __table_args__ = (
        UniqueConstraint("user_id", "idempotency_key", name=FINAL_CUT_REQUEST_USER_IDEMPOTENCY),
    )


class StudioShotTake(Base):
    """One take of a storyboard shot: a Wan video generation built from the shot (S4b).

    A take belongs to an **audio version and a shot id**, not to a storyboard version, and records
    the ``fingerprint`` of what it was rendered from (S4b-1): any storyboard version of that audio
    whose shot has the same id and fingerprint can use it. ``storyboard_id`` is provenance only.

    The row owns three states only (S4b-6): ``queued`` (no job; the submitter worker has not sent
    it yet), ``submitted`` (``job_id`` is set) and ``failed`` (before a job existed). Everything
    after ``submitted`` is the **job's** status, read through the join and never copied here. The
    job is linked ``ON DELETE SET NULL``: a take whose job was deleted through the library reads
    as expired.

    ``prompt`` is the exact text sent and is user content: never logged. ``reference_ids`` are the
    cast references chosen when the take was queued, in the order the prompt names them
    ("Image 1-3 are ..."): the submitter re-resolves them, in this order, when it sends the take.
    ``attempts`` counts the submitter's claims (the claim generation its guarded updates compare).
    """

    __tablename__ = "studio_shot_takes"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=new_id)
    product_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    # Indexed: the users ON DELETE CASCADE finds this table's rows by user_id.
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    audio_version_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    """The FK is composite (see ``__table_args__``): it also pins ``user_id`` / ``product_id``."""
    shot_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    storyboard_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey(
            "studio_storyboards.id", name="fk_studio_shot_takes_storyboard", ondelete="SET NULL"
        ),
        nullable=True,
    )
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)

    status: Mapped[str] = mapped_column(String(12), nullable=False)
    job_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("generation_jobs.id", name="fk_studio_shot_takes_job", ondelete="SET NULL"),
        nullable=True,
    )
    error_code: Mapped[str | None] = mapped_column(String(60), nullable=True)

    mode: Mapped[str] = mapped_column(String(8), nullable=False)
    prompt: Mapped[str] = mapped_column(Text, nullable=False)
    prompt_source: Mapped[str] = mapped_column(String(10), nullable=False)
    reference_ids: Mapped[list[UUID]] = mapped_column(
        ARRAY(PG_UUID(as_uuid=True)), nullable=False, server_default=text("'{}'::uuid[]")
    )
    reference_count: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    duration_s: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    resolution: Mapped[str] = mapped_column(String(8), nullable=False)
    aspect_ratio: Mapped[str] = mapped_column(String(8), nullable=False)
    quoted_tokens: Mapped[int] = mapped_column(Integer, nullable=False)

    attempts: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default=text("0"))
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("CURRENT_TIMESTAMP")
    )
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    request_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("studio_take_requests.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()

    __table_args__ = (
        ForeignKeyConstraint(
            ["audio_version_id", "user_id", "product_id"],
            [
                "studio_track_audio.id",
                "studio_track_audio.user_id",
                "studio_track_audio.product_id",
            ],
            name="fk_studio_shot_takes_audio_owner",
            ondelete="CASCADE",
        ),
        UniqueConstraint("request_id", "shot_id", name="uq_studio_shot_takes_request_shot"),
        # The target of a pick's composite FK: a pick names a take of its own audio and shot.
        UniqueConstraint(
            "id", "audio_version_id", "shot_id", name="uq_studio_shot_takes_id_audio_shot"
        ),
        CheckConstraint(_in_list("status", StudioTakeStatus), name="ck_studio_shot_takes_status"),
        CheckConstraint(_in_list("mode", StudioTakeMode), name="ck_studio_shot_takes_mode"),
        CheckConstraint(
            _in_list("resolution", VideoResolution), name="ck_studio_shot_takes_resolution"
        ),
        CheckConstraint(
            _in_list("prompt_source", StudioTakePromptSource),
            name="ck_studio_shot_takes_prompt_source",
        ),
        CheckConstraint(
            "error_code IS NULL OR " + _in_list("error_code", StudioTakeErrorCode),
            name="ck_studio_shot_takes_error_code_value",
        ),
        CheckConstraint(
            "char_length(prompt) BETWEEN 1 AND 4096", name="ck_studio_shot_takes_prompt_length"
        ),
        CheckConstraint(
            "reference_count BETWEEN 0 AND 8", name="ck_studio_shot_takes_reference_count"
        ),
        CheckConstraint(
            "cardinality(reference_ids) = reference_count",
            name="ck_studio_shot_takes_reference_ids",
        ),
        CheckConstraint("duration_s > 0", name="ck_studio_shot_takes_duration"),
        CheckConstraint("quoted_tokens >= 0", name="ck_studio_shot_takes_quoted_tokens"),
        CheckConstraint("attempts >= 0", name="ck_studio_shot_takes_attempts"),
        CheckConstraint(
            "(mode = 't2v') = (reference_count = 0)", name="ck_studio_shot_takes_mode_refs"
        ),
        # A job is linked once the take is sent. It may vanish later (SET NULL), so a submitted
        # take without one stays valid; a queued or failed take never had one.
        CheckConstraint(
            "status NOT IN ('queued', 'failed') OR job_id IS NULL",
            name="ck_studio_shot_takes_job_by_status",
        ),
        CheckConstraint(
            "(status = 'failed') = (error_code IS NOT NULL)", name="ck_studio_shot_takes_error_code"
        ),
        # The submitter's claim: due queued takes, oldest first.
        Index(
            "ix_studio_shot_takes_due",
            "next_attempt_at",
            postgresql_where=text("status = 'queued'"),
        ),
        # The per-user in-flight count and the queue limit.
        Index(
            "ix_studio_shot_takes_active_owner",
            "user_id",
            "product_id",
            postgresql_where=text("status IN ('queued', 'submitted')"),
        ),
        Index(
            "ix_studio_shot_takes_shot",
            "audio_version_id",
            "shot_id",
            text("created_at DESC"),
        ),
        # A job belongs to at most one take; the SET NULL cascade and the joins find it here.
        Index(
            "uq_studio_shot_takes_job",
            "job_id",
            unique=True,
            postgresql_where=text("job_id IS NOT NULL"),
        ),
        Index(
            "ix_studio_shot_takes_storyboard",
            "storyboard_id",
            postgresql_where=text("storyboard_id IS NOT NULL"),
        ),
    )

    def __repr__(self) -> str:
        return f"<StudioShotTake {self.id} audio={self.audio_version_id} {self.status}>"


class StudioShotPick(Base):
    """The take chosen for a shot of an audio version (S4b-12): one per ``(audio, shot)``.

    A pick holds the take's output file against retention through ``hold_id`` (the library's own
    pin, ``holder_kind = SHOT_PICK_HOLDER_KIND``), so **every path that removes a pick releases its
    hold** in the same transaction: unpick, re-pick, an audio or a track delete. The take key is
    ``NO ACTION``: a picked take cannot be deleted. The audio cascade removes takes and picks in one
    statement, and the service releases the holds first or in the same transaction (a cascade runs
    no Python).
    """

    __tablename__ = "studio_shot_picks"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=new_id)
    product_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    audio_version_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    shot_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    take_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    """The FK is composite (see ``__table_args__``): the take is this audio's and this shot's."""
    hold_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("library_asset_holds.id", name=SHOT_PICK_HOLD_FK, ondelete="NO ACTION"),
        nullable=False,
        unique=True,
    )
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()

    __table_args__ = (
        ForeignKeyConstraint(
            ["audio_version_id", "user_id", "product_id"],
            [
                "studio_track_audio.id",
                "studio_track_audio.user_id",
                "studio_track_audio.product_id",
            ],
            name="fk_studio_shot_picks_audio_owner",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["take_id", "audio_version_id", "shot_id"],
            [
                "studio_shot_takes.id",
                "studio_shot_takes.audio_version_id",
                "studio_shot_takes.shot_id",
            ],
            name=SHOT_PICK_TAKE_FK,
            ondelete="NO ACTION",
        ),
        UniqueConstraint("audio_version_id", "shot_id", name="uq_studio_shot_picks_shot"),
        # The take delete checks it for a pick; so does the audio cascade.
        Index("ix_studio_shot_picks_take", "take_id"),
    )

    def __repr__(self) -> str:
        return f"<StudioShotPick {self.id} audio={self.audio_version_id} shot={self.shot_id}>"


class StudioDocumentVersion(Base):
    """An immutable snapshot of a track's plan or lyrics document."""

    __tablename__ = "studio_document_versions"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=new_id)
    product_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    # Indexed: the users ON DELETE CASCADE finds this table's rows by user_id.
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    track_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("studio_tracks.id", ondelete="CASCADE"),
        nullable=False,
    )
    kind: Mapped[str] = mapped_column(String(10), nullable=False)
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    parent_version_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    based_on_plan_version_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), nullable=True
    )
    schema_version: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    origin: Mapped[str] = mapped_column(String(10), nullable=False)
    content: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)

    created_at: Mapped[datetime] = _created_at()

    __table_args__ = (
        UniqueConstraint(
            "track_id", "kind", "version_number", name="uq_studio_doc_versions_number"
        ),
        # Targets of the composite FKs (this table's own and studio_tracks').
        UniqueConstraint("id", "track_id", name="uq_studio_doc_versions_id_track"),
        UniqueConstraint("id", "track_id", "kind", name="uq_studio_doc_versions_id_track_kind"),
        # Natural idempotency: an identical sibling is the same version. NULLS NOT DISTINCT makes
        # root versions (parent NULL) collide too — without it replay of a root create breaks.
        UniqueConstraint(
            "track_id",
            "kind",
            "parent_version_id",
            "content_hash",
            name="uq_studio_doc_versions_sibling_content",
            postgresql_nulls_not_distinct=True,
        ),
        ForeignKeyConstraint(
            ["parent_version_id", "track_id", "kind"],
            [
                "studio_document_versions.id",
                "studio_document_versions.track_id",
                "studio_document_versions.kind",
            ],
            name="fk_studio_doc_versions_parent",
        ),
        ForeignKeyConstraint(
            ["based_on_plan_version_id", "track_id"],
            ["studio_document_versions.id", "studio_document_versions.track_id"],
            name="fk_studio_doc_versions_based_on_plan",
        ),
        CheckConstraint(_in_list("kind", StudioDocumentKind), name="ck_studio_doc_versions_kind"),
        CheckConstraint(
            _in_list("origin", StudioDocumentOrigin), name="ck_studio_doc_versions_origin"
        ),
        CheckConstraint("version_number >= 1", name="ck_studio_doc_versions_number"),
        CheckConstraint("schema_version >= 1", name="ck_studio_doc_versions_schema_version"),
        CheckConstraint(
            "(kind = 'lyrics') = (based_on_plan_version_id IS NOT NULL)",
            name="ck_studio_doc_versions_based_on_iff_lyrics",
        ),
        Index("ix_studio_doc_versions_based_on", "based_on_plan_version_id"),
        Index(
            "ix_studio_doc_versions_list",
            "track_id",
            "kind",
            text("created_at DESC"),
            text("id DESC"),
        ),
    )

    def __repr__(self) -> str:
        return f"<StudioDocumentVersion {self.id} track={self.track_id} {self.kind}#{self.version_number}>"


_TERMINAL_RUN_STATUSES = ", ".join(f"'{m.value}'" for m in sorted(StudioRunStatus.terminal()))
_ACTIVE_RUN_STATUSES = ", ".join(f"'{m.value}'" for m in sorted(StudioRunStatus.active()))


class StudioRun(Base):
    """One planner run: an LLM job that writes a new plan or lyrics version of a track.

    The row is the whole state machine (``queued → running → succeeded | failed``,
    ``queued → cancelled``); every transition is a guarded ``UPDATE … WHERE status = …`` that
    bumps ``revision``. ``request`` / ``context_snapshot`` hold user text, so nothing outside the
    owner-scoped repository reads them and no log or ``RunOut`` carries them.
    """

    __tablename__ = "studio_runs"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=new_id)
    product_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    track_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("studio_tracks.id", ondelete="CASCADE"), nullable=False
    )

    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    stage: Mapped[str | None] = mapped_column(String(20), nullable=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))

    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    request: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    inputs: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    """What the run works on (``RunInputs``), resolved when it was accepted; SQL ``NULL`` for
    ``plan`` (``none_as_null``: without it ``None`` is written as the JSON value ``null``).

    Ids and the language only - never document text. Read by the claim and by the delete guard
    (a version an active run takes as input cannot be deleted)."""
    context_snapshot: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    prompt_version: Mapped[str | None] = mapped_column(String(40), nullable=True)
    model_key: Mapped[str] = mapped_column(String(60), nullable=False)
    model_id: Mapped[str | None] = mapped_column(String(120), nullable=True)

    price_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    billing_account_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)

    result_plan_version_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("studio_document_versions.id", ondelete="SET NULL"),
        nullable=True,
    )
    result_lyrics_version_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("studio_document_versions.id", ondelete="SET NULL"),
        nullable=True,
    )
    result_storyboard_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey(
            "studio_storyboards.id", name="fk_studio_runs_result_storyboard_id", ondelete="SET NULL"
        ),
    )
    result_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    """The text a ``shot_prompt`` run wrote (<= 4,096): the rewritten video prompt. Set exactly for
    a succeeded run of that kind (the CHECKs), never for another kind."""
    result_promo: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )
    """The promo suggestion, set on success only; SQL NULL for every other run kind."""
    warnings: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    error_code: Mapped[str | None] = mapped_column(String(60), nullable=True)
    error_detail: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )
    """Issue paths and codes of a failure that has any; SQL ``NULL`` (not the JSON value ``null``)
    for every other failure and for a run that did not fail."""

    llm_calls: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    prompt_tokens: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    completion_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )

    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()

    __table_args__ = (
        UniqueConstraint("user_id", "idempotency_key", name=RUN_USER_IDEMPOTENCY),
        CheckConstraint(_in_list("kind", StudioRunKind), name="ck_studio_runs_kind"),
        CheckConstraint(_in_list("status", StudioRunStatus), name="ck_studio_runs_status"),
        CheckConstraint(
            "stage IS NULL OR " + _in_list("stage", StudioRunStage), name="ck_studio_runs_stage"
        ),
        CheckConstraint("price_tokens >= 0", name="ck_studio_runs_price"),
        CheckConstraint("revision >= 1", name="ck_studio_runs_revision"),
        CheckConstraint(
            f"(status IN ({_TERMINAL_RUN_STATUSES})) = (finished_at IS NOT NULL)",
            name="ck_studio_runs_finished",
        ),
        CheckConstraint(
            "status <> 'failed' OR error_code IS NOT NULL", name="ck_studio_runs_failed_code"
        ),
        CheckConstraint("(kind = 'plan') = (inputs IS NULL)", name="ck_studio_runs_inputs_by_kind"),
        CheckConstraint(
            "(kind = 'plan' OR result_plan_version_id IS NULL)"
            " AND (kind IN ('lyrics', 'revise_lyrics') OR result_lyrics_version_id IS NULL)"
            " AND (kind = 'storyboard' OR result_storyboard_id IS NULL)"
            " AND (kind = 'shot_prompt' OR result_text IS NULL)"
            " AND (kind = 'promo' OR result_promo IS NULL)",
            name="ck_studio_runs_result_by_kind",
        ),
        CheckConstraint(
            "status <> 'succeeded' OR kind <> 'shot_prompt' OR result_text IS NOT NULL",
            name="ck_studio_runs_shot_prompt_text",
        ),
        CheckConstraint(
            "result_text IS NULL OR char_length(result_text) BETWEEN 1 AND 4096",
            name="ck_studio_runs_result_text_length",
        ),
        CheckConstraint(
            "status <> 'succeeded' OR kind <> 'promo' OR result_promo IS NOT NULL",
            name="ck_studio_runs_promo_result",
        ),
        CheckConstraint(
            "result_promo IS NULL OR jsonb_typeof(result_promo) = 'object'",
            name="ck_studio_runs_result_promo_shape",
        ),
        # A shot-prompt run does not hold the track: the planner runs' one-active rule leaves it out
        # and its own rule, below, allows one per shot instead (S4b-11).
        Index(
            RUN_ONE_ACTIVE_PER_TRACK,
            "track_id",
            unique=True,
            postgresql_where=text(
                f"status IN ({_ACTIVE_RUN_STATUSES}) AND kind NOT IN ('shot_prompt', 'promo')"
            ),
        ),
        Index(
            RUN_ONE_ACTIVE_SHOT_PROMPT,
            "track_id",
            text("(inputs->>'storyboard_id')"),
            text("(inputs->>'shot_id')"),
            unique=True,
            postgresql_where=text(f"kind = 'shot_prompt' AND status IN ({_ACTIVE_RUN_STATUSES})"),
        ),
        Index(
            RUN_ONE_ACTIVE_PROMO,
            "track_id",
            unique=True,
            postgresql_where=text(f"kind = 'promo' AND status IN ({_ACTIVE_RUN_STATUSES})"),
        ),
        Index(
            "ix_studio_runs_queued",
            "created_at",
            postgresql_where=text("status = 'queued'"),
        ),
        Index(
            "ix_studio_runs_running_lease",
            "lease_expires_at",
            postgresql_where=text("status = 'running'"),
        ),
        Index("ix_studio_runs_user_created", "user_id", text("created_at DESC")),
        Index(
            "ix_studio_runs_track_created",
            "track_id",
            text("created_at DESC"),
            text("id DESC"),
        ),
    )

    def __repr__(self) -> str:
        return f"<StudioRun {self.id} track={self.track_id} {self.kind} {self.status}>"


_ACTIVE_GENERATION_STATUSES = ", ".join(f"'{m.value}'" for m in SunoGenerationStatus.active())


class StudioSunoGeneration(Base):
    """One Suno generation: a job that makes two songs of a track on the user's own Suno account.

    The request only queues it; ``SunoGenerationWorker`` submits it to Suno (idempotency key
    ``apex-sg-{id}``) and polls until its songs settle: ``queued → submitted → succeeded |
    failed``, or ``queued → failed``. Every change is a guarded ``UPDATE … WHERE status =
    <expected> AND revision = <claimed>`` that bumps ``revision``.

    ``payload`` is the exact Suno request body, frozen when the request is accepted (SG-10): a
    submit retry sends the same input under the same key, and deleting the plan or lyrics later
    changes nothing that was sent. It holds user text: **never logged, never returned**.

    ``plan_version_id`` / ``lyrics_version_id`` are the pair it was rendered from, which keeping
    a song links to its audio version; ``ON DELETE SET NULL``, so deleting a version is never
    blocked by a generation.
    """

    __tablename__ = "studio_suno_generations"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=new_id)
    product_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    track_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    """The FK is composite (see ``__table_args__``): it also pins ``user_id`` / ``product_id``."""
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    plan_version_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey(
            "studio_document_versions.id",
            name="fk_studio_suno_generations_plan_version",
            ondelete="SET NULL",
        ),
        nullable=True,
    )
    lyrics_version_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey(
            "studio_document_versions.id",
            name="fk_studio_suno_generations_lyrics_version",
            ondelete="SET NULL",
        ),
        nullable=True,
    )
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    voice_source: Mapped[str] = mapped_column(String(10), nullable=False)

    status: Mapped[str] = mapped_column(String(16), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    """Submit attempts claimed so far (the poll phase does not count)."""
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    error_code: Mapped[str | None] = mapped_column(String(60), nullable=True)
    """A ``SunoGenerationErrorCode``; set exactly when ``failed``."""
    suno_code: Mapped[str | None] = mapped_column(String(40), nullable=True)
    """Suno's own machine code behind a ``suno_request_refused``, only when it looks like one."""
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()

    __table_args__ = (
        ForeignKeyConstraint(
            ["track_id", "user_id", "product_id"],
            ["studio_tracks.id", "studio_tracks.user_id", "studio_tracks.product_id"],
            name="fk_studio_suno_generations_track_owner",
            ondelete="CASCADE",
        ),
        UniqueConstraint("user_id", "idempotency_key", name=SUNO_GENERATION_USER_IDEMPOTENCY),
        # The target of the songs' composite FK: a song belongs to its generation's track.
        UniqueConstraint("id", "track_id", name="uq_studio_suno_generations_id_track"),
        CheckConstraint(
            _in_list("status", SunoGenerationStatus), name="ck_studio_suno_generations_status"
        ),
        CheckConstraint(
            _in_list("voice_source", SunoVoiceSource),
            name="ck_studio_suno_generations_voice_source",
        ),
        CheckConstraint("revision >= 1", name="ck_studio_suno_generations_revision"),
        CheckConstraint("attempts >= 0", name="ck_studio_suno_generations_attempts"),
        CheckConstraint(
            "(status = 'failed') = (error_code IS NOT NULL)",
            name="ck_studio_suno_generations_error_code",
        ),
        CheckConstraint(
            "suno_code IS NULL OR (status = 'failed' AND suno_code ~ '^[a-z][a-z0-9_]{0,39}$')",
            name="ck_studio_suno_generations_suno_code",
        ),
        CheckConstraint(
            "(status IN ('succeeded', 'failed')) = (finished_at IS NOT NULL)",
            name="ck_studio_suno_generations_finished",
        ),
        # A failed row may have either: it failed during the submit, or after it.
        CheckConstraint(
            "status <> 'queued' OR submitted_at IS NULL",
            name="ck_studio_suno_generations_queued_unsubmitted",
        ),
        CheckConstraint(
            "status NOT IN ('submitted', 'succeeded') OR submitted_at IS NOT NULL",
            name="ck_studio_suno_generations_submitted_at",
        ),
        # The worker's claim: due rows of one phase, oldest due first.
        Index(
            "ix_studio_suno_generations_due",
            "status",
            "next_attempt_at",
            postgresql_where=text(f"status IN ({_ACTIVE_GENERATION_STATUSES})"),
        ),
        Index("ix_studio_suno_generations_track_created", "track_id", text("created_at DESC")),
        # The per-user active cap.
        Index(
            "ix_studio_suno_generations_active_owner",
            "user_id",
            "product_id",
            postgresql_where=text(f"status IN ({_ACTIVE_GENERATION_STATUSES})"),
        ),
        # A version delete finds the pins it nulls (ON DELETE SET NULL).
        Index(
            "ix_studio_suno_generations_plan_version",
            "plan_version_id",
            postgresql_where=text("plan_version_id IS NOT NULL"),
        ),
        Index(
            "ix_studio_suno_generations_lyrics_version",
            "lyrics_version_id",
            postgresql_where=text("lyrics_version_id IS NOT NULL"),
        ),
    )

    def __repr__(self) -> str:
        return f"<StudioSunoGeneration {self.id} track={self.track_id} {self.status}>"


class StudioSunoSong(Base):
    """One song a generation made: a **candidate**, not yet an audio version (SG-4).

    Suno keeps the song in the user's library; Apex keeps this reference to it. Nothing is
    downloaded until the user keeps it, which runs the ordinary Suno import and creates an audio
    version whose ``external_ref`` is this row's: that join is what "kept" means, and there is no
    column for it here. ``title``, ``image_url`` and ``song_url`` are Suno's, as returned: user
    content, never logged.
    """

    __tablename__ = "studio_suno_songs"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=new_id)
    product_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    generation_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    track_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    """Both FKs are composite (see ``__table_args__``)."""
    external_ref: Mapped[str] = mapped_column(String(64), nullable=False)
    """Suno's song (clip) id."""
    position: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    """0-based, in the order Suno listed the clips of the generation."""
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    title: Mapped[str | None] = mapped_column(String(SUNO_CLIP_TITLE_MAX), nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    image_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    song_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()

    __table_args__ = (
        ForeignKeyConstraint(
            ["track_id", "user_id", "product_id"],
            ["studio_tracks.id", "studio_tracks.user_id", "studio_tracks.product_id"],
            name="fk_studio_suno_songs_track_owner",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["generation_id", "track_id"],
            ["studio_suno_generations.id", "studio_suno_generations.track_id"],
            name="fk_studio_suno_songs_generation",
            ondelete="CASCADE",
        ),
        UniqueConstraint(
            "generation_id", "position", name="uq_studio_suno_songs_generation_position"
        ),
        UniqueConstraint("user_id", "product_id", "external_ref", name=SUNO_SONG_EXTERNAL_REF),
        CheckConstraint(_in_list("status", SunoSongStatus), name="ck_studio_suno_songs_status"),
        CheckConstraint("position >= 0", name="ck_studio_suno_songs_position"),
        CheckConstraint("duration_ms > 0", name="ck_studio_suno_songs_duration"),
        Index("ix_studio_suno_songs_track_created", "track_id", text("created_at DESC")),
    )

    def __repr__(self) -> str:
        return f"<StudioSunoSong {self.id} generation={self.generation_id} {self.status}>"


class StudioUsage(Base):
    """One accepted, rate-limited job of the studio: the ledger behind the hourly limits (R2).

    ``STUDIO_RUNS_PER_USER_PER_HOUR`` and ``STUDIO_CHAT_JOBS_PER_USER_PER_HOUR`` exist to cap
    provider spend whatever the price is (a price of 0 bills nothing), and
    ``SUNO_IMPORTS_PER_USER_PER_HOUR`` / ``SUNO_GENERATIONS_PER_USER_PER_HOUR`` cap Suno song and
    cover imports (SL-8, S5b) and generations (SG-9). Counting the surviving
    ``studio_runs`` / chat rows made the cap resettable: send → complete → delete the chat (or the
    track) → repeat. This table is **append-only and has no foreign key to anything a studio
    delete reaches** (no chat, message, draft, track or run): the one FK is to ``users``, so
    deleting an account removes its rows and nothing else does.

    A row is written in the same savepoint as the job it accounts for (a replay records nothing,
    a ``402`` rolls it back with the job) and counts however the job ends: completed, failed,
    refunded or cancelled.

    Retention: the limit check, under the same per-user advisory lock, deletes the user's rows
    older than an hour before it counts, so an active user keeps about one hour's worth with no
    worker. The rows of a user who stops sending stay (at most one hour's allowance, a few hundred
    rows) until their next request or the account's deletion. Nothing reads them for anything but
    the count, and they hold no text.

    ``product_id`` has no index of its own: the window index leads with ``(user_id, product_id)``
    and is the only access path (the ``users`` cascade finds rows by its ``user_id`` prefix).
    """

    __tablename__ = "studio_usage"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=new_id)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    product_id: Mapped[str] = mapped_column(String(32), nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    created_at: Mapped[datetime] = _created_at()

    __table_args__ = (
        CheckConstraint(_in_list("kind", StudioUsageKind), name="ck_studio_usage_kind"),
        Index("ix_studio_usage_window", "user_id", "product_id", "kind", "created_at"),
    )

    def __repr__(self) -> str:
        return f"<StudioUsage {self.id} {self.kind}>"


class StudioFinalCut(Base):
    """A music video assembled from the picked takes and the song of one audio version.

    A queue row until the final-cut worker takes it. ``plan`` is the snapshot the cut was paid
    for (``[{shot_id, take_id, output_id, start_ms, end_ms}]`` in order) and, with
    ``audio_upload_id``, ``width`` / ``height`` / ``fps`` and ``duration_ms``, the only input the
    worker reads: a later repick changes nothing. ``storyboard_id`` is provenance only.

    ``queued -> running -> completed | failed``, terminal once: every transition is a guarded
    ``UPDATE``. A ``running`` row is leased (``lease_token`` / ``lease_expires_at``); ``attempts``
    counts the claims. ``price_tokens`` is reserved on ``billing_account_id`` with the row, under
    the cut's own id, and refunded by the one update that fails it. A completed row names the
    library upload it made and the hold that pins it.
    """

    __tablename__ = "studio_final_cuts"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=new_id)
    product_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    # Indexed: the users ON DELETE CASCADE finds this table's rows by user_id.
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    audio_version_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    """The FK is composite (see ``__table_args__``): it also pins ``user_id`` / ``product_id``."""
    storyboard_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey(
            "studio_storyboards.id", name="fk_studio_final_cuts_storyboard", ondelete="SET NULL"
        ),
        nullable=True,
    )

    status: Mapped[str] = mapped_column(String(10), nullable=False)
    error_code: Mapped[str | None] = mapped_column(String(24), nullable=True)

    resolution: Mapped[str] = mapped_column(String(8), nullable=False)
    width: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    height: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    fps: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    encoder_version: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    audio_upload_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    """No FK on purpose: the audio version's own hold pins the song."""
    plan: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    plan_hash: Mapped[str] = mapped_column(String(64), nullable=False)

    price_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    billing_account_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)

    attempts: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default=text("0"))
    lease_token: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    video_upload_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("user_images.id", name="fk_studio_final_cuts_video", ondelete="NO ACTION"),
        nullable=True,
    )
    hold_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("library_asset_holds.id", name=FINAL_CUT_HOLD_FK, ondelete="NO ACTION"),
        nullable=True,
    )

    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        ForeignKeyConstraint(
            ["audio_version_id", "user_id", "product_id"],
            [
                "studio_track_audio.id",
                "studio_track_audio.user_id",
                "studio_track_audio.product_id",
            ],
            name="fk_studio_final_cuts_audio_owner",
            ondelete="CASCADE",
        ),
        CheckConstraint(
            _in_list("status", StudioFinalCutStatus), name="ck_studio_final_cuts_status"
        ),
        CheckConstraint(
            "error_code IS NULL OR " + _in_list("error_code", StudioFinalCutErrorCode),
            name="ck_studio_final_cuts_error_code_value",
        ),
        CheckConstraint(
            "(status = 'failed') = (error_code IS NOT NULL)",
            name="ck_studio_final_cuts_error_code",
        ),
        CheckConstraint(
            _in_list("resolution", VideoResolution), name="ck_studio_final_cuts_resolution"
        ),
        CheckConstraint(
            "width > 0 AND height > 0 AND width % 2 = 0 AND height % 2 = 0",
            name="ck_studio_final_cuts_dimensions",
        ),
        CheckConstraint("fps = 30", name="ck_studio_final_cuts_fps"),
        CheckConstraint("duration_ms > 0", name="ck_studio_final_cuts_duration"),
        CheckConstraint("price_tokens >= 0", name="ck_studio_final_cuts_price"),
        CheckConstraint("attempts >= 0", name="ck_studio_final_cuts_attempts"),
        CheckConstraint(
            "(status = 'running') = (lease_expires_at IS NOT NULL)",
            name="ck_studio_final_cuts_lease",
        ),
        CheckConstraint(
            "(status = 'completed') = (video_upload_id IS NOT NULL AND hold_id IS NOT NULL)",
            name="ck_studio_final_cuts_result",
        ),
        # The listing and the per-audio cap.
        Index("ix_studio_final_cuts_audio", "audio_version_id", text("created_at DESC")),
        # The worker's claim: queued cuts, oldest first.
        Index(
            "ix_studio_final_cuts_queued",
            "created_at",
            postgresql_where=text("status = 'queued'"),
        ),
        # The per-user queue cap and the deletion guards.
        Index(
            "ix_studio_final_cuts_in_flight_owner",
            "user_id",
            postgresql_where=text("status IN ('queued', 'running')"),
        ),
        # De-duplication by plan.
        Index("ix_studio_final_cuts_plan", "audio_version_id", "plan_hash"),
    )

    def __repr__(self) -> str:
        return f"<StudioFinalCut {self.id} audio={self.audio_version_id} {self.status}>"
