"""Studio's implementation of the library-owned ``ProjectDeletionGuard`` port (D12).

The library package defines the port and never imports this module; DI wires the two together.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.api.services.library_project_guards import ProjectDeletionBlocker
from src.db.repositories.studio import StudioProjectRepository, StudioTrackRepository

if TYPE_CHECKING:
    from collections.abc import Sequence
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession

    from src.api.services.library_holds import AssetHoldService

__all__ = ["STUDIO_TRACKS_BLOCKER", "StudioProjectArtworkRelease", "StudioProjectDeletionGuard"]

STUDIO_TRACKS_BLOCKER = "studio_tracks"


class StudioProjectDeletionGuard:
    """A library project that still has studio tracks cannot be deleted.

    A profile *without* tracks does not block: it goes with the project (``ON DELETE CASCADE``).
    """

    async def blockers(
        self, project_id: UUID, *, user_id: UUID, product_id: str, session: AsyncSession
    ) -> Sequence[ProjectDeletionBlocker]:
        count = await StudioTrackRepository(session).count_for_project(
            project_id, user_id=user_id, product_id=product_id
        )
        return [ProjectDeletionBlocker(STUDIO_TRACKS_BLOCKER, count)] if count > 0 else []


class StudioProjectArtworkRelease:
    """Studio's implementation of the library-owned project deletion cleanup hook."""

    def __init__(self, holds: AssetHoldService) -> None:
        self._holds = holds

    async def before_delete(
        self, project_id: UUID, *, user_id: UUID, product_id: str, session: AsyncSession
    ) -> None:
        """Clear the profile pointer, then release its artwork hold in the same transaction."""
        profiles = StudioProjectRepository(session)
        profile = await profiles.lock(project_id, user_id=user_id, product_id=product_id)
        if profile is None or profile.artwork_hold_id is None:
            return
        hold_id = profile.artwork_hold_id
        await profiles.set_artwork_hold(project_id, None, user_id=user_id, product_id=product_id)
        await self._holds.release([hold_id])
