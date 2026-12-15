"""Shared adapters between Studio and the library's opaque asset-hold service."""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.api.services.library_holds import (
    AssetNotEligibleError,
    AssetNotFoundError,
)
from src.core.library_ref import parse_asset_ref
from src.studio.errors import AssetNotEligible, AssetNotFound, DocumentIssue

if TYPE_CHECKING:
    from uuid import UUID

    from src.api.services.library_holds import AssetHolder, AssetHoldService
    from src.core.enums import MediaKind
    from src.core.library_ref import AssetRef

__all__ = ["hold_studio_asset", "parse_asset_field"]


async def hold_studio_asset(
    holds: AssetHoldService,
    ref: AssetRef,
    *,
    holder: AssetHolder,
    user_id: UUID,
    product_id: str,
    accept: frozenset[MediaKind],
) -> UUID:
    """Call the library hold service with its errors mapped to Studio's stable errors."""
    try:
        return await holds.hold(
            ref,
            holder=holder,
            user_id=user_id,
            product_id=product_id,
            accept=accept,
        )
    except AssetNotFoundError as exc:
        raise AssetNotFound from exc
    except AssetNotEligibleError as exc:
        raise AssetNotEligible(exc.reason.value) from exc


def parse_asset_field(raw: str, path: str, issues: list[DocumentIssue]) -> AssetRef | None:
    """Parse an asset ref or append an ``invalid_asset_ref`` issue at ``path``."""
    try:
        return parse_asset_ref(raw)
    except ValueError:
        issues.append(DocumentIssue(path, "invalid_asset_ref"))
        return None
