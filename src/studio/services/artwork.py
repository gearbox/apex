"""Manual track and project artwork: validation, pinned writes and batched resolution."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import structlog

from src.api.services.library_holds import AssetHolder
from src.core.enums import ArtworkIneligibleReason, MediaKind, StudioArtworkSource
from src.core.library_ref import format_asset_ref
from src.db.models.studio import (
    PROJECT_ARTWORK_HOLDER_KIND,
    TRACK_ARTWORK_HOLDER_KIND,
)
from src.db.repositories.studio import StudioProjectRepository, StudioTrackRepository
from src.db.repositories.studio_artwork import StudioArtworkRepository
from src.studio.constraints import (
    ARTWORK_CONTENT_TYPES,
    ARTWORK_DISTRIBUTION_EDGE,
    ARTWORK_MIN_EDGE,
)
from src.studio.errors import (
    ArtworkNotEligible,
    DocumentIssue,
    StudioDocumentInvalid,
    StudioNotFound,
)
from src.studio.services.holds import hold_studio_asset, parse_asset_field

if TYPE_CHECKING:
    from collections.abc import Sequence
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession

    from src.api.schemas.studio import ArtworkPut, ProjectProfileOut, TrackOut
    from src.api.services.library_holds import AssetHoldService
    from src.core.library_ref import AssetRef
    from src.db.models.studio import StudioProjectProfile, StudioTrack
    from src.db.repositories.studio_artwork import HeldImage

__all__ = [
    "ArtworkFacts",
    "ArtworkReader",
    "ArtworkService",
    "artwork_issue",
]

logger = structlog.get_logger(__name__)
_ARTWORK_ACCEPTS = frozenset({MediaKind.IMAGE})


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


@dataclass(frozen=True, slots=True)
class ArtworkFacts:
    """Resolved artwork image and whether it meets the store distribution edge."""

    source: StudioArtworkSource
    image: HeldImage

    @property
    def distribution_ready(self) -> bool:
        """Whether the square edge is at least the digital-store minimum."""
        return (
            self.image.width is not None
            and self.image.height is not None
            and min(self.image.width, self.image.height) >= ARTWORK_DISTRIBUTION_EDGE
        )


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
        """Resolve all track and fallback holds using one project lookup and two hold joins."""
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
        images = await self._artwork.images_of_holds(candidate_ids)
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
        self, profiles: Sequence[StudioProjectProfile]
    ) -> dict[UUID, ArtworkFacts | None]:
        """Resolve artwork for project profiles in one pair of joined queries."""
        hold_ids = {profile.artwork_hold_id for profile in profiles if profile.artwork_hold_id}
        images = await self._artwork.images_of_holds(hold_ids)
        result: dict[UUID, ArtworkFacts | None] = {}
        for profile in profiles:
            image = (
                images.get(profile.artwork_hold_id) if profile.artwork_hold_id is not None else None
            )
            result[profile.library_project_id] = (
                ArtworkFacts(StudioArtworkSource.PROJECT, image) if image is not None else None
            )
        return result


class ArtworkService:
    """Write artwork pins. Never flushes or commits; lock order is owner row → assets."""

    def __init__(self, session: AsyncSession, holds: AssetHoldService) -> None:
        self._session = session
        self._holds = holds
        self._tracks = StudioTrackRepository(session)
        self._profiles = StudioProjectRepository(session)
        self._artwork = StudioArtworkRepository(session)

    async def set_track(
        self, track_id: UUID, user_id: UUID, product_id: str, data: ArtworkPut
    ) -> TrackOut:
        issues: list[DocumentIssue] = []
        ref = parse_asset_field(data.asset, "asset", issues)
        if issues or ref is None:
            raise StudioDocumentInvalid(tuple(issues))
        return await self._set_track_ref(track_id, ref, user_id=user_id, product_id=product_id)

    async def _set_track_ref(
        self, track_id: UUID, ref: AssetRef, *, user_id: UUID, product_id: str
    ) -> TrackOut:
        track = await self._tracks.lock(track_id, user_id=user_id, product_id=product_id)
        if track is None:
            raise StudioNotFound
        old = track.artwork_hold_id
        if old is not None and (await self._holds.hold_refs([old])).get(old) == ref:
            from src.studio.services.read_models import build_track_out

            return await build_track_out(
                self._session, track, user_id=user_id, product_id=product_id
            )

        async with self._session.begin_nested():
            new = await hold_studio_asset(
                self._holds,
                ref,
                holder=AssetHolder(kind=TRACK_ARTWORK_HOLDER_KIND, id=track_id),
                user_id=user_id,
                product_id=product_id,
                accept=_ARTWORK_ACCEPTS,
            )
            image = (await self._artwork.images_of_holds([new]))[new]
            reason = artwork_issue(image)
            if reason is not None:
                raise ArtworkNotEligible(
                    reason,
                    asset=format_asset_ref(ref.source, ref.asset_id),
                    width=image.width,
                    height=image.height,
                    content_type=image.content_type,
                )
            updated = await self._tracks.set_artwork_hold(
                track_id, new, user_id=user_id, product_id=product_id
            )
            if updated is None:
                raise StudioNotFound
            if old is not None:
                await self._holds.release([old])
        logger.info(
            "studio.artwork_track_set",
            track_id=str(track_id),
            user_id=str(user_id),
            edge=image.width,
            distribution_ready=min(image.width or 0, image.height or 0)
            >= ARTWORK_DISTRIBUTION_EDGE,
            replaced=old is not None,
        )
        from src.studio.services.read_models import build_track_out

        return await build_track_out(self._session, updated, user_id=user_id, product_id=product_id)

    async def clear_track(self, track_id: UUID, user_id: UUID, product_id: str) -> TrackOut:
        track = await self._tracks.lock(track_id, user_id=user_id, product_id=product_id)
        if track is None:
            raise StudioNotFound
        old = track.artwork_hold_id
        if old is None:
            from src.studio.services.read_models import build_track_out

            return await build_track_out(
                self._session, track, user_id=user_id, product_id=product_id
            )
        async with self._session.begin_nested():
            updated = await self._tracks.set_artwork_hold(
                track_id, None, user_id=user_id, product_id=product_id
            )
            if updated is None:
                raise StudioNotFound
            await self._holds.release([old])
        logger.info("studio.artwork_track_cleared", track_id=str(track_id), user_id=str(user_id))
        from src.studio.services.read_models import build_track_out

        return await build_track_out(self._session, updated, user_id=user_id, product_id=product_id)

    async def set_project(
        self, project_id: UUID, user_id: UUID, product_id: str, data: ArtworkPut
    ) -> ProjectProfileOut:
        issues: list[DocumentIssue] = []
        ref = parse_asset_field(data.asset, "asset", issues)
        if issues or ref is None:
            raise StudioDocumentInvalid(tuple(issues))
        profile = await self._profiles.lock(project_id, user_id=user_id, product_id=product_id)
        if profile is None:
            raise StudioNotFound
        old = profile.artwork_hold_id
        if old is not None and (await self._holds.hold_refs([old])).get(old) == ref:
            row = await self._profiles.get_row(project_id, user_id=user_id, product_id=product_id)
            if row is None:
                raise StudioNotFound
            from src.studio.services.read_models import build_project_outs

            return (
                await build_project_outs(
                    self._session, [row], user_id=user_id, product_id=product_id
                )
            )[0]

        async with self._session.begin_nested():
            new = await hold_studio_asset(
                self._holds,
                ref,
                holder=AssetHolder(kind=PROJECT_ARTWORK_HOLDER_KIND, id=project_id),
                user_id=user_id,
                product_id=product_id,
                accept=_ARTWORK_ACCEPTS,
            )
            image = (await self._artwork.images_of_holds([new]))[new]
            reason = artwork_issue(image)
            if reason is not None:
                raise ArtworkNotEligible(
                    reason,
                    asset=format_asset_ref(ref.source, ref.asset_id),
                    width=image.width,
                    height=image.height,
                    content_type=image.content_type,
                )
            updated = await self._profiles.set_artwork_hold(
                project_id, new, user_id=user_id, product_id=product_id
            )
            if updated is None:
                raise StudioNotFound
            if old is not None:
                await self._holds.release([old])
        logger.info(
            "studio.artwork_project_set",
            project_id=str(project_id),
            user_id=str(user_id),
            edge=image.width,
            distribution_ready=min(image.width or 0, image.height or 0)
            >= ARTWORK_DISTRIBUTION_EDGE,
            replaced=old is not None,
        )
        from src.studio.services.read_models import build_project_outs

        row = await self._profiles.get_row(project_id, user_id=user_id, product_id=product_id)
        if row is None:
            raise StudioNotFound
        return (
            await build_project_outs(self._session, [row], user_id=user_id, product_id=product_id)
        )[0]

    async def clear_project(
        self, project_id: UUID, user_id: UUID, product_id: str
    ) -> ProjectProfileOut:
        profile = await self._profiles.lock(project_id, user_id=user_id, product_id=product_id)
        if profile is None:
            raise StudioNotFound
        old = profile.artwork_hold_id
        if old is not None:
            async with self._session.begin_nested():
                updated = await self._profiles.set_artwork_hold(
                    project_id, None, user_id=user_id, product_id=product_id
                )
                if updated is None:
                    raise StudioNotFound
                await self._holds.release([old])
            logger.info(
                "studio.artwork_project_cleared", project_id=str(project_id), user_id=str(user_id)
            )
        from src.studio.services.read_models import build_project_outs

        row = await self._profiles.get_row(project_id, user_id=user_id, product_id=product_id)
        if row is None:
            raise StudioNotFound
        return (
            await build_project_outs(self._session, [row], user_id=user_id, product_id=product_id)
        )[0]
