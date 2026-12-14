"""Release text never enters structured application logs (M3)."""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING

import pytest
from structlog.testing import capture_logs

from src.api.schemas.studio import TrackReleaseCreate, TrackReleasePatch
from src.core.enums import StudioReleaseDestination
from src.studio.errors import ReleaseAlreadyExists, ReleaseUrlInvalid
from src.studio.services.track_release import TrackReleaseService

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from tests.studio_world import StudioWorld


async def test_release_url_label_and_note_never_appear_in_logs(
    studio: StudioWorld, db_session: AsyncSession
) -> None:
    world = studio
    await world.enable()
    track_id = await world.new_track("Log privacy track")
    service = TrackReleaseService(db_session)
    secrets = (
        "https://sensitive.example/path?private=1",
        "PRIVATE_LABEL_M3",
        "PRIVATE_NOTE_M3",
        "PATCHED_LABEL_M3",
        "PATCHED_NOTE_M3",
    )

    with capture_logs() as logs:
        created = await service.create(
            track_id,
            world.user_id,
            world.product_id,
            TrackReleaseCreate(
                destination=StudioReleaseDestination.SPOTIFY,
                url=secrets[0],
                label=secrets[1],
                note=secrets[2],
                released_on=date(2026, 1, 1),
            ),
        )
        with pytest.raises(ReleaseAlreadyExists):
            await service.create(
                track_id,
                world.user_id,
                world.product_id,
                TrackReleaseCreate(
                    destination=StudioReleaseDestination.SPOTIFY,
                    url=secrets[0],
                ),
            )
        with pytest.raises(ReleaseUrlInvalid):
            await service.create(
                track_id,
                world.user_id,
                world.product_id,
                TrackReleaseCreate(
                    destination=StudioReleaseDestination.SPOTIFY,
                    url="http://invalid.example/secret",
                ),
            )
        await service.patch(
            created.id,
            world.user_id,
            world.product_id,
            TrackReleasePatch(label=secrets[3], note=secrets[4]),
        )
        await service.delete(created.id, world.user_id, world.product_id)

    rendered = repr(logs)
    assert all(secret not in rendered for secret in secrets)
