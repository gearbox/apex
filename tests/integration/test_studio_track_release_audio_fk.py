"""The release audio FK is the backstop when the service existence check loses a race (M3)."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.exc import IntegrityError

from src.api.schemas.studio import TrackAudioCreate, TrackReleaseCreate
from src.core.enums import StudioReleaseDestination
from src.db.repositories.studio_track_audio import StudioTrackAudioRepository
from src.studio.errors import AudioVersionIsReleased
from src.studio.services.track_audio import AudioSource
from src.studio.services.track_release import TrackReleaseService
from tests.library_holds_support import make_audio_upload

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from tests.studio_world import StudioWorld


async def test_audio_delete_fk_backstop_maps_to_audio_version_is_released(
    studio: StudioWorld, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = studio
    await world.enable()
    track_id = await world.new_track("FK backstop track")
    asset = await make_audio_upload(db_session, world.user)
    audio = await world.audio.create(
        track_id,
        world.user_id,
        world.product_id,
        TrackAudioCreate(asset=f"upload:{asset.id}"),
        source=AudioSource.upload(),
    )
    await TrackReleaseService(db_session).create(
        track_id,
        world.user_id,
        world.product_id,
        TrackReleaseCreate(
            destination=StudioReleaseDestination.SPOTIFY,
            url="https://example.com/fk-backstop",
            audio_version_id=audio.id,
        ),
    )

    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            await StudioTrackAudioRepository(db_session).delete(
                audio.id, user_id=world.user_id, product_id=world.product_id
            )

    service = world.audio
    monkeypatch.setattr(service._releases, "exists_for_audio", AsyncMock(return_value=False))
    with pytest.raises(AudioVersionIsReleased):
        await service.delete(audio.id, world.user_id, world.product_id)
