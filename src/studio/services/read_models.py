"""Batched read models for Studio tracks and project profiles."""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.api.schemas.studio import ArtworkOut, ProjectProfileOut, TrackOut
from src.core.enums import StudioReleaseKind
from src.studio.services.artwork import ArtworkFacts, ArtworkReader
from src.studio.services.held_media import held_image_media

if TYPE_CHECKING:
    from collections.abc import Sequence
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession

    from src.api.schemas.media import MediaObject
    from src.core.library_ref import AssetRef
    from src.db.models.studio import StudioTrack
    from src.db.repositories.studio import ProjectListRow

__all__ = ["build_project_outs", "build_track_out", "build_track_outs"]


def _artwork_outs(
    facts: dict[UUID, ArtworkFacts | None], media: dict[AssetRef, MediaObject]
) -> dict[UUID, ArtworkOut | None]:
    result: dict[UUID, ArtworkOut | None] = {}
    for owner_id, fact in facts.items():
        if fact is None:
            result[owner_id] = None
        else:
            result[owner_id] = ArtworkOut(
                source=fact.source,
                asset=media[fact.image.ref],
                distribution_ready=fact.distribution_ready,
            )
    return result


async def build_track_outs(
    session: AsyncSession,
    tracks: Sequence[StudioTrack],
    *,
    user_id: UUID,
    product_id: str,
) -> list[TrackOut]:
    """Build track DTOs with album fallback and batched held-image media."""
    if not tracks:
        return []
    facts = await ArtworkReader(session).for_tracks(tracks, user_id=user_id, product_id=product_id)
    refs = {fact.image.ref for fact in facts.values() if fact is not None}
    media = await held_image_media(session, refs, user_id=user_id)
    artworks = _artwork_outs(facts, media)
    return [
        TrackOut(
            id=track.id,
            library_project_id=track.library_project_id,
            position=track.position,
            title=track.title,
            caption=track.caption,
            story=track.story,
            artwork=artworks[track.id],
            current_plan_version_id=track.current_plan_version_id,
            current_lyrics_version_id=track.current_lyrics_version_id,
            current_audio_version_id=track.current_audio_version_id,
            created_at=track.created_at,
            updated_at=track.updated_at,
        )
        for track in tracks
    ]


async def build_track_out(
    session: AsyncSession,
    track: StudioTrack,
    *,
    user_id: UUID,
    product_id: str,
) -> TrackOut:
    """Build one track through the same complete read path used by collections."""
    return (await build_track_outs(session, [track], user_id=user_id, product_id=product_id))[0]


async def build_project_outs(
    session: AsyncSession,
    rows: Sequence[ProjectListRow],
    *,
    user_id: UUID,
    product_id: str,
) -> list[ProjectProfileOut]:
    """Build profile DTOs with project artwork and library descriptions in batches."""
    _ = product_id  # Kept beside user_id to make owner scope explicit at every builder call.
    if not rows:
        return []
    profiles = [row.profile for row in rows]
    facts = await ArtworkReader(session).for_projects(profiles)
    refs = {fact.image.ref for fact in facts.values() if fact is not None}
    media = await held_image_media(session, refs, user_id=user_id)
    artworks = _artwork_outs(facts, media)
    return [
        ProjectProfileOut(
            library_project_id=row.profile.library_project_id,
            name=row.name,
            description=row.description,
            artwork=artworks[row.profile.library_project_id],
            release_kind=StudioReleaseKind(row.profile.release_kind),
            artist_id=row.profile.artist_id,
            concept=row.profile.concept,
            track_count=row.track_count,
            created_at=row.profile.created_at,
            updated_at=row.profile.updated_at,
        )
        for row in rows
    ]
