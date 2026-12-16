"""Manual track and project artwork writes: validated, pinned and released atomically."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import structlog

from src.api.services.library_holds import AssetHolder
from src.core.enums import MediaKind
from src.core.library_ref import format_asset_ref
from src.db.models.studio import PROJECT_ARTWORK_HOLDER_KIND, TRACK_ARTWORK_HOLDER_KIND
from src.db.repositories.studio import StudioProjectRepository, StudioTrackRepository
from src.db.repositories.studio_artwork import StudioArtworkRepository
from src.studio.errors import (
    ArtworkNotEligible,
    DocumentIssue,
    StudioDocumentInvalid,
    StudioNotFound,
)
from src.studio.services.artwork_reader import artwork_issue, is_distribution_ready
from src.studio.services.holds import hold_studio_asset, parse_asset_field
from src.studio.services.read_models import build_project_outs, build_track_out

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession

    from src.api.schemas.studio import ArtworkPut, ProjectProfileOut, TrackOut
    from src.api.services.library_holds import AssetHoldService
    from src.core.library_ref import AssetRef
    from src.db.repositories.studio_artwork import HeldImage

__all__ = ["ArtworkService"]

logger = structlog.get_logger(__name__)
_ARTWORK_ACCEPTS = frozenset({MediaKind.IMAGE})


@dataclass(frozen=True, slots=True)
class _ArtworkOwner:
    """The hold identity and pointer writer for one artwork owner."""

    kind: str
    holder_id: UUID
    set_pointer: Callable[[UUID | None], Awaitable[object | None]]


class ArtworkService:
    """Write artwork pins. Never flushes or commits; lock order is owner row → assets."""

    def __init__(self, session: AsyncSession, holds: AssetHoldService) -> None:
        self._session = session
        self._holds = holds
        self._tracks = StudioTrackRepository(session)
        self._profiles = StudioProjectRepository(session)
        self._artwork = StudioArtworkRepository(session)

    def _track_owner(self, track_id: UUID, *, user_id: UUID, product_id: str) -> _ArtworkOwner:
        return _ArtworkOwner(
            TRACK_ARTWORK_HOLDER_KIND,
            track_id,
            lambda hold_id: self._tracks.set_artwork_hold(
                track_id, hold_id, user_id=user_id, product_id=product_id
            ),
        )

    def _project_owner(self, project_id: UUID, *, user_id: UUID, product_id: str) -> _ArtworkOwner:
        return _ArtworkOwner(
            PROJECT_ARTWORK_HOLDER_KIND,
            project_id,
            lambda hold_id: self._profiles.set_artwork_hold(
                project_id, hold_id, user_id=user_id, product_id=product_id
            ),
        )

    async def _project_out(
        self, project_id: UUID, *, user_id: UUID, product_id: str
    ) -> ProjectProfileOut:
        row = await self._profiles.get_row(project_id, user_id=user_id, product_id=product_id)
        if row is None:
            raise StudioNotFound
        return (
            await build_project_outs(self._session, [row], user_id=user_id, product_id=product_id)
        )[0]

    async def set_track(
        self, track_id: UUID, user_id: UUID, product_id: str, data: ArtworkPut
    ) -> TrackOut:
        issues: list[DocumentIssue] = []
        ref = parse_asset_field(data.asset, "asset", issues)
        if issues or ref is None:
            raise StudioDocumentInvalid(tuple(issues))
        return await self.set_track_ref(track_id, user_id=user_id, product_id=product_id, ref=ref)

    async def set_track_ref(
        self, track_id: UUID, *, user_id: UUID, product_id: str, ref: AssetRef
    ) -> TrackOut:
        """Set an already parsed ref owned by the caller.

        Uses the same owner lock, same-asset no-op and RK-4 checks as :meth:`set_track`.
        """
        track = await self._tracks.lock(track_id, user_id=user_id, product_id=product_id)
        if track is None:
            raise StudioNotFound
        old = track.artwork_hold_id
        if old is not None and (await self._holds.hold_refs([old])).get(old) == ref:
            return await build_track_out(
                self._session, track, user_id=user_id, product_id=product_id
            )

        owner = self._track_owner(track_id, user_id=user_id, product_id=product_id)
        image = await self._replace(owner, old, ref, user_id=user_id, product_id=product_id)
        logger.info(
            "studio.artwork_track_set",
            track_id=str(track_id),
            user_id=str(user_id),
            edge=image.width,
            distribution_ready=is_distribution_ready(image),
            replaced=old is not None,
        )
        return await build_track_out(self._session, track, user_id=user_id, product_id=product_id)

    async def clear_track(self, track_id: UUID, user_id: UUID, product_id: str) -> TrackOut:
        track = await self._tracks.lock(track_id, user_id=user_id, product_id=product_id)
        if track is None:
            raise StudioNotFound
        old = track.artwork_hold_id
        if old is not None:
            owner = self._track_owner(track_id, user_id=user_id, product_id=product_id)
            await self._clear(owner, old)
            logger.info(
                "studio.artwork_track_cleared", track_id=str(track_id), user_id=str(user_id)
            )
        return await build_track_out(self._session, track, user_id=user_id, product_id=product_id)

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
            return await self._project_out(project_id, user_id=user_id, product_id=product_id)

        owner = self._project_owner(project_id, user_id=user_id, product_id=product_id)
        image = await self._replace(owner, old, ref, user_id=user_id, product_id=product_id)
        logger.info(
            "studio.artwork_project_set",
            project_id=str(project_id),
            user_id=str(user_id),
            edge=image.width,
            distribution_ready=is_distribution_ready(image),
            replaced=old is not None,
        )
        return await self._project_out(project_id, user_id=user_id, product_id=product_id)

    async def clear_project(
        self, project_id: UUID, user_id: UUID, product_id: str
    ) -> ProjectProfileOut:
        profile = await self._profiles.lock(project_id, user_id=user_id, product_id=product_id)
        if profile is None:
            raise StudioNotFound
        old = profile.artwork_hold_id
        if old is not None:
            owner = self._project_owner(project_id, user_id=user_id, product_id=product_id)
            await self._clear(owner, old)
            logger.info(
                "studio.artwork_project_cleared", project_id=str(project_id), user_id=str(user_id)
            )
        return await self._project_out(project_id, user_id=user_id, product_id=product_id)

    async def _replace(
        self,
        owner: _ArtworkOwner,
        old: UUID | None,
        ref: AssetRef,
        *,
        user_id: UUID,
        product_id: str,
    ) -> HeldImage:
        """Hold, validate, repoint and release the previous artwork atomically."""
        async with self._session.begin_nested():
            new = await hold_studio_asset(
                self._holds,
                ref,
                holder=AssetHolder(kind=owner.kind, id=owner.holder_id),
                user_id=user_id,
                product_id=product_id,
                accept=_ARTWORK_ACCEPTS,
            )
            image = (
                await self._artwork.images_of_holds([new], user_id=user_id, product_id=product_id)
            )[new]
            reason = artwork_issue(image)
            if reason is not None:
                raise ArtworkNotEligible(
                    reason,
                    asset=format_asset_ref(ref.source, ref.asset_id),
                    width=image.width,
                    height=image.height,
                    content_type=image.content_type,
                )
            updated = await owner.set_pointer(new)
            if updated is None:
                raise StudioNotFound
            if old is not None:
                await self._holds.release([old])
        return image

    async def _clear(self, owner: _ArtworkOwner, old: UUID) -> None:
        """Clear the owner's pointer and release its previous hold atomically."""
        async with self._session.begin_nested():
            updated = await owner.set_pointer(None)
            if updated is None:
                raise StudioNotFound
            await self._holds.release([old])
