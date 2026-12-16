"""MCP release filters, nullable-date pagination, track summaries, and default includes (M3)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import msgspec
import pytest
from sqlalchemy import event, update

from src.api.dependencies.mcp import get_studio_catalog_service
from src.api.mcp.principal import McpPrincipal
from src.api.schemas.mcp_catalog import TrackDetail, TrackReleasePage
from src.api.schemas.studio import (
    ArtistCreate,
    TrackAudioCreate,
    TrackReleaseCreate,
    TrackReleaseOut,
)
from src.api.services.mcp.errors import InvalidToolCursor
from src.core.enums import StudioReleaseDestination, StudioReleaseKind
from src.db.models.studio import StudioTrackRelease
from src.studio.services.track_audio import AudioSource
from src.studio.services.track_release import TrackReleaseService
from tests.library_holds_support import make_audio_upload

if TYPE_CHECKING:
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

    from tests.studio_world import StudioWorld


def _principal(world: StudioWorld) -> McpPrincipal:
    return McpPrincipal(
        user_id=world.user_id,
        product_id=world.product_id,
        client_id="test-client",
        grant_id=world.user_id,
        scopes=("studio:read",),
    )


async def _release(
    world: StudioWorld,
    track_id: UUID,
    destination: StudioReleaseDestination,
    index: int,
    released_on: date | None,
    *,
    audio_version_id: UUID | None = None,
) -> TrackReleaseOut:
    return await TrackReleaseService(world.session).create(
        track_id,
        world.user_id,
        world.product_id,
        TrackReleaseCreate(
            destination=destination,
            url=(
                None
                if destination is StudioReleaseDestination.OFFLINE
                else f"https://example.com/releases/{index}"
            ),
            label="Local archive" if destination is StudioReleaseDestination.OFFLINE else None,
            released_on=released_on,
            audio_version_id=audio_version_id,
        ),
    )


async def test_list_releases_filters_and_pages_across_undated_boundary(
    studio: StudioWorld, db_session: AsyncSession
) -> None:
    world = studio
    artist = await world.artists.create(
        world.user_id, world.product_id, ArtistCreate(name="Release catalog artist")
    )
    await world.enable(artist_id=artist.id, kind=StudioReleaseKind.ALBUM)
    first = await world.new_track("Released alpha")
    second = await world.new_track("Released beta")
    unreleased = await world.new_track("Not released")
    await _release(world, first, StudioReleaseDestination.SPOTIFY, 1, date(2026, 1, 1))
    await _release(world, first, StudioReleaseDestination.BANDCAMP, 2, date(2025, 1, 1))
    await _release(world, second, StudioReleaseDestination.SPOTIFY, 3, None)
    await _release(world, second, StudioReleaseDestination.OFFLINE, 4, None)
    await db_session.commit()

    service = await get_studio_catalog_service(db_session)
    principal = _principal(world)
    page_one = await service.list_releases(principal, limit=2)
    assert [item.released_on for item in page_one.items] == [date(2026, 1, 1), date(2025, 1, 1)]
    assert page_one.has_more is True and page_one.next_cursor is not None
    page_two = await service.list_releases(principal, limit=2, cursor=page_one.next_cursor)
    assert len(page_two.items) == 2
    assert [item.released_on for item in page_two.items] == [None, None]
    assert page_two.items[0].id != page_two.items[1].id
    assert page_two.has_more is False and page_two.next_cursor is None

    by_track = await service.list_releases(principal, track_id=first)
    by_project = await service.list_releases(principal, project_id=world.project_id)
    by_artist = await service.list_releases(principal, artist_id=artist.id)
    by_destination = await service.list_releases(
        principal, destination=StudioReleaseDestination.BANDCAMP
    )
    combined = await service.list_releases(
        principal,
        track_id=first,
        project_id=world.project_id,
        artist_id=artist.id,
        destination=StudioReleaseDestination.SPOTIFY,
    )
    assert len(by_track.items) == 2
    assert len(by_project.items) == len(by_artist.items) == 4
    assert [item.destination for item in by_destination.items] == [
        StudioReleaseDestination.BANDCAMP
    ]
    assert len(combined.items) == 1
    assert combined.items[0].track.id == first
    assert combined.items[0].project.id == world.project_id
    assert combined.items[0].artist is not None and combined.items[0].artist.id == artist.id

    with pytest.raises(InvalidToolCursor):
        await service.list_releases(
            principal,
            destination=StudioReleaseDestination.SPOTIFY,
            cursor=page_one.next_cursor,
        )
    assert (await service.list_releases(principal, track_id=uuid4())).items == []
    assert (await service.list_releases(principal, project_id=uuid4())).items == []
    assert (await service.list_releases(principal, artist_id=uuid4())).items == []

    tracks_released = await service.list_tracks(principal, released=True)
    tracks_unreleased = await service.list_tracks(principal, released=False)
    assert {item.id for item in tracks_released.items} == {first, second}
    assert [item.release_count for item in tracks_released.items] == [2, 2]
    assert [item.id for item in tracks_unreleased.items] == [unreleased]
    assert tracks_unreleased.items[0].release_count == 0


async def test_get_track_default_release_section_and_audio_version_number(
    studio: StudioWorld, db_session: AsyncSession
) -> None:
    world = studio
    await world.enable()
    track_id = await world.new_track("Track with release")
    asset = await make_audio_upload(db_session, world.user)
    audio = await world.audio.create(
        track_id,
        world.user_id,
        world.product_id,
        TrackAudioCreate(asset=f"upload:{asset.id}"),
        source=AudioSource.upload(),
    )
    release = await _release(
        world,
        track_id,
        StudioReleaseDestination.SPOTIFY,
        7,
        date(2026, 1, 1),
        audio_version_id=audio.id,
    )
    await db_session.commit()
    service = await get_studio_catalog_service(db_session)
    detail = await service.get_track(_principal(world), track_id)
    releases_only = await service.get_track(_principal(world), track_id, include=["releases"])
    listed = await service.list_releases(_principal(world), track_id=track_id)
    assert detail.included == ["plan", "lyrics", "audio", "releases", "release_kit"]
    assert detail.releases is not None and len(detail.releases) == 1
    assert detail.releases[0].id == release.id
    assert detail.releases[0].audio_version_number == 1
    assert releases_only.included == ["releases"]
    assert releases_only.releases is not None and releases_only.releases[0].id == release.id
    assert "track" not in msgspec.to_builtins(releases_only.releases[0])
    list_payload = msgspec.to_builtins(listed.items[0])
    assert list_payload["id"] == str(release.id)
    assert list_payload["track"] == {"id": str(track_id), "title": "Track with release"}
    assert list_payload["project"]["id"] == str(world.project_id)
    summary_payload = msgspec.to_builtins(releases_only.releases[0])
    assert summary_payload["id"] == str(release.id)
    assert summary_payload["audio_version_number"] == 1
    assert "track" not in summary_payload and "track_id" not in summary_payload


def test_release_output_schemas_keep_their_properties() -> None:
    list_schema = msgspec.json.schema(TrackReleasePage)
    track_schema = msgspec.json.schema(TrackDetail)
    assert set(list_schema["$defs"]["TrackReleasePage"]["properties"]) == {
        "items",
        "limit",
        "has_more",
        "next_cursor",
    }
    assert set(list_schema["$defs"]["TrackReleaseItem"]["properties"]) == {
        "id",
        "track_id",
        "destination",
        "label",
        "url",
        "released_on",
        "audio_version_number",
        "external_id",
        "note",
        "created_at",
        "updated_at",
        "track",
        "project",
        "artist",
    }
    assert set(track_schema["$defs"]["TrackReleaseSummary"]["properties"]) == {
        "id",
        "destination",
        "label",
        "url",
        "released_on",
        "audio_version_number",
        "external_id",
        "note",
        "created_at",
        "updated_at",
    }


async def test_list_releases_uses_created_at_and_id_as_tie_breakers(
    studio: StudioWorld, db_session: AsyncSession
) -> None:
    world = studio
    await world.enable()
    track_id = await world.new_track("Release order ties")
    releases = [
        await _release(
            world,
            track_id,
            StudioReleaseDestination.SPOTIFY,
            index,
            date(2025, 1, 1) if index < 4 else None,
        )
        for index in range(5)
    ]
    base = datetime(2026, 1, 1, tzinfo=UTC)
    timestamps = [
        base + timedelta(days=3),
        base + timedelta(days=3),
        base,
        base + timedelta(days=1),
        base + timedelta(days=10),
    ]
    for release, created_at in zip(releases, timestamps, strict=True):
        await db_session.execute(
            update(StudioTrackRelease)
            .where(StudioTrackRelease.id == release.id)
            .values(created_at=created_at)
        )
    service = await get_studio_catalog_service(db_session)
    page = await service.list_releases(_principal(world), limit=10)
    assert [item.id for item in page.items] == [
        *sorted((releases[0].id, releases[1].id), reverse=True),
        releases[3].id,
        releases[2].id,
        releases[4].id,
    ]


async def test_track_release_count_queries_do_not_grow_with_track_page(
    studio: StudioWorld, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    world = studio
    await world.enable()
    tracks = [await world.new_track(f"Count page {index}") for index in range(20)]
    for index, track_id in enumerate(tracks[:3]):
        await _release(
            world,
            track_id,
            StudioReleaseDestination.SPOTIFY,
            index,
            date(2026, 1, index + 1),
        )
    await db_session.commit()
    service = await get_studio_catalog_service(db_session)
    principal = _principal(world)
    counts: list[int] = []
    current = 0

    def count_select(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        nonlocal current
        if statement.lstrip().upper().startswith(("SELECT", "WITH")):
            current += 1

    event.listen(db_engine.sync_engine, "before_cursor_execute", count_select)
    try:
        await service.list_tracks(principal, limit=1)
        counts.append(current)
        current = 0
        twenty = await service.list_tracks(principal, limit=20)
        counts.append(current)
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", count_select)
    assert counts[0] == counts[1]
    counts_by_track = {item.id: item.release_count for item in twenty.items}
    assert all(counts_by_track[track_id] == 1 for track_id in tracks[:3])
    assert sum(item.release_count for item in twenty.items) == 3
