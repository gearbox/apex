"""Project catalog filters, pagination, and the bounded track detail."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from src.api.dependencies.mcp import get_studio_catalog_service
from src.api.mcp.principal import McpPrincipal
from src.api.schemas.studio import ArtistCreate
from src.core.enums import StudioReleaseKind
from tests.studio_world import StudioWorld

if TYPE_CHECKING:
    from uuid import UUID

    import pytest
    from sqlalchemy.ext.asyncio import AsyncSession

    from src.db.models.library import LibraryProject


def _principal(world: StudioWorld) -> McpPrincipal:
    return McpPrincipal(
        user_id=world.user_id,
        product_id=world.product_id,
        client_id="test-client",
        grant_id=world.user_id,
        scopes=("studio:read",),
    )


async def test_projects_filter_and_page_and_project_detail_is_bounded(
    studio: StudioWorld,
    db_session: AsyncSession,
    make_library_project: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = studio
    artist = await world.artists.create(
        world.user_id, world.product_id, ArtistCreate(name="Project catalog artist")
    )
    other_artist = await world.artists.create(
        world.user_id, world.product_id, ArtistCreate(name="Other catalog artist")
    )

    async def add_project(
        name: str, kind: StudioReleaseKind, artist_id: UUID | None, track_count: int
    ) -> tuple[LibraryProject, list[UUID]]:
        project = await make_library_project(
            user=world.user, product_id=world.product_id, name=name
        )
        project_world = StudioWorld(
            session=db_session,
            user=world.user,
            library_project=project,
            product_id=world.product_id,
        )
        await project_world.enable(artist_id=artist_id, kind=kind)
        tracks = [await project_world.new_track(f"{name} track {i}") for i in range(track_count)]
        return project, tracks

    first, _ = await add_project("Catalog EP", StudioReleaseKind.EP, artist.id, 3)
    second, _ = await add_project("Catalog album", StudioReleaseKind.ALBUM, artist.id, 1)
    other, _ = await add_project("Catalog single", StudioReleaseKind.SINGLE, other_artist.id, 1)
    await db_session.commit()

    monkeypatch.setattr("src.api.services.mcp.catalog.MAX_PROJECT_TRACKS", 2)
    service = await get_studio_catalog_service(db_session)
    principal = _principal(world)
    first_page = await service.list_projects(principal, artist_id=artist.id, limit=1)
    assert first_page.has_more is True and first_page.next_cursor is not None
    second_page = await service.list_projects(
        principal, artist_id=artist.id, limit=1, cursor=first_page.next_cursor
    )
    assert second_page.has_more is False
    assert {item.id for item in first_page.items + second_page.items} == {first.id, second.id}

    eps = await service.list_projects(principal, artist_id=artist.id, release_kind="ep", limit=10)
    assert [item.id for item in eps.items] == [first.id]
    assert (await service.list_projects(principal, artist_id=other_artist.id)).items[
        0
    ].id == other.id

    detail = await service.get_project(principal, first.id)
    assert detail.artwork is None
    assert [item.title for item in detail.tracks] == [
        "Catalog EP track 0",
        "Catalog EP track 1",
    ]
    assert [item.position for item in detail.tracks] == sorted(
        item.position for item in detail.tracks
    )
    assert detail.tracks_truncated is True
