"""Track-release cap creation is serialized under the track lock (M3)."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest

from src.api.schemas.studio import TrackReleaseCreate
from src.core.enums import StudioReleaseDestination
from src.db.repositories.studio_track_release import StudioTrackReleaseRepository
from src.studio.constraints import MAX_RELEASES_PER_TRACK
from src.studio.errors import ReleaseLimitReached
from src.studio.services.track_release import TrackReleaseService
from tests.track_audio_support import Racer, committed_track

if TYPE_CHECKING:
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession

    from src.db.models.user import User
    from tests.library_holds_support import HoldWorld


def _release(index: int) -> TrackReleaseCreate:
    return TrackReleaseCreate(
        destination=StudioReleaseDestination.SPOTIFY,
        url=f"https://example.com/releases/{index}",
    )


async def _seed_releases(world: HoldWorld, user: User, track_id: UUID, count: int) -> None:
    async with world.factory() as session:
        service = TrackReleaseService(session)
        for index in range(count):
            await service.create(track_id, user.id, user.product_id, _release(index))
        await session.commit()


async def test_release_51_is_refused_and_parallel_creates_at_49_end_at_50(
    hold_world: HoldWorld,
) -> None:
    world = hold_world
    user = await world.user()
    track_id = await committed_track(world, user)
    await _seed_releases(world, user, track_id, MAX_RELEASES_PER_TRACK - 1)

    async def create(session: AsyncSession, index: int) -> object:
        return await TrackReleaseService(session).create(
            track_id, user.id, user.product_id, _release(index)
        )

    racers = (
        Racer(world, lambda session: create(session, 49)),
        Racer(world, lambda session: create(session, 50)),
    )
    await asyncio.gather(*(racer.start() for racer in racers))
    outcomes = await asyncio.gather(*(racer.outcome() for racer in racers))
    assert sum(not isinstance(outcome, BaseException) for outcome in outcomes) == 1
    assert sum(isinstance(outcome, ReleaseLimitReached) for outcome in outcomes) == 1

    async with world.factory() as session:
        count = await StudioTrackReleaseRepository(session).count_for_track(
            track_id, user_id=user.id, product_id=user.product_id
        )
        assert count == MAX_RELEASES_PER_TRACK
        with pytest.raises(ReleaseLimitReached):
            await TrackReleaseService(session).create(
                track_id, user.id, user.product_id, _release(51)
            )
