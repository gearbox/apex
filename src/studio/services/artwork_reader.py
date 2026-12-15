"""Owner-scoped resolution of artwork holds for Studio read models."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from src.core.enums import ArtworkIneligibleReason, StudioArtworkSource
from src.db.repositories.studio import StudioProjectRepository
from src.db.repositories.studio_artwork import StudioArtworkRepository
from src.studio.constraints import (
    ARTWORK_CONTENT_TYPES,
    ARTWORK_DISTRIBUTION_EDGE,
    ARTWORK_MIN_EDGE,
)

if TYPE_CHECKING:
    from collections.abc import Sequence
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession

    from src.db.models.studio import StudioProjectProfile, StudioTrack
    from src.db.repositories.studio_artwork import HeldImage

__all__ = ["ArtworkFacts", "ArtworkReader", "artwork_issue", "is_distribution_ready"]


def artwork_issue(image: HeldImage) -> ArtworkIneligibleReason | None:
    """Apply RK-4 rules in order: format, known dimensions, square, minimum edge."""
    if image.content_type not in ARTWORK_CONTENT_TYPES:
        return ArtworkIneligibleReason.FORMAT_NOT_ACCEPTED
    if image.width is None or image.height is None:
        return ArtworkIneligibleReason.DIMENSIONS_UNKNOWN
    if image.width != image.height:
        return ArtworkIneligibleReason.NOT_SQUARE
    if image.width < ARTWORK_MIN_EDGE:
        return ArtworkIneligibleReason.TOO_SMALL
    return None


def is_distribution_ready(image: HeldImage) -> bool:
    """Whether the square edge is at least the digital-store minimum."""
    return (
        image.width is not None
        and image.height is not None
        and min(image.width, image.height) >= ARTWORK_DISTRIBUTION_EDGE
    )


@dataclass(frozen=True, slots=True)
class ArtworkFacts:
    """Resolved artwork image and whether it meets the store distribution edge."""

    source: StudioArtworkSource
    image: HeldImage

    @property
    def distribution_ready(self) -> bool:
        return is_distribution_ready(self.image)


class ArtworkReader:
    """Read-side artwork resolver for tracks (with album fallback) and project profiles."""

    def __init__(self, session: AsyncSession) -> None:
        self._artwork = StudioArtworkRepository(session)
        self._projects = StudioProjectRepository(session)

    async def for_tracks(
        self,
        tracks: Sequence[StudioTrack],
        *,
        user_id: UUID,
        product_id: str,
    ) -> dict[UUID, ArtworkFacts | None]:
        """Resolve track and fallback holds through owner-scoped queries."""
        no_track_art = [track for track in tracks if track.artwork_hold_id is None]
        project_hold_ids = await self._projects.artwork_hold_ids(
            {track.library_project_id for track in no_track_art},
            user_id=user_id,
            product_id=product_id,
        )
        candidate_ids = {
            hold_id for track in tracks if (hold_id := track.artwork_hold_id) is not None
        }
        candidate_ids.update(
            hold_id for hold_id in project_hold_ids.values() if hold_id is not None
        )
        images = await self._artwork.images_of_holds(
            candidate_ids, user_id=user_id, product_id=product_id
        )
        result: dict[UUID, ArtworkFacts | None] = {}
        for track in tracks:
            own = images.get(track.artwork_hold_id) if track.artwork_hold_id is not None else None
            if own is not None:
                result[track.id] = ArtworkFacts(StudioArtworkSource.TRACK, own)
                continue
            project_hold = project_hold_ids.get(track.library_project_id)
            album = images.get(project_hold) if project_hold is not None else None
            result[track.id] = (
                ArtworkFacts(StudioArtworkSource.PROJECT, album) if album is not None else None
            )
        return result

    async def for_projects(
        self,
        profiles: Sequence[StudioProjectProfile],
        *,
        user_id: UUID,
        product_id: str,
    ) -> dict[UUID, ArtworkFacts | None]:
        """Resolve project artwork only from holds owned in the requested scope."""
        hold_ids = {profile.artwork_hold_id for profile in profiles if profile.artwork_hold_id}
        images = await self._artwork.images_of_holds(
            hold_ids, user_id=user_id, product_id=product_id
        )
        result: dict[UUID, ArtworkFacts | None] = {}
        for profile in profiles:
            image = (
                images.get(profile.artwork_hold_id) if profile.artwork_hold_id is not None else None
            )
            result[profile.library_project_id] = (
                ArtworkFacts(StudioArtworkSource.PROJECT, image) if image is not None else None
            )
        return result
