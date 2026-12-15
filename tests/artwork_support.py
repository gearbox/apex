"""Reconciliation check for the Studio track and project artwork holds (S5a)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import text

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["assert_artwork_reconciled"]

_BAD_TRACK_POINTERS = text(
    """
    SELECT t.id FROM studio_tracks t
    LEFT JOIN library_asset_holds h ON h.id = t.artwork_hold_id
    WHERE t.artwork_hold_id IS NOT NULL
      AND (h.id IS NULL OR h.holder_kind <> 'studio.track_artwork' OR h.holder_id <> t.id)
    """
)
_ORPHAN_TRACK_HOLDS = text(
    """
    SELECT h.id FROM library_asset_holds h
    LEFT JOIN studio_tracks t ON t.artwork_hold_id = h.id
    WHERE h.holder_kind = 'studio.track_artwork'
      AND (t.id IS NULL OR t.id <> h.holder_id)
    """
)
_BAD_PROJECT_POINTERS = text(
    """
    SELECT p.library_project_id FROM studio_project_profiles p
    LEFT JOIN library_asset_holds h ON h.id = p.artwork_hold_id
    WHERE p.artwork_hold_id IS NOT NULL
      AND (h.id IS NULL OR h.holder_kind <> 'studio.project_artwork'
           OR h.holder_id <> p.library_project_id)
    """
)
_ORPHAN_PROJECT_HOLDS = text(
    """
    SELECT h.id FROM library_asset_holds h
    LEFT JOIN studio_project_profiles p ON p.artwork_hold_id = h.id
    WHERE h.holder_kind = 'studio.project_artwork'
      AND (p.library_project_id IS NULL OR p.library_project_id <> h.holder_id)
    """
)


async def assert_artwork_reconciled(session: AsyncSession) -> None:
    """Every artwork pointer and every artwork-kind hold name exactly one matching owner."""
    bad_track_pointers = (await session.execute(_BAD_TRACK_POINTERS)).scalars().all()
    assert not bad_track_pointers, (
        f"track artwork pointers without their right hold: {bad_track_pointers}"
    )
    orphan_track_holds = (await session.execute(_ORPHAN_TRACK_HOLDS)).scalars().all()
    assert not orphan_track_holds, f"track artwork holds without their track: {orphan_track_holds}"
    bad_project_pointers = (await session.execute(_BAD_PROJECT_POINTERS)).scalars().all()
    assert not bad_project_pointers, (
        f"project artwork pointers without their right hold: {bad_project_pointers}"
    )
    orphan_project_holds = (await session.execute(_ORPHAN_PROJECT_HOLDS)).scalars().all()
    assert not orphan_project_holds, (
        f"project artwork holds without their profile: {orphan_project_holds}"
    )
