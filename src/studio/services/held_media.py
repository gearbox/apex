"""Batched ``MediaObject`` construction for images kept alive by Studio holds."""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.api.services.library_media import build_media_object
from src.core.library_ref import LibraryAssetSource
from src.db.repositories.output import OutputRepository
from src.db.repositories.user_image import UserImageRepository

if TYPE_CHECKING:
    from collections.abc import Collection
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession

    from src.api.schemas.media import MediaObject
    from src.core.library_ref import AssetRef

__all__ = ["held_image_media"]


async def held_image_media(
    session: AsyncSession, refs: Collection[AssetRef], *, user_id: UUID
) -> dict[AssetRef, MediaObject]:
    """Build each held image's ``MediaObject`` and thumbnail variants in batched queries.

    There is one asset query and one derivative query per source table. A missing asset raises
    ``RuntimeError`` because a live hold's NO ACTION FK keeps it present.
    """
    uploads_ids = sorted({ref.asset_id for ref in refs if ref.source == LibraryAssetSource.UPLOAD})
    output_ids = sorted({ref.asset_id for ref in refs if ref.source == LibraryAssetSource.OUTPUT})
    uploads_repo = UserImageRepository(session)
    outputs_repo = OutputRepository(session)
    uploads = await uploads_repo.get_many(uploads_ids, user_id=user_id)
    upload_variants = await uploads_repo.batch_derivatives(uploads_ids)
    outputs = await outputs_repo.get_many(output_ids, user_id=user_id)
    output_variants = await outputs_repo.batch_derivatives(output_ids)

    media: dict[AssetRef, MediaObject] = {}
    for ref in refs:
        upload = ref.source == LibraryAssetSource.UPLOAD
        asset = (uploads if upload else outputs).get(ref.asset_id)
        if asset is None:
            raise RuntimeError("A held Studio image points at a library asset that is gone.")
        variants = (upload_variants if upload else output_variants).get(ref.asset_id, [])
        media[ref] = build_media_object(
            source=ref.source,
            asset_id=asset.id,
            width=asset.width,
            height=asset.height,
            content_type=asset.content_type,
            size_bytes=asset.size_bytes,
            duration_ms=asset.duration_ms,
            derivatives=variants,
        )
    return media
