"""Read the image metadata behind Studio artwork holds."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import select

from src.core.library_ref import AssetRef, LibraryAssetSource
from src.db.models.library import LibraryAssetHold
from src.db.models.storage import GenerationOutput, UserImage

if TYPE_CHECKING:
    from collections.abc import Collection
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["HeldImage", "StudioArtworkRepository"]


@dataclass(frozen=True, slots=True)
class HeldImage:
    """The hold identity, typed library ref and stored image metadata."""

    hold_id: UUID
    ref: AssetRef
    width: int | None
    height: int | None
    content_type: str


class StudioArtworkRepository:
    """Read asset metadata for holds, without mutating or managing the transaction."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def images_of_holds(
        self,
        hold_ids: Collection[UUID],
        *,
        user_id: UUID,
        product_id: str,
    ) -> dict[UUID, HeldImage]:
        """Read owner-scoped hold images; unknown and foreign ids are absent."""
        if not hold_ids:
            return {}
        uploads = await self._session.execute(
            select(
                LibraryAssetHold.id,
                UserImage.id,
                UserImage.width,
                UserImage.height,
                UserImage.content_type,
            )
            .join(UserImage, UserImage.id == LibraryAssetHold.upload_id)
            .where(
                LibraryAssetHold.id.in_(list(hold_ids)),
                LibraryAssetHold.user_id == user_id,
                LibraryAssetHold.product_id == product_id,
            )
        )
        outputs = await self._session.execute(
            select(
                LibraryAssetHold.id,
                GenerationOutput.id,
                GenerationOutput.width,
                GenerationOutput.height,
                GenerationOutput.content_type,
            )
            .join(GenerationOutput, GenerationOutput.id == LibraryAssetHold.output_id)
            .where(
                LibraryAssetHold.id.in_(list(hold_ids)),
                LibraryAssetHold.user_id == user_id,
                LibraryAssetHold.product_id == product_id,
            )
        )
        found: dict[UUID, HeldImage] = {}
        for hold_id, asset_id, width, height, content_type in uploads.all():
            found[hold_id] = HeldImage(
                hold_id=hold_id,
                ref=AssetRef(source=LibraryAssetSource.UPLOAD, asset_id=asset_id),
                width=width,
                height=height,
                content_type=content_type,
            )
        for hold_id, asset_id, width, height, content_type in outputs.all():
            found[hold_id] = HeldImage(
                hold_id=hold_id,
                ref=AssetRef(source=LibraryAssetSource.OUTPUT, asset_id=asset_id),
                width=width,
                height=height,
                content_type=content_type,
            )
        return found
